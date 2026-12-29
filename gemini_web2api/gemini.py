"""Gemini StreamGenerate transport: request building, retries, throttling."""
import hashlib
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

try:
    import httpx
    HAS_HTTPX = True
except ImportError:
    HAS_HTTPX = False

from .config import CONFIG
from .wire import (
    DEFAULT_COOLDOWN_SEC,
    FINAL_STATE,
    Completion,
    ThrottledError,
    UpstreamError,
    clean_text,
    completion_from_parsed,
    error_from_body,
    parse_body,
    parse_stream_line,
)

_ssl_ctx = None
_cookie_cache = {"str": "", "sapisid": None, "mtime": 0}
_httpx_client = None
_cooldown_until = 0.0

_QUERY_PAIR_RE = re.compile(r'([?&])([^?=&\s"#]+)=([^?&\s"#]*)')
_NON_RETRYABLE = {"upstream_rejected", "bard_error_info", "empty_response", "upstream_rewrite"}


def _redact_query_pair(match) -> str:
    name = urllib.parse.unquote(match.group(2))
    if name.lower() != "key":
        return match.group(0)
    return f"{match.group(1)}{match.group(2)}=[redacted]"


def sanitize_log(msg: str) -> str:
    text = _QUERY_PAIR_RE.sub(_redact_query_pair, str(msg))
    text = text.replace("\r", " ").replace("\n", " ")
    return text


def log(msg: str):
    if CONFIG["log_requests"]:
        sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] {sanitize_log(msg)}\n")
        sys.stderr.flush()


def _get_ssl_ctx():
    global _ssl_ctx
    if _ssl_ctx is None:
        _ssl_ctx = ssl.create_default_context()
    return _ssl_ctx


def _get_httpx_client():
    global _httpx_client
    if _httpx_client is None and HAS_HTTPX:
        proxy = CONFIG.get("proxy")
        transport = httpx.HTTPTransport(proxy=proxy) if proxy else None
        _httpx_client = httpx.Client(
            transport=transport,
            timeout=CONFIG["request_timeout_sec"],
            verify=True,
            follow_redirects=False,
        )
    return _httpx_client


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)


def _urllib_opener():
    handlers = [urllib.request.HTTPSHandler(context=_get_ssl_ctx()), _NoRedirectHandler()]
    proxy = CONFIG.get("proxy")
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(*handlers)


def reset_cooldown():
    global _cooldown_until
    _cooldown_until = 0.0


def _set_cooldown(seconds=None):
    global _cooldown_until
    delay = seconds or CONFIG.get("throttle_cooldown_sec", DEFAULT_COOLDOWN_SEC)
    _cooldown_until = time.time() + max(1, int(delay))


def _check_cooldown():
    remaining = _cooldown_until - time.time()
    if remaining > 0:
        raise ThrottledError(retry_after=int(remaining) + 1)


def load_cookie() -> tuple:
    """Load cookie from file with mtime-based caching."""
    cookie_file = CONFIG.get("cookie_file")
    if not cookie_file or not os.path.exists(cookie_file):
        return "", None
    try:
        mtime = os.path.getmtime(cookie_file)
        if mtime == _cookie_cache["mtime"] and _cookie_cache["str"]:
            return _cookie_cache["str"], _cookie_cache["sapisid"]
        with open(cookie_file, "r") as f:
            content = f.read().strip()
        if content.startswith("{"):
            data = json.loads(content)
            cookie_str = data.get("cookie", "")
            sapisid = data.get("sapisid", "")
        else:
            cookie_str = content
            pairs = dict(p.split("=", 1) for p in cookie_str.split("; ") if "=" in p)
            sapisid = pairs.get("SAPISID", "")
        _cookie_cache.update({"str": cookie_str, "sapisid": sapisid or None, "mtime": mtime})
        return cookie_str, sapisid if sapisid else None
    except Exception as e:
        log(f"Cookie load error: {e}")
        return _cookie_cache["str"], _cookie_cache["sapisid"]


def make_sapisidhash(sapisid: str) -> str:
    ts = int(time.time())
    h = hashlib.sha1(f"{ts} {sapisid} https://gemini.google.com".encode()).hexdigest()
    return f"SAPISIDHASH {ts}_{h}"


def _account_prefix() -> str:
    auth_user = CONFIG.get("auth_user")
    if auth_user is None or auth_user == "":
        return ""
    return f"/u/{auth_user}"


def _build_headers() -> dict:
    account_prefix = _account_prefix()
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Origin": "https://gemini.google.com",
        "Referer": f"https://gemini.google.com{account_prefix}/app",
        "X-Same-Domain": "1",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }
    if account_prefix:
        headers["X-Goog-AuthUser"] = str(CONFIG["auth_user"])
    cookie_str, sapisid = load_cookie()
    if cookie_str:
        headers["Cookie"] = cookie_str
    if sapisid:
        headers["Authorization"] = make_sapisidhash(sapisid)
    return headers


