"""Offline tests for multi-turn conversation continuity."""
import http.client
import json
import threading
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs

import pytest

from gemini_web2api import gemini
from gemini_web2api import server as server_module
from gemini_web2api.config import CONFIG
from gemini_web2api.continuity import (
    ConversationHandle,
    ConversationStore,
    normalize_google_contents,
    normalize_openai_messages,
    transcript_key,
)
from gemini_web2api.gemini import _build_payload
from gemini_web2api.server import GeminiHandler, ThreadedServer
from gemini_web2api.wire import UpstreamError, completion_from_parsed, parse_body

FIXTURES = Path(__file__).parent / "fixtures"


def _decode_payload(payload):
    outer = json.loads(parse_qs(payload)["f.req"][0])
    return json.loads(outer[1])


def _frame(body_line):
    prefix = len(body_line.encode("utf-16-le")) // 2 + 2
    return f"{prefix}\n{body_line}\n"


def synthetic_body(conv="c_synth", resp="r_synth", rc="rc_synth", text="Hi"):
    candidate = [rc, [text], None, None, None, None, None, None, [2], "en"]
    inner = [None, [conv, resp], None, None, [candidate]]
    inner += [None] * (43 - len(inner))
    inner[42] = "3.5 Flash-Lite"
    line = json.dumps([["wrb.fr", None, json.dumps(inner)]])
    return ")]}'\n\n" + _frame(line)


class _FakeStreamResponse:
    def __init__(self, body, status_code=200):
        self.body = body
        self.status_code = status_code
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_text(self):
        yield self.body

    def read(self):
        return self.body.encode()


def _fake_stream_client(bodies):
    calls = []
    bodies = list(bodies)

    class _Client:
        def stream(self, *args, **kwargs):
            calls.append(kwargs)
            body = bodies.pop(0)
            if isinstance(body, tuple):
                return _FakeStreamResponse(body[0], status_code=body[1])
            return _FakeStreamResponse(body)

    return _Client(), calls


def test_payload_fresh_has_empty_conversation_slot():
    inner = _decode_payload(_build_payload("hello", 1, 4))
    assert inner[2] == ["", "", "", None, None, None, None, None, None, ""]
    assert inner[96] is None


def test_payload_continuation_sets_slot_and_followup_marker():
    handle = ConversationHandle("c_abc", "r_def", "rc_ghi")
    inner = _decode_payload(_build_payload("hello", 1, 4, continuation=handle))
    assert inner[2] == ["c_abc", "r_def", "rc_ghi", None, None, None, None, None, None, ""]
    assert inner[96] == 0


def test_parser_exposes_continuation_handle_from_fixture():
    raw = (FIXTURES / "resp1.txt").read_text(errors="replace")
    parsed = parse_body(raw)
    assert parsed.conversation_id == "c_0ba9bdbb2881652f"
    assert parsed.response_id == "r_8c076746edcce4dd"
    assert parsed.choice_id == "rc_3d61c55c8d39d608"
    completion = completion_from_parsed(parsed)
    assert completion.conversation_id == "c_0ba9bdbb2881652f"
    assert completion.response_id == "r_8c076746edcce4dd"
    assert completion.choice_id == "rc_3d61c55c8d39d608"


def test_store_is_lru_bounded_and_ttl_evicts():
    now = [0.0]
    store = ConversationStore(max_entries=2, ttl_sec=10, clock=lambda: now[0])
    a = ConversationHandle("c_a", "r_a", "rc_a")
    b = ConversationHandle("c_b", "r_b", "rc_b")
    c = ConversationHandle("c_c", "r_c", "rc_c")
    assert store.put("a", a)
    assert store.put("b", b)
    assert store.get("a") == a
    store.put("c", c)
    assert store.get("b") is None
    assert store.get("a") == a
    assert store.get("c") == c
    assert len(store) == 2
    now[0] = 11.0
    assert store.get("a") is None
    assert len(store) == 0


