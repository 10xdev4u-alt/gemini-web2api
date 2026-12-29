"""Parser for the Gemini StreamGenerate wire format.

The wire contract lives in the repository's R&D notes (NEWG-101):

* With ``rt=c`` the body is ``)]}'`` then repeating ``<n>\\n<json array>\\n``.
  ``<n>`` is the UTF-16 code-unit length of the JSON plus two, *not* a byte
  count, so frames are split on newlines but the numbers are never trusted.
* Without ``rt=c`` the body is one JSON array of ``wrb.fr`` envelopes.
* Each candidate is a list shaped like ``[rc_id, [text, ...], ..., [state], ...]``
  where state ``[1]`` means a partial snapshot and ``[2]`` means final.
* Real errors arrive as ``["er", ..., status, ..., code]`` / ``["e", ...]``
  envelopes, not as prose.
"""
import json
import re

STREAMING_STATE = 1
FINAL_STATE = 2

DEFAULT_COOLDOWN_SEC = 420


class UpstreamError(RuntimeError):
    def __init__(self, message, status=502, code="upstream_error", retry_after=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.retry_after = retry_after


class ThrottledError(UpstreamError):
    def __init__(self, message="Gemini upstream is rate limiting this IP", retry_after=DEFAULT_COOLDOWN_SEC):
        super().__init__(message, status=429, code="upstream_throttled", retry_after=retry_after)


class Completion:
    __slots__ = (
        "text", "finish_reason", "served_model", "state",
        "conversation_id", "response_id", "choice_id",
        "continued", "continuation_fallback",
    )

    def __init__(self, text="", finish_reason="stop", served_model=None, state=None,
                 conversation_id=None, response_id=None, choice_id=None,
                 continued=False, continuation_fallback=False):
        self.text = text
        self.finish_reason = finish_reason
        self.served_model = served_model
        self.state = state
        self.conversation_id = conversation_id
        self.response_id = response_id
        self.choice_id = choice_id
        self.continued = continued
        self.continuation_fallback = continuation_fallback


class ParsedResponse:
    __slots__ = (
        "raw_text", "state", "served_model", "conversation_id", "response_id",
        "choice_id", "quota_limited", "has_candidate",
    )

    def __init__(self):
        self.raw_text = ""
        self.state = None
        self.served_model = None
        self.conversation_id = None
        self.response_id = None
        self.choice_id = None
        self.quota_limited = False
        self.has_candidate = False

    @property
    def text(self):
        return clean_text(self.raw_text)

    @property
    def finish_reason(self):
        return "stop" if self.state == FINAL_STATE else "length"


_CODE_REF_RE = re.compile(
    r'```(?:python|javascript|text)\?code_(?:reference|stdout)&code_event_index=\d+\n.*?```\n?',
    re.DOTALL,
)
_CARD_RE = re.compile(r'http://googleusercontent\.com/card_content/\d+\n?')
_UI_GROUP_RE = re.compile(r'<ElicitationsGroup\b[^>]*>.*?</ElicitationsGroup>', re.DOTALL)
_UI_SELF_CLOSING_RE = re.compile(r'<(?:FollowUp|Elicitation|FollowUpSuggestion)\b[^>]*?/>', re.DOTALL)
_BARD_ERROR_RE = re.compile(r'BardErrorInfo[^\[]*\[(\d+)')


def clean_text(text: str, strip: bool = True) -> str:
    text = _CODE_REF_RE.sub("", text)
    text = _CARD_RE.sub("", text)
    text = _UI_GROUP_RE.sub("", text)
    text = _UI_SELF_CLOSING_RE.sub("", text)
    return text.strip() if strip else text


def frame_prefix_for(json_text: str) -> int:
    """The UTF-16 code-unit prefix length Google writes before a frame."""
    return len(json_text.encode("utf-16-le")) // 2 + 2


def iter_json_payloads(raw: str):
    """Yield every JSON value in a response body, framed or unframed."""
    if not isinstance(raw, str):
        return
    text = raw
    if text.startswith(")]}'"):
        nl = text.find("\n")
        text = text[nl + 1:] if nl != -1 else ""
    stripped = text.strip()
    if not stripped:
        return
    try:
        yield json.loads(stripped)
        return
    except json.JSONDecodeError:
        pass
    buf = ""
    for line in text.split("\n"):
        s = line.strip()
        if not s or s.isdigit():
            continue
        buf += line + "\n"
        try:
            value = json.loads(buf)
        except json.JSONDecodeError:
            continue
        yield value
        buf = ""


def _walk_lists(node):
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, list):
            yield current
            for item in reversed(current):
                if isinstance(item, (list, dict)):
                    stack.append(item)
        elif isinstance(current, dict):
            for item in reversed(list(current.values())):
                if isinstance(item, (list, dict)):
                    stack.append(item)


def _is_candidate(node) -> bool:
    return (
        isinstance(node, list)
        and len(node) >= 2
        and isinstance(node[0], str)
        and node[0].startswith("rc_")
        and isinstance(node[1], list)
        and all(isinstance(seg, str) for seg in node[1])
    )


