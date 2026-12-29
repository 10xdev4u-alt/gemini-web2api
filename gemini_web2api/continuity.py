"""Multi-turn conversation continuity: handle store and prefix keys.

An OpenAI client re-sends the whole message list on every turn, so a Gemini
web continuation handle (``[conversation_id, response_id, choice_id]``) is
stored against a hash of the transcript *before* the new user turn. A later
request with the same prefix finds the handle; an edited or truncated prefix
hashes differently and starts a fresh conversation.
"""
import hashlib
import json
import threading
import time
from collections import OrderedDict


class ConversationHandle:
    __slots__ = ("conversation_id", "response_id", "choice_id", "created_at")

    def __init__(self, conversation_id, response_id, choice_id="", created_at=None):
        self.conversation_id = conversation_id
        self.response_id = response_id
        self.choice_id = choice_id or ""
        self.created_at = created_at

    @property
    def valid(self) -> bool:
        return (
            isinstance(self.conversation_id, str) and bool(self.conversation_id)
            and isinstance(self.response_id, str) and bool(self.response_id)
        )

    def __eq__(self, other):
        return (
            isinstance(other, ConversationHandle)
            and self.conversation_id == other.conversation_id
            and self.response_id == other.response_id
            and self.choice_id == other.choice_id
        )

    def __repr__(self):
        return (
            f"ConversationHandle(conversation_id={self.conversation_id!r}, "
            f"response_id={self.response_id!r}, choice_id={self.choice_id!r})"
        )


class ConversationStore:
    """Bounded, thread-safe LRU mapping of transcript key -> handle."""

    def __init__(self, max_entries=256, ttl_sec=1800, clock=time.monotonic):
        self._lock = threading.Lock()
        self._entries = OrderedDict()
        self._max_entries = max(1, int(max_entries))
        self._ttl_sec = max(1, int(ttl_sec))
        self._clock = clock

    def configure(self, max_entries=None, ttl_sec=None):
        with self._lock:
            if max_entries is not None:
                self._max_entries = max(1, int(max_entries))
            if ttl_sec is not None:
                self._ttl_sec = max(1, int(ttl_sec))
            self._purge_expired_locked()
            self._trim_locked()

    def _purge_expired_locked(self):
        now = self._clock()
        expired = [k for k, (_, ts) in self._entries.items() if now - ts > self._ttl_sec]
        for key in expired:
            self._entries.pop(key, None)

    def _trim_locked(self):
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def get(self, key):
        if not key:
            return None
        with self._lock:
            self._purge_expired_locked()
            entry = self._entries.get(key)
            if entry is None:
                return None
            self._entries.move_to_end(key)
            return entry[0]

    def put(self, key, handle):
        if not key or not isinstance(handle, ConversationHandle) or not handle.valid:
            return False
        with self._lock:
            self._purge_expired_locked()
            if handle.created_at is None:
                handle.created_at = self._clock()
            self._entries[key] = (handle, self._clock())
            self._entries.move_to_end(key)
            self._trim_locked()
            return True

    def discard(self, key):
        if not key:
            return
        with self._lock:
            self._entries.pop(key, None)

    def clear(self):
        with self._lock:
            self._entries.clear()

    def __len__(self):
        with self._lock:
            self._purge_expired_locked()
            return len(self._entries)


def _normalize_openai_message(msg) -> dict:
    if not isinstance(msg, dict):
        return {"role": "", "content": msg}
    normalized = {
        "role": msg.get("role", ""),
        "content": msg.get("content", ""),
    }
    if msg.get("name"):
        normalized["name"] = msg["name"]
    if msg.get("tool_call_id"):
        normalized["tool_call_id"] = msg["tool_call_id"]
    tool_calls = msg.get("tool_calls")
    if tool_calls:
        normalized["tool_calls"] = [
            {
                "id": tc.get("id", ""),
                "name": (tc.get("function") or {}).get("name", ""),
                "arguments": (tc.get("function") or {}).get("arguments", ""),
            }
            for tc in tool_calls
            if isinstance(tc, dict)
        ]
    return normalized


def normalize_openai_messages(messages) -> list:
    if not isinstance(messages, list):
        return []
    return [_normalize_openai_message(msg) for msg in messages]


def normalize_google_contents(contents, system_instruction=None) -> list:
    normalized = []
    if isinstance(system_instruction, dict):
        text = "".join(
            p.get("text", "")
            for p in system_instruction.get("parts", [])
            if isinstance(p, dict)
        )
        if text:
            normalized.append({"role": "system", "text": text})
    if isinstance(contents, list):
        for item in contents:
            if not isinstance(item, dict):
                normalized.append({"role": "", "parts": item})
                continue
            parts = []
            for part in item.get("parts", []) or []:
                if not isinstance(part, dict):
                    parts.append(part)
                elif part.get("text") is not None:
                    parts.append({"text": part.get("text", "")})
                else:
                    parts.append({"part": sorted(k for k in part.keys())})
            normalized.append({"role": item.get("role", "user"), "parts": parts})
    return normalized


def transcript_key(scope: str, items: list, extra=None) -> str:
    payload = {
        "v": 1,
        "scope": scope,
        "items": items,
        "extra": extra,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