def test_store_rejects_incomplete_handle():
    store = ConversationStore()
    assert store.put("k", ConversationHandle("", "r_1", "")) is False
    assert store.get("k") is None


def test_normalizers_ignore_unstable_extra_fields():
    first = normalize_openai_messages([
        {"role": "user", "content": "hi", "cache_control": {"type": "ephemeral"}},
    ])
    second = normalize_openai_messages([{"role": "user", "content": "hi"}])
    assert transcript_key("open", first) == transcript_key("open", second)
    google_a = normalize_google_contents(
        [{"role": "user", "parts": [{"text": "hi"}]}])
    google_b = normalize_google_contents(
        [{"role": "user", "parts": [{"text": "hi", "thought": True}]}])
    assert google_a == google_b


@pytest.fixture
def api_server():
    origin = dict(CONFIG)
    CONFIG.update({
        "api_keys": [],
        "log_requests": False,
        "conversation_continuity": True,
        "temporary_chats": False,
        "retry_attempts": 1,
        "retry_delay_sec": 0,
    })
    server_module._CONVERSATIONS.clear()
    gemini.reset_cooldown()
    httpd = ThreadedServer(("127.0.0.1", 0), GeminiHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=5)
    server_module._CONVERSATIONS.clear()
    CONFIG.clear()
    CONFIG.update(origin)


def _post(port, payload, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    hdrs = {"Content-Type": "application/json"}
    hdrs.update(headers or {})
    connection.request("POST", "/v1/chat/completions", body=json.dumps(payload), headers=hdrs)
    response = connection.getresponse()
    body = response.read().decode()
    connection.close()
    return response.status, body


def test_second_turn_reuses_handle_and_edited_prefix_starts_fresh(api_server):
    bodies = [
        synthetic_body("c_turn1", "r_turn1", "rc_turn1", "Hi there"),
        synthetic_body("c_turn1", "r_turn2", "rc_turn2", "Second answer"),
        synthetic_body("c_edit", "r_edit", "rc_edit", "Fresh answer"),
    ]
    posted = []

    def fake_post(url, body, headers):
        posted.append(body.decode())
        return bodies.pop(0)

    turn_one = [{"role": "user", "content": "Hello"}]
    turn_two = [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hi there"},
        {"role": "user", "content": "Follow up"},
    ]
    edited = [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "EDITED"},
        {"role": "user", "content": "Follow up"},
    ]
    with mock.patch.object(gemini, "_post_sync", side_effect=fake_post):
        status, body = _post(api_server, {"model": "gemini-web", "messages": turn_one})
        assert status == 200
        assert json.loads(body)["choices"][0]["message"]["content"] == "Hi there"

        status, body = _post(api_server, {"model": "gemini-web", "messages": turn_two})
        assert status == 200
        assert json.loads(body)["choices"][0]["message"]["content"] == "Second answer"

        status, body = _post(api_server, {"model": "gemini-web", "messages": edited})
        assert status == 200
        assert json.loads(body)["choices"][0]["message"]["content"] == "Fresh answer"

    assert len(posted) == 3
    first_inner = _decode_payload(posted[0])
    second_inner = _decode_payload(posted[1])
    third_inner = _decode_payload(posted[2])
    assert first_inner[2][0] == ""
    assert second_inner[2][:3] == ["c_turn1", "r_turn1", "rc_turn1"]
    assert second_inner[96] == 0
    assert third_inner[2][:3] == ["", "", ""]