def _apply_chat_persistence_flags(inner: list) -> None:
    if CONFIG.get("temporary_chats", False):
        inner[41] = [1]
        inner[45] = 1
    else:
        inner[41] = [2]


def _build_payload(prompt: str, model_id: int, think_mode: int, file_refs: list = None,
                   extra_fields: dict = None, continuation=None) -> str:
    inner = [None] * 102
    if file_refs:
        refs = [[None, None, ref] for ref in file_refs]
        inner[0] = [prompt, 0, None, refs, None, None, 0]
    else:
        inner[0] = [prompt, 0, None, None, None, None, 0]
    inner[1] = ["en"]
    if continuation is not None:
        inner[2] = [
            continuation.conversation_id,
            continuation.response_id,
            continuation.choice_id or "",
            None, None, None, None, None, None,
            "",
        ]
        inner[96] = 0
    else:
        inner[2] = ["", "", "", None, None, None, None, None, None, ""]
    inner[6] = [0]
    inner[7] = 1
    inner[10] = 1
    inner[11] = 0
    inner[17] = [[think_mode]]
    inner[18] = 0
    inner[27] = 1
    inner[30] = [4]
    _apply_chat_persistence_flags(inner)
    inner[53] = 0
    inner[59] = str(uuid.uuid4())
    inner[61] = []
    inner[68] = 1
    inner[79] = model_id
    if extra_fields:
        for k, v in extra_fields.items():
            inner[k] = v
    outer = [None, json.dumps(inner)]
    params = {"f.req": json.dumps(outer)}
    if CONFIG.get("xsrf_token"):
        params["at"] = CONFIG["xsrf_token"]
    return urllib.parse.urlencode(params)


def _get_url() -> str:
    reqid = int(time.time()) % 1000000
    account_prefix = _account_prefix()
    return (
        f"https://gemini.google.com{account_prefix}/_/BardChatUi/data/"
        "assistant.lamda.BardFrontendService/StreamGenerate"
        f"?bl={CONFIG['gemini_bl']}&hl=en&_reqid={reqid}&rt=c"
    )


def _error_for_http(status: int, raw: str, location: str = "") -> UpstreamError:
    if status in (301, 302, 303, 307, 308):
        return ThrottledError(retry_after=CONFIG.get("throttle_cooldown_sec", DEFAULT_COOLDOWN_SEC))
    err = error_from_body(raw)
    if err:
        return err
    if status in (429, 405):
        return ThrottledError(retry_after=CONFIG.get("throttle_cooldown_sec", DEFAULT_COOLDOWN_SEC))
    return UpstreamError(f"Gemini upstream returned HTTP {status}", status=502)


def _is_retryable(exc: Exception) -> bool:
    if isinstance(exc, ThrottledError):
        return False
    if isinstance(exc, UpstreamError) and exc.code in _NON_RETRYABLE:
        return False
    return True


def _post_sync(url: str, body: bytes, headers: dict) -> str:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = _urllib_opener()
    try:
        with opener.open(req, timeout=CONFIG["request_timeout_sec"]) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        raw = ""
        try:
            raw = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        location = ""
        if getattr(e, "headers", None) is not None:
            location = e.headers.get("Location", "") or ""
        raise _error_for_http(e.code, raw, location) from None


def _generate_once(prompt: str, model_id: int, think_mode: int, file_refs: list = None,
                   extra_fields: dict = None, continuation=None) -> Completion:
    body = _build_payload(prompt, model_id, think_mode, file_refs, extra_fields, continuation).encode()
    url = _get_url()
    headers = _build_headers()
    attempts = max(1, int(CONFIG.get("retry_attempts", 3)))

    _check_cooldown()
    last_err = None
    for attempt in range(attempts):
        try:
            raw = _post_sync(url, body, headers)
            return completion_from_parsed(parse_body(raw))
        except ThrottledError as e:
            _set_cooldown(e.retry_after)
            raise
        except Exception as e:
            last_err = e
            if not _is_retryable(e):
                raise
        if attempt < attempts - 1:
            log(f"Retry {attempt + 1}/{attempts}: {type(last_err).__name__}")
            time.sleep(CONFIG["retry_delay_sec"])
    raise last_err


def generate(prompt: str, model_id: int, think_mode: int, file_refs: list = None,
             extra_fields: dict = None, continuation=None) -> Completion:
    if continuation is not None:
        try:
            completion = _generate_once(prompt, model_id, think_mode, file_refs, extra_fields, continuation)
            completion.continued = True
            return completion
        except ThrottledError:
            raise
        except Exception as e:
            log(f"Continuation failed ({type(e).__name__}: {e}); falling back to a fresh conversation")
            completion = _generate_once(prompt, model_id, think_mode, file_refs, extra_fields, None)
            completion.continuation_fallback = True
            return completion
    return _generate_once(prompt, model_id, think_mode, file_refs, extra_fields, None)


