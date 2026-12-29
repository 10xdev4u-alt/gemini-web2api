"""HTTP server: OpenAI-compatible API endpoints."""
import hashlib
import hmac
import itertools
import json
import re
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .config import CONFIG
from .continuity import (
    ConversationHandle,
    ConversationStore,
    normalize_google_contents,
    normalize_openai_messages,
    transcript_key,
)
from .gemini import generate, generate_stream, log, sanitize_log
from .models import PUBLIC_MODELS, resolve_model
from .multimodal import detect_image_mime, fetch_image_bytes, upload_image
from .tools import (
    google_contents_to_prompt,
    messages_to_prompt,
    parse_google_function_calls,
    parse_tool_calls,
)
from .wire import Completion, ThrottledError, UpstreamError

_GOOGLE_MODEL_RE = re.compile(r"^/v1beta/models/([^:]+):(generateContent|streamGenerateContent)$")

_CONVERSATIONS = ConversationStore()


def _continuity_enabled() -> bool:
    if not CONFIG.get("conversation_continuity", False):
        return False
    return not CONFIG.get("temporary_chats", False)


def _continuity_store() -> ConversationStore:
    _CONVERSATIONS.configure(
        max_entries=CONFIG.get("continuity_max_entries", 256),
        ttl_sec=CONFIG.get("continuity_ttl_sec", 1800),
    )
    return _CONVERSATIONS


def _handle_from_source(source):
    if isinstance(source, dict):
        conversation_id = source.get("conversation_id")
        response_id = source.get("response_id")
        choice_id = source.get("choice_id")
        failed = bool(source.get("continuation_fallback"))
    else:
        conversation_id = getattr(source, "conversation_id", None)
        response_id = getattr(source, "response_id", None)
        choice_id = getattr(source, "choice_id", None)
        failed = bool(getattr(source, "continuation_fallback", False))
    handle = ConversationHandle(conversation_id, response_id, choice_id or "")
    return (handle if handle.valid else None), failed


def _lookup_continuation(scope: str, prefix_items: list, extra: dict):
    if not _continuity_enabled():
        return None, None
    key = transcript_key(scope, prefix_items, extra)
    return key, _continuity_store().get(key)


def _save_continuation(scope: str, transcript_items: list, extra: dict, source, lookup_key):
    if not _continuity_enabled():
        return
    handle, failed = _handle_from_source(source)
    store = _continuity_store()
    if failed and lookup_key:
        store.discard(lookup_key)
    if handle:
        store.put(transcript_key(scope, transcript_items, extra), handle)


class _BodyTooLarge(Exception):
    pass


def _completed(result) -> Completion:
    if isinstance(result, Completion):
        return result
    return Completion(text=str(result or ""), finish_reason="stop")


def _zero_usage() -> dict:
    return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def _zero_responses_usage() -> dict:
    return {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}


def _error_body(message, err_type="invalid_request_error", code=None):
    return {"error": {"message": message, "type": err_type, "code": code}}


def _declared_tool_names(tools) -> set:
    names = set()
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = fn.get("name")
        if isinstance(name, str) and name:
            names.add(name)
    return names


def _declared_google_tool_names(req: dict) -> set:
    names = set()
    for group in req.get("tools") or []:
        if not isinstance(group, dict):
            continue
        for fn in group.get("functionDeclarations") or []:
            if isinstance(fn, dict) and isinstance(fn.get("name"), str) and fn["name"]:
                names.add(fn["name"])
    return names


def _upload_images(images: list) -> list:
    if not images:
        return None
    file_refs = []
    for item in images:
        if not (isinstance(item, tuple) and len(item) == 2):
            continue
        data, mime = item
        if isinstance(data, str):
            data = fetch_image_bytes(data)
            mime = mime or "image/png"
        if not data:
            raise UpstreamError("image fetch failed", status=502, code="image_fetch_failed")
        mime = detect_image_mime(data, mime or "image/png")
        try:
            ref = upload_image(data, "image.png", mime or "image/png")
            file_refs.append(ref)
        except Exception as exc:
            log(f"Image upload failed: {exc}")
            raise UpstreamError("image upload failed", status=502, code="image_upload_failed")
    return file_refs if file_refs else None