def test_continuation_failure_falls_back_to_fresh_and_discards_stale(api_server):
    bodies = [
        synthetic_body("c_first", "r_first", "rc_first", "First"),
        "unused",
        synthetic_body("c_fresh", "r_fresh", "rc_fresh", "Recovered"),
    ]
    posted = []

    def fake_post(url, body, headers):
        posted.append(body.decode())
        item = bodies.pop(0)
        if item == "unused":
            raise UpstreamError("rejected continuation", 502, "upstream_rejected")
        return item

    turn_one = [{"role": "user", "content": "Hello"}]
    turn_two = [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "First"},
        {"role": "user", "content": "Again"},
    ]
    with mock.patch.object(gemini, "_post_sync", side_effect=fake_post):
        status, _ = _post(api_server, {"model": "gemini-web", "messages": turn_one})
        assert status == 200
        status, body = _post(api_server, {"model": "gemini-web", "messages": turn_two})
        assert status == 200
        assert json.loads(body)["choices"][0]["message"]["content"] == "Recovered"

    assert len(posted) == 3
    assert _decode_payload(posted[1])[2][:3] == ["c_first", "r_first", "rc_first"]
    assert _decode_payload(posted[2])[2][:3] == ["", "", ""]

    # The stale entry for the failed prefix was discarded: a repeat turn is fresh.
    bodies2 = [synthetic_body("c_again", "r_again", "rc_again", "Again fresh")]
    posted2 = []

    def fake_post2(url, body, headers):
        posted2.append(body.decode())
        return bodies2.pop(0)

    with mock.patch.object(gemini, "_post_sync", side_effect=fake_post2):
        status, _ = _post(api_server, {"model": "gemini-web", "messages": turn_two})
        assert status == 200
    assert _decode_payload(posted2[0])[2][:3] == ["", "", ""]


def test_api_keys_do_not_share_continuation_handles(api_server):
    CONFIG["api_keys"] = ["key-one", "key-two"]
    bodies = [
        synthetic_body("c_k1", "r_k1", "rc_k1", "Key one reply"),
        synthetic_body("c_k2", "r_k2", "rc_k2", "Key two reply"),
        synthetic_body("c_k1", "r_k1b", "rc_k1b", "Key one continued"),
        synthetic_body("c_k2b", "r_k2b", "rc_k2b", "Key two fresh"),
    ]
    posted = []

    def fake_post(url, body, headers):
        posted.append(body.decode())
        return bodies.pop(0)

    turn_one = [{"role": "user", "content": "Hello"}]
    turn_two = [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Key two reply"},
        {"role": "user", "content": "Next"},
    ]
    with mock.patch.object(gemini, "_post_sync", side_effect=fake_post):
        status, _ = _post(api_server, {"model": "gemini-web", "messages": turn_one},
                          {"Authorization": "Bearer key-one"})
        assert status == 200
        status, _ = _post(api_server, {"model": "gemini-web", "messages": turn_one},
                          {"Authorization": "Bearer key-two"})
        assert status == 200

        # key-two's transcript continues key-two's own conversation.
        status, _ = _post(api_server, {"model": "gemini-web", "messages": turn_two},
                          {"Authorization": "Bearer key-two"})
        assert status == 200
        # key-one has no entry for this transcript (different scope).
        status, _ = _post(api_server, {"model": "gemini-web", "messages": turn_two},
                          {"Authorization": "Bearer key-one"})
        assert status == 200

    assert _decode_payload(posted[2])[2][:3] == ["c_k2", "r_k2", "rc_k2"]
    assert _decode_payload(posted[3])[2][:3] == ["", "", ""]


def test_continuity_disabled_by_temporary_chats_and_config(api_server):
    bodies = [
        synthetic_body("c_1", "r_1", "rc_1", "Reply"),
        synthetic_body("c_2", "r_2", "rc_2", "Reply2"),
    ]
    posted = []

    def fake_post(url, body, headers):
        posted.append(body.decode())
        return bodies.pop(0)

    turn_one = [{"role": "user", "content": "Hello"}]
    turn_two = [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Reply"},
        {"role": "user", "content": "Next"},
    ]
    with mock.patch.object(gemini, "_post_sync", side_effect=fake_post):
        status, _ = _post(api_server, {"model": "gemini-web", "messages": turn_one})
        assert status == 200
        CONFIG["conversation_continuity"] = False
        status, _ = _post(api_server, {"model": "gemini-web", "messages": turn_two})
        assert status == 200

    assert _decode_payload(posted[1])[2][:3] == ["", "", ""]