def iter_candidates(node):
    """DFS for candidate lists, tolerant of index drift in the inner document."""
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, list):
            if _is_candidate(current):
                yield current
                continue
            stack.extend(reversed(current))


def candidate_state(candidate) -> int:
    if not isinstance(candidate, list) or len(candidate) <= 8:
        return None
    state = candidate[8]
    if isinstance(state, list) and state and isinstance(state[0], int):
        return state[0]
    if isinstance(state, int):
        return state
    return None


def iter_inner_docs(value):
    """Yield decoded inner documents from ``wrb.fr`` envelopes."""
    for node in _walk_lists(value):
        if (
            len(node) >= 3
            and node[0] == "wrb.fr"
            and isinstance(node[2], str)
        ):
            try:
                inner = json.loads(node[2])
            except json.JSONDecodeError:
                continue
            if isinstance(inner, list):
                yield inner


def _apply_inner(result: ParsedResponse, inner: list):
    if len(inner) > 1 and isinstance(inner[1], list) and len(inner[1]) >= 2:
        if isinstance(inner[1][0], str):
            result.conversation_id = inner[1][0]
        if isinstance(inner[1][1], str):
            result.response_id = inner[1][1]
    if len(inner) > 42 and isinstance(inner[42], str):
        result.served_model = inner[42]
    if len(inner) > 54:
        try:
            if "usage limit" in json.dumps(inner[54]).lower():
                result.quota_limited = True
        except (TypeError, ValueError):
            pass

    candidates = list(iter_candidates(inner))
    if not candidates and len(inner) > 4 and isinstance(inner[4], list):
        for part in inner[4]:
            if isinstance(part, list) and len(part) > 1 and isinstance(part[1], list):
                candidates.append(part)
    for candidate in candidates:
        if (
            result.choice_id is None
            and isinstance(candidate[0], str)
            and candidate[0].startswith("rc_")
        ):
            result.choice_id = candidate[0]
        if len(candidate) > 1 and isinstance(candidate[1], list):
            text = "".join(seg for seg in candidate[1] if isinstance(seg, str))
            if text:
                result.raw_text = text
                result.has_candidate = True
        state = candidate_state(candidate)
        if state is not None:
            result.state = state


def _error_from_value(value):
    status = None
    code = None
    reason = None
    found = False
    for node in _walk_lists(value):
        if not node or not isinstance(node[0], str):
            continue
        if node[0] == "er":
            found = True
            if len(node) > 5 and isinstance(node[5], int):
                status = node[5]
            if len(node) > 9 and isinstance(node[9], int):
                code = node[9]
    if not found:
        return None
    for node in _walk_lists(value):
        if node and isinstance(node[0], str) and node[0] == "e":
            for idx in (4, 3):
                if len(node) > idx and isinstance(node[idx], int):
                    reason = node[idx]
                    break
            if reason is not None:
                break
    if code == 9 or status in (429, 405):
        return ThrottledError(retry_after=DEFAULT_COOLDOWN_SEC)
    return UpstreamError(
        f"Gemini upstream rejected the request (status={status}, code={code}, reason={reason})",
        status=502,
        code="upstream_rejected",
    )


def error_from_body(raw: str):
    """Return an UpstreamError if the body carries an ``er``/``e`` envelope."""
    for value in iter_json_payloads(raw):
        err = _error_from_value(value)
        if err:
            return err
    match = _BARD_ERROR_RE.search(raw or "")
    if match:
        return UpstreamError(
            f"Gemini upstream rejected the request (BardErrorInfo {match.group(1)})",
            status=502,
            code="bard_error_info",
        )
    return None


def parse_body(raw: str) -> ParsedResponse:
    """Parse a StreamGenerate body frame by frame and envelope by envelope."""
    result = ParsedResponse()
    for value in iter_json_payloads(raw):
        err = _error_from_value(value)
        if err:
            raise err
        for inner in iter_inner_docs(value):
            _apply_inner(result, inner)
    match = _BARD_ERROR_RE.search(raw or "")
    if match and not result.has_candidate:
        raise UpstreamError(
            f"Gemini upstream rejected the request (BardErrorInfo {match.group(1)})",
            status=502,
            code="bard_error_info",
        )
    return result


def parse_stream_line(line: str) -> ParsedResponse:
    stripped = line.strip()
    if not stripped or stripped.isdigit() or stripped.startswith(")]}'"):
        return ParsedResponse()
    return parse_body(line)


def completion_from_parsed(parsed: ParsedResponse) -> Completion:
    text = parsed.text if parsed.has_candidate else ""
    if not text.strip():
        raise UpstreamError(
            "Gemini upstream returned an empty response",
            status=502,
            code="empty_response",
        )
    return Completion(
        text=text,
        finish_reason=parsed.finish_reason,
        served_model=parsed.served_model,
        state=parsed.state,
        conversation_id=parsed.conversation_id,
        response_id=parsed.response_id,
        choice_id=parsed.choice_id,
    )