def _consume_stream_line(line: str, emitted_clean: str, state_holder: dict):
    parsed = parse_stream_line(line)
    if parsed.served_model:
        state_holder["served_model"] = parsed.served_model
    if parsed.state is not None:
        state_holder["state"] = parsed.state
    if parsed.conversation_id:
        state_holder["conversation_id"] = parsed.conversation_id
    if parsed.response_id:
        state_holder["response_id"] = parsed.response_id
    if parsed.choice_id:
        state_holder["choice_id"] = parsed.choice_id
    if not parsed.raw_text:
        return emitted_clean, None
    cleaned = clean_text(parsed.raw_text, strip=False)
    if cleaned.startswith(emitted_clean):
        return cleaned, cleaned[len(emitted_clean):] or None
    if emitted_clean.startswith(cleaned):
        return emitted_clean, None
    raise UpstreamError(
        "Gemini upstream rewrote its answer mid-stream; text already sent cannot be retracted",
        status=502,
        code="upstream_rewrite",
    )


def _stream_once(prompt: str, model_id: int, think_mode: int, file_refs: list = None,
                 extra_fields: dict = None, continuation=None, handle_out: dict = None):
    body = _build_payload(prompt, model_id, think_mode, file_refs, extra_fields, continuation)
    url = _get_url()
    headers = _build_headers()
    client = _get_httpx_client()
    attempts = max(1, int(CONFIG.get("retry_attempts", 3)))

    _check_cooldown()
    last_err = None
    for attempt in range(attempts):
        emitted_clean = ""
        streamed = False
        holder = {
            "state": None, "served_model": None,
            "conversation_id": None, "response_id": None, "choice_id": None,
        }
        try:
            with client.stream("POST", url, content=body, headers=headers) as resp:
                if resp.status_code != 200:
                    raw = resp.read().decode("utf-8", errors="replace")
                    raise _error_for_http(resp.status_code, raw, resp.headers.get("location", ""))
                buf = ""
                for chunk in resp.iter_text():
                    buf += chunk
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        emitted_clean, delta = _consume_stream_line(line, emitted_clean, holder)
                        if delta:
                            streamed = True
                            yield {"type": "delta", "text": delta}
                if buf.strip():
                    emitted_clean, delta = _consume_stream_line(buf, emitted_clean, holder)
                    if delta:
                        streamed = True
                        yield {"type": "delta", "text": delta}
            if not streamed:
                raise UpstreamError(
                    "Gemini upstream returned an empty response",
                    status=502,
                    code="empty_response",
                )
            if handle_out is not None:
                handle_out.update(holder)
            yield {
                "type": "done",
                "finish_reason": "stop" if holder["state"] == FINAL_STATE else "length",
                "served_model": holder["served_model"],
            }
            return
        except ThrottledError as e:
            _set_cooldown(e.retry_after)
            raise
        except Exception as e:
            last_err = e
            if streamed or not _is_retryable(e):
                raise
        if attempt < attempts - 1:
            log(f"Stream retry {attempt + 1}/{attempts}: {type(last_err).__name__}")
            time.sleep(CONFIG["retry_delay_sec"])
    raise last_err


def generate_stream(prompt: str, model_id: int, think_mode: int, file_refs: list = None,
                    extra_fields: dict = None, continuation=None, handle_out: dict = None):
    """Yield {"type": "delta"} events, ending with one {"type": "done"} event.

    When ``handle_out`` is given, it is filled with the continuation ids from
    the response and whether the request continued / fell back to a fresh chat.
    """
    if not HAS_HTTPX:
        completion = generate(prompt, model_id, think_mode, file_refs, extra_fields, continuation)
        if handle_out is not None:
            handle_out.update({
                "conversation_id": completion.conversation_id,
                "response_id": completion.response_id,
                "choice_id": completion.choice_id,
                "continued": completion.continued,
                "continuation_fallback": completion.continuation_fallback,
            })
        if completion.text:
            yield {"type": "delta", "text": completion.text}
        yield {
            "type": "done",
            "finish_reason": completion.finish_reason,
            "served_model": completion.served_model,
        }
        return

    if continuation is not None:
        yielded = False
        try:
            for event in _stream_once(
                prompt, model_id, think_mode, file_refs, extra_fields,
                continuation, handle_out,
            ):
                if event.get("type") == "delta":
                    yielded = True
                yield event
            if handle_out is not None:
                handle_out["continued"] = True
            return
        except ThrottledError:
            raise
        except Exception as e:
            if yielded:
                raise
            log(f"Continuation stream failed ({type(e).__name__}: {e}); falling back to a fresh conversation")
        for event in _stream_once(
            prompt, model_id, think_mode, file_refs, extra_fields,
            None, handle_out,
        ):
            yield event
        if handle_out is not None:
            handle_out["continued"] = False
            handle_out["continuation_fallback"] = True
        return

    yield from _stream_once(
        prompt, model_id, think_mode, file_refs, extra_fields, None, handle_out)