def test_streaming_turn_stores_handle_for_next_turn(api_server):
    fake_calls = []

    def fake_stream(prompt, model_id, think_mode, file_refs=None, extra_fields=None,
                    continuation=None, handle_out=None):
        fake_calls.append(continuation)
        yield {"type": "delta", "text": "Stream"}
        yield {"type": "delta", "text": "ed answer"}
        if handle_out is not None:
            handle_out.update({
                "conversation_id": "c_stream",
                "response_id": "r_stream",
                "choice_id": "rc_stream",
            })
        yield {"type": "done", "finish_reason": "stop", "served_model": "3.5 Flash-Lite"}

    turn_one = [{"role": "user", "content": "Hello"}]
    turn_two = [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Streamed answer"},
        {"role": "user", "content": "Next"},
    ]
    with mock.patch.object(server_module, "generate_stream", side_effect=fake_stream):
        status, body = _post(api_server, {"model": "gemini-web", "messages": turn_one, "stream": True})
        assert status == 200
        assert '"content": "Stream"' in body
        assert '"content": "ed answer"' in body
        status, body = _post(api_server, {"model": "gemini-web", "messages": turn_two, "stream": True})
        assert status == 200

    assert fake_calls[0] is None
    assert fake_calls[1] is not None
    assert fake_calls[1].conversation_id == "c_stream"
    assert fake_calls[1].response_id == "r_stream"
    assert fake_calls[1].choice_id == "rc_stream"


def test_generate_stream_continuation_falls_back_to_fresh(monkeypatch):
    handle = ConversationHandle("c_old", "r_old", "rc_old")
    client, calls = _fake_stream_client([
        (synthetic_body("c_ignored", "r_ignored", "rc_ignored", "should not parse"), 400),
        synthetic_body("c_fresh", "r_fresh", "rc_fresh", "Fresh stream"),
    ])
    monkeypatch.setattr(gemini, "HAS_HTTPX", True)
    monkeypatch.setattr(gemini, "_get_httpx_client", lambda: client)
    monkeypatch.setattr(gemini.time, "sleep", lambda *_: None)
    CONFIG["retry_attempts"] = 1
    handle_out = {}
    events = list(gemini.generate_stream(
        "hi", 1, 4, continuation=handle, handle_out=handle_out))
    deltas = "".join(e["text"] for e in events if e["type"] == "delta")
    assert deltas == "Fresh stream"
    assert len(calls) == 2
    first_inner = _decode_payload(calls[0]["content"])
    second_inner = _decode_payload(calls[1]["content"])
    assert first_inner[2][:3] == ["c_old", "r_old", "rc_old"]
    assert second_inner[2][:3] == ["", "", ""]
    assert handle_out["continuation_fallback"] is True
    assert handle_out["response_id"] == "r_fresh"


def test_generate_stream_success_captures_handle(monkeypatch):
    handle = ConversationHandle("c_old", "r_old", "rc_old")
    client, calls = _fake_stream_client([
        synthetic_body("c_same", "r_next", "rc_next", "Continued"),
    ])
    monkeypatch.setattr(gemini, "HAS_HTTPX", True)
    monkeypatch.setattr(gemini, "_get_httpx_client", lambda: client)
    handle_out = {}
    events = list(gemini.generate_stream("hi", 1, 4, continuation=handle, handle_out=handle_out))
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "Continued"
    inner = _decode_payload(calls[0]["content"])
    assert inner[2][:3] == ["c_old", "r_old", "rc_old"]
    assert handle_out["conversation_id"] == "c_same"
    assert handle_out["response_id"] == "r_next"
    assert handle_out["choice_id"] == "rc_next"
    assert handle_out.get("continuation_fallback") is not True