class GeminiHandler(BaseHTTPRequestHandler):
    timeout = 60
    server_version = "gemini-web2api"
    sys_version = __version__

    def log_message(self, fmt, *args):
        client_ip = self.client_address[0] if self.client_address else "-"
        try:
            line = fmt % args
        except TypeError:
            line = fmt
        log(f"{client_ip} {sanitize_log(line)}")

    def _raw_path(self) -> str:
        return urlsplit(self.path).path or "/"

    def _query(self) -> dict:
        return parse_qs(urlsplit(self.path).query, keep_blank_values=True)

    def _cors_origin(self):
        origins = CONFIG.get("cors_origins") or []
        if not origins:
            return None
        origin = self.headers.get("Origin")
        if not origin:
            return None
        if "*" in origins:
            return "*"
        if origin in origins:
            return origin
        return None

    def _send_cors_headers(self):
        origin = self._cors_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            if origin != "*":
                self.send_header("Vary", "Origin")

    def send_json(self, data, status=200, extra_headers=None):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self._send_cors_headers()
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _start_sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self._send_cors_headers()
        self.end_headers()

    def _parse_body(self, body: bytes):
        try:
            return json.loads(body)
        except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
            return None

    def _read_request_body(self) -> bytes:
        cap = int(CONFIG.get("max_body_bytes", 10 * 1024 * 1024))
        transfer_encoding = self.headers.get("Transfer-Encoding", "")
        if "chunked" in transfer_encoding.lower():
            chunks = []
            total = 0
            while True:
                size_line = self.rfile.readline()
                if not size_line:
                    break
                size_text = size_line.split(b";", 1)[0].strip()
                try:
                    size = int(size_text, 16)
                except ValueError:
                    raise ValueError("invalid chunked request body")
                if size == 0:
                    while True:
                        trailer = self.rfile.readline()
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    break
                total += size
                if total > cap:
                    raise _BodyTooLarge()
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
            return b"".join(chunks)

        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            raise ValueError("invalid Content-Length")
        if length < 0:
            raise ValueError("invalid Content-Length")
        if length > cap:
            raise _BodyTooLarge()
        return self.rfile.read(length) if length else b""

    def _presented_api_keys(self) -> list:
        candidates = []
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            candidates.append(auth[7:])
        for header in ("x-api-key", "x-goog-api-key"):
            value = self.headers.get(header, "")
            if value:
                candidates.append(value)
        for value in self._query().get("key", []):
            candidates.append(value)
        return candidates

    def _matched_api_key(self):
        keys = CONFIG.get("api_keys") or []
        for candidate in self._presented_api_keys():
            for key in keys:
                if hmac.compare_digest(str(candidate).encode(), str(key).encode()):
                    return str(key)
        return None

    def _authorized(self) -> bool:
        keys = CONFIG.get("api_keys") or []
        if not keys:
            return True
        return self._matched_api_key() is not None

    def _client_scope(self) -> str:
        key = self._matched_api_key()
        if key is None:
            return "open"
        return "key:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]

    def _require_auth(self) -> bool:
        if self._authorized():
            return True
        self.send_json(
            _error_body("invalid api key", "authentication_error", "invalid_api_key"),
            401,
            extra_headers={"WWW-Authenticate": "Bearer"},
        )
        return False

    def do_OPTIONS(self):
        self.send_response(204)
        self._send_cors_headers()
        if self._cors_origin():
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, x-api-key, x-goog-api-key")
        self.end_headers()

    def do_GET(self):
        try:
            path = self._raw_path()
            if path == "/":
                self.send_json({"status": "ok"})
                return
            if not self._require_auth():
                return
            if path == "/v1/models":
                self.send_json({"object": "list", "data": [
                    {"id": name, "object": "model", "created": 1700000000,
                     "owned_by": "google", "description": cfg["desc"]}
                    for name, cfg in PUBLIC_MODELS.items()
                ]})
            elif path == "/v1beta/models":
                self.send_json({"models": [
                    {"name": f"models/{name}", "displayName": name, "description": cfg["desc"],
                     "supportedGenerationMethods": ["generateContent", "streamGenerateContent"]}
                    for name, cfg in PUBLIC_MODELS.items()
                ]})
            else:
                self.send_json(_error_body("not found", "invalid_request_error", "not_found"), 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            log(f"GET error: {type(exc).__name__}: {exc}")
            try:
                self.send_json(_error_body("internal server error", "server_error", "internal_error"), 500)
            except Exception:
                pass

    def do_POST(self):
        try:
            if not self._require_auth():
                return
            body = self._read_request_body()
            path = self._raw_path()
            if path == "/v1/chat/completions":
                self._handle_chat(body)
            elif path == "/v1/responses":
                self._handle_responses(body)
            else:
                match = _GOOGLE_MODEL_RE.match(path)
                if match:
                    self._handle_google_generate(body, stream=match.group(2) == "streamGenerateContent", model_name=match.group(1))
                else:
                    self.send_json(_error_body("not found", "invalid_request_error", "not_found"), 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except _BodyTooLarge:
            self.send_json(_error_body("request body too large", "invalid_request_error", "body_too_large"), 413)
        except ValueError as exc:
            self.send_json(_error_body(str(exc), "invalid_request_error", "invalid_request"), 400)
        except Exception as exc:
            log(f"POST error: {type(exc).__name__}: {exc}")
            try:
                self.send_json(_error_body("internal server error", "server_error", "internal_error"), 500)
            except Exception:
                pass

    def _send_upstream_error(self, exc: Exception):
        if isinstance(exc, ThrottledError):
            retry_after = str(exc.retry_after or CONFIG.get("throttle_cooldown_sec", 420))
            self.send_json(
                _error_body(
                    "Gemini upstream is rate limiting this IP; retry later",
                    "rate_limit_error",
                    "upstream_throttled",
                ),
                429,
                extra_headers={"Retry-After": retry_after},
            )
            return
        if isinstance(exc, UpstreamError):
            status = exc.status if 400 <= exc.status < 600 else 502
            self.send_json(_error_body(exc.message, "upstream_error", exc.code), status)
            return
        log(f"Unhandled upstream error: {type(exc).__name__}: {exc}")
        self.send_json(_error_body("internal server error", "server_error", "internal_error"), 500)

    def _sse_error_payload(self, exc: Exception) -> str:
        if isinstance(exc, ThrottledError):
            message = "Gemini upstream is rate limiting this IP; retry later"
            code = "upstream_throttled"
        elif isinstance(exc, UpstreamError):
            message = exc.message
            code = exc.code
        else:
            message = "internal server error"
            code = "internal_error"
        return json.dumps(_error_body(message, "upstream_error", code), ensure_ascii=False)

    # ─── /v1/chat/completions ─────────────────────────────────────────────────

    def _handle_chat(self, body: bytes):
        req = self._parse_body(body)
        if not isinstance(req, dict):
            self.send_json(_error_body("invalid JSON"), 400)
            return
        model_name, model_id, think_mode, err, extra_fields = resolve_model(
            req.get("model", CONFIG["default_model"]))
        if err:
            self.send_json(_error_body(err), 400)
            return

        tools = req.get("tools")
        tool_choice = req.get("tool_choice", "auto")
        messages = req.get("messages", [])
        message_list = messages if isinstance(messages, list) else []
        prompt, images = messages_to_prompt(message_list, tools, tool_choice)
        if not prompt.strip():
            self.send_json(_error_body("empty prompt"), 400)
            return

        stream = req.get("stream", False)
        cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        try:
            file_refs = _upload_images(images)
        except Exception as exc:
            self._send_upstream_error(exc)
            return

        scope = self._client_scope()
        extra = {"tools": tools, "tool_choice": tool_choice}
        lookup_key, continuation = _lookup_continuation(
            scope, normalize_openai_messages(message_list[:-1]), extra)

        if stream and (not tools or tool_choice == "none"):
            self._stream_chat(
                cid, model_name, prompt, model_id, think_mode, file_refs, extra_fields,
                continuation=continuation,
                continuity=(scope, message_list, extra, lookup_key),
            )
            return

        try:
            completion = _completed(generate(
                prompt, model_id, think_mode, file_refs, extra_fields,
                continuation=continuation))
        except Exception as exc:
            self._send_upstream_error(exc)
            return

        text = completion.text
        tool_calls = None
        if tools and text and tool_choice != "none":
            text, tool_calls = parse_tool_calls(text, _declared_tool_names(tools))
        if not text and not tool_calls:
            self._send_upstream_error(UpstreamError("Gemini upstream returned an empty response", 502, "empty_response"))
            return
        msg = {"role": "assistant", "content": text or None}
        if tool_calls:
            msg["tool_calls"] = tool_calls
        finish = "tool_calls" if tool_calls else completion.finish_reason

        transcript = normalize_openai_messages(
            message_list + [{"role": "assistant", "content": text or ""}])
        _save_continuation(scope, transcript, extra, completion, lookup_key)

        if stream:
            self._start_sse()
            chunk = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                     "model": model_name, "choices": [{"index": 0, "delta": msg, "finish_reason": finish}]}
            self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        else:
            self.send_json({
                "id": cid, "object": "chat.completion", "created": int(time.time()),
                "model": model_name,
                "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                "usage": _zero_usage(),
            })

    def _stream_chat(self, cid, model_name, prompt, model_id, think_mode, file_refs, extra_fields,
                     continuation=None, continuity=None):
        handle_out = {}
        events = generate_stream(
            prompt, model_id, think_mode, file_refs, extra_fields,
            continuation=continuation, handle_out=handle_out)
        try:
            first_event = next(events, None)
        except Exception as exc:
            self._send_upstream_error(exc)
            return
        if first_event is not None:
            events = itertools.chain([first_event], events)
        try:
            self._start_sse()
            first_chunk = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model_name,
                "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
            }
            self.wfile.write(f"data: {json.dumps(first_chunk)}\n\n".encode())
            self.wfile.flush()
            finish_reason = "stop"
            text_parts = []
            for event in events:
                if event.get("type") == "delta":
                    text_parts.append(event["text"])
                    chunk = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                             "model": model_name,
                             "choices": [{"index": 0, "delta": {"content": event["text"]}, "finish_reason": None}]}
                    self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
                    self.wfile.flush()
                elif event.get("type") == "done":
                    finish_reason = event.get("finish_reason") or "stop"
            if continuity and handle_out:
                scope, message_list, extra, lookup_key = continuity
                transcript = normalize_openai_messages(
                    list(message_list) + [{"role": "assistant", "content": "".join(text_parts)}])
                _save_continuation(scope, transcript, extra, handle_out, lookup_key)
            end = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                   "model": model_name, "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}]}
            self.wfile.write(f"data: {json.dumps(end)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            log(f"Stream error: {type(exc).__name__}: {exc}")
            try:
                self.wfile.write(f"data: {self._sse_error_payload(exc)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

    # ─── /v1/responses (Codex CLI) ───────────────────────────────────────────

    def _handle_responses(self, body: bytes):
        req = self._parse_body(body)
        if not isinstance(req, dict):
            self.send_json(_error_body("invalid JSON"), 400)
            return
        model_name, model_id, think_mode, err, extra_fields = resolve_model(
            req.get("model", CONFIG["default_model"]))
        if err:
            self.send_json(_error_body(err), 400)
            return

        input_items = req.get("input", [])
        tools = req.get("tools")
        messages = []
        if req.get("instructions"):
            messages.append({"role": "system", "content": req["instructions"]})
        if isinstance(input_items, str):
            messages.append({"role": "user", "content": input_items})
        elif isinstance(input_items, list):
            for item in input_items:
                if isinstance(item, str):
                    messages.append({"role": "user", "content": item})
                elif isinstance(item, dict):
                    if item.get("type") == "function_call_output":
                        messages.append({"role": "tool", "tool_call_id": item.get("call_id", ""),
                                         "name": item.get("name", ""), "content": item.get("output", "")})
                    elif item.get("type") in ("input_text", "input_image", "image"):
                        messages.append({"role": "user", "content": [item]})
                    elif item.get("role") == "assistant" or (item.get("type") == "message" and item.get("role") == "assistant"):
                        cp = item.get("content", [])
                        text_acc, tc_list = "", []
                        if isinstance(cp, list):
                            for c in cp:
                                if isinstance(c, dict):
                                    if c.get("type") == "output_text":
                                        text_acc += c.get("text", "")
                                    elif c.get("type") == "function_call":
                                        tc_list.append(c)
                        elif isinstance(cp, str):
                            text_acc = cp
                        m = {"role": "assistant", "content": text_acc or None}
                        if tc_list:
                            m["tool_calls"] = [{"id": tc.get("call_id", f"call_{i}"), "type": "function",
                                                "function": {"name": tc.get("name", ""), "arguments": tc.get("arguments", "{}")}}
                                               for i, tc in enumerate(tc_list)]
                        messages.append(m)
                    else:
                        role = item.get("role", "user")
                        messages.append({"role": role, "content": item.get("content", "")})

        if tools:
            tools = [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""), "parameters": t.get("parameters", {})}}
                     if t.get("type") == "function" and "function" not in t else t for t in tools]

        tool_choice = req.get("tool_choice", "auto")
        prompt, images = messages_to_prompt(messages, tools, tool_choice)
        if not prompt.strip():
            self.send_json(_error_body("empty input"), 400)
            return

        scope = self._client_scope()
        extra = {"tools": req.get("tools"), "tool_choice": tool_choice}
        lookup_key, continuation = _lookup_continuation(
            scope, normalize_openai_messages(messages[:-1]), extra)

        try:
            file_refs = _upload_images(images)
            completion = _completed(generate(
                prompt, model_id, think_mode, file_refs, extra_fields,
                continuation=continuation))
        except Exception as exc:
            self._send_upstream_error(exc)
            return

        text = completion.text
        tool_calls = None
        if tools and text and tool_choice != "none":
            text, tool_calls = parse_tool_calls(text, _declared_tool_names(tools))
        if not text and not tool_calls:
            self._send_upstream_error(UpstreamError("Gemini upstream returned an empty response", 502, "empty_response"))
            return

        transcript = normalize_openai_messages(
            messages + [{"role": "assistant", "content": text or ""}])
        _save_continuation(scope, transcript, extra, completion, lookup_key)

        rid = f"resp_{uuid.uuid4().hex[:16]}"
        mid = f"msg_{uuid.uuid4().hex[:12]}"
        output = []
        if tool_calls:
            for tc in tool_calls:
                output.append({"type": "function_call", "id": tc["id"], "call_id": tc["id"],
                               "name": tc["function"]["name"], "arguments": tc["function"]["arguments"], "status": "completed"})
        if text or not tool_calls:
            output.append({"type": "message", "id": mid, "role": "assistant", "status": "completed",
                           "content": [{"type": "output_text", "text": text or "", "annotations": []}]})

        if req.get("stream"):
            self._start_sse()
            sequence_number = 0

            def emit(event_type, **fields):
                nonlocal sequence_number
                sequence_number += 1
                event = {"type": event_type, "sequence_number": sequence_number, **fields}
                self.wfile.write(f"event: {event_type}\ndata: {json.dumps(event)}\n\n".encode())

            base_response = {
                "id": rid,
                "object": "response",
                "created_at": int(time.time()),
                "model": model_name,
            }
            emit("response.created", response={**base_response, "status": "in_progress", "output": [], "usage": None})
            emit("response.in_progress", response={**base_response, "status": "in_progress", "output": [], "usage": None})
            for output_index, item in enumerate(output):
                if item["type"] == "function_call":
                    pending_item = {
                        "type": "function_call",
                        "id": item["id"],
                        "call_id": item["call_id"],
                        "name": item["name"],
                        "arguments": "",
                        "status": "in_progress",
                    }
                    emit("response.output_item.added", output_index=output_index, item=pending_item)
                    emit("response.function_call_arguments.delta", item_id=item["id"],
                         output_index=output_index, delta=item["arguments"])
                    emit("response.function_call_arguments.done", item_id=item["id"],
                         output_index=output_index, arguments=item["arguments"])
                    emit("response.output_item.done", output_index=output_index, item=item)
                elif item["type"] == "message":
                    pending_item = {
                        "type": "message",
                        "id": item["id"],
                        "role": "assistant",
                        "status": "in_progress",
                        "content": [],
                    }
                    emit("response.output_item.added", output_index=output_index, item=pending_item)
                    for content_index, content_part in enumerate(item["content"]):
                        event_fields = {
                            "item_id": item["id"],
                            "output_index": output_index,
                            "content_index": content_index,
                        }
                        emit("response.content_part.added", **event_fields,
                             part={"type": "output_text", "text": "", "annotations": []})
                        emit("response.output_text.delta", **event_fields, delta=content_part["text"])
                        emit("response.output_text.done", **event_fields, text=content_part["text"])
                        emit("response.content_part.done", **event_fields, part=content_part)
                    emit("response.output_item.done", output_index=output_index, item=item)
            emit("response.completed", response={
                **base_response,
                "status": "completed",
                "output": output,
                "usage": _zero_responses_usage(),
            })
            self.wfile.flush()
        else:
            self.send_json({
                "id": rid, "object": "response", "created_at": int(time.time()), "status": "completed",
                "model": model_name, "output": output,
                "usage": _zero_responses_usage(),
            })

    # ─── /v1beta/models (Google Gemini CLI) ──────────────────────────────────

    def _handle_google_generate(self, body: bytes, stream: bool, model_name: str = None):
        req = self._parse_body(body)
        if not isinstance(req, dict):
            self.send_json(_error_body("invalid JSON"), 400)
            return
        model_name, model_id, think_mode, err, extra_fields = resolve_model(model_name or CONFIG["default_model"])
        if err:
            self.send_json(_error_body(err), 400)
            return

        tool_config = req.get("toolConfig", {})
        fc_mode = tool_config.get("functionCallingConfig", {}).get("mode", "AUTO")
        has_tools = bool(req.get("tools")) and fc_mode != "NONE"
        prompt, images = google_contents_to_prompt(req)
        if not prompt.strip():
            self.send_json(_error_body("empty content"), 400)
            return

        try:
            file_refs = _upload_images(images)
        except Exception as exc:
            self._send_upstream_error(exc)
            return
        log(f"Google API: model={model_name} stream={stream} tools={has_tools} prompt_len={len(prompt)}")

        contents = req.get("contents") if isinstance(req.get("contents"), list) else []
        system_instruction = req.get("systemInstruction")
        scope = self._client_scope()
        extra = {"tools": req.get("tools"), "tool_choice": tool_config}
        lookup_key, continuation = _lookup_continuation(
            scope,
            normalize_google_contents(contents[:-1], system_instruction),
            extra,
        )

        if stream and not has_tools:
            handle_out = {}
            events = generate_stream(
                prompt, model_id, think_mode, file_refs, extra_fields,
                continuation=continuation, handle_out=handle_out)
            try:
                first_event = next(events, None)
            except Exception as exc:
                self._send_upstream_error(exc)
                return
            if first_event is not None:
                events = itertools.chain([first_event], events)
            try:
                self._start_sse()
                finish_reason = "STOP"
                text_parts = []
                for event in events:
                    if event.get("type") == "delta" and event.get("text"):
                        text_parts.append(event["text"])
                        chunk_obj = {
                            "candidates": [{"content": {"parts": [{"text": event["text"]}], "role": "model"}, "index": 0}],
                            "modelVersion": model_name,
                        }
                        self.wfile.write(f"data: {json.dumps(chunk_obj, ensure_ascii=False)}\n\n".encode())
                        self.wfile.flush()
                    elif event.get("type") == "done":
                        finish_reason = "MAX_TOKENS" if event.get("finish_reason") == "length" else "STOP"
                if handle_out:
                    transcript = normalize_google_contents(
                        contents + [{"role": "model", "parts": [{"text": "".join(text_parts)}]}],
                        system_instruction,
                    )
                    _save_continuation(scope, transcript, extra, handle_out, lookup_key)
                final_chunk = {
                    "candidates": [{"finishReason": finish_reason, "index": 0}],
                    "modelVersion": model_name,
                }
                self.wfile.write(f"data: {json.dumps(final_chunk, ensure_ascii=False)}\n\n".encode())
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:
                log(f"Google stream error: {type(exc).__name__}: {exc}")
                try:
                    self.wfile.write(f"data: {self._sse_error_payload(exc)}\n\n".encode())
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
            return

        try:
            completion = _completed(generate(
                prompt, model_id, think_mode, file_refs, extra_fields,
                continuation=continuation))
        except Exception as exc:
            self._send_upstream_error(exc)
            return

        text = completion.text
        transcript = normalize_google_contents(
            contents + [{"role": "model", "parts": [{"text": text or ""}]}],
            system_instruction,
        )
        _save_continuation(scope, transcript, extra, completion, lookup_key)
        response_parts = []
        function_calls = []
        if has_tools and text:
            clean_text, function_calls = parse_google_function_calls(text, _declared_google_tool_names(req))
            if function_calls:
                if clean_text:
                    response_parts.append({"text": clean_text})
                for fc in function_calls:
                    response_parts.append({"functionCall": {"name": fc["name"], "args": fc["args"]}})
            else:
                response_parts.append({"text": text})
        elif text:
            response_parts.append({"text": text})
        if not response_parts:
            self._send_upstream_error(UpstreamError("Gemini upstream returned an empty response", 502, "empty_response"))
            return

        finish_reason = "MAX_TOKENS" if completion.finish_reason == "length" else "STOP"
        candidate = {
            "content": {"parts": response_parts, "role": "model"},
            "finishReason": finish_reason,
            "index": 0,
        }
        response_obj = {
            "candidates": [candidate],
            "modelVersion": model_name,
        }

        if stream:
            self._start_sse()
            self.wfile.write(f"data: {json.dumps(response_obj, ensure_ascii=False)}\n\n".encode())
            self.wfile.flush()
        else:
            self.send_json(response_obj)


class ThreadedServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64
