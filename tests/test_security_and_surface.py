"""Auth gate, routing, SSRF guard, CORS, body cap, error surface, tools parser."""
import http.client
import http.server
import json
import threading
import urllib.error
from unittest import mock

import pytest

from gemini_web2api import gemini, multimodal, server, tools
from gemini_web2api.config import CONFIG, DEFAULT_CONFIG
from gemini_web2api.gemini import reset_cooldown, sanitize_log
from gemini_web2api.models import PUBLIC_MODELS, resolve_model
from gemini_web2api.server import GeminiHandler, ThreadedServer
from gemini_web2api.wire import ThrottledError, UpstreamError

KEY = "sk-test-constant-time-key"


@pytest.fixture(autouse=True)
def restore_config():
    original = dict(CONFIG)
    CONFIG.clear()
    CONFIG.update(DEFAULT_CONFIG)
    CONFIG["log_requests"] = False
    reset_cooldown()
    yield
    CONFIG.clear()
    CONFIG.update(original)
    reset_cooldown()


@pytest.fixture
def api_server():
    CONFIG["api_keys"] = [KEY]
    srv = ThreadedServer(("127.0.0.1", 0), GeminiHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def request(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    hdrs = {"Content-Type": "application/json"}
    hdrs.update(headers or {})
    payload = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
    conn.request(method, path, body=payload, headers=hdrs)
    resp = conn.getresponse()
    data = resp.read().decode()
    result = (resp.status, dict(resp.getheaders()), data)
    conn.close()
    return result


# ─── Auth gate ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", [
    "/x:generateContent",
    "/v1beta/models/gemini-web:generateContent",
    "/v1beta/models/gemini-web:streamGenerateContent",
    "/v1/chat/completions",
    "/v1/responses",
    "/v1/models",
    "/v1beta/models",
])
def test_every_non_public_route_requires_auth(api_server, path):
    method = "GET" if path.endswith("models") else "POST"
    status, _, _ = request(api_server, method, path, {} if method == "POST" else None)
    assert status == 401


def test_health_root_is_public(api_server):
    status, _, body = request(api_server, "GET", "/")
    assert status == 200
    assert json.loads(body) == {"status": "ok"}


def test_bypass_path_with_valid_key_is_404_not_forwarded(api_server):
    with mock.patch("gemini_web2api.server.generate") as generate:
        status, _, _ = request(
            api_server, "POST", "/x:generateContent", {"contents": []},
            headers={"Authorization": f"Bearer {KEY}"},
        )
    assert status == 404
    generate.assert_not_called()


@pytest.mark.parametrize("headers", [
    {"Authorization": f"Bearer {KEY}"},
    {"x-api-key": KEY},
    {"x-goog-api-key": KEY},
])
def test_valid_key_accepted_from_headers(api_server, headers):
    status, _, _ = request(api_server, "GET", "/v1/models", headers=headers)
    assert status == 200


def test_wrong_key_is_rejected(api_server):
    status, _, _ = request(api_server, "GET", "/v1/models", headers={"Authorization": "Bearer wrong"})
    assert status == 401


def test_query_key_auth_works_and_routing_survives(api_server):
    status, _, body = request(api_server, "GET", f"/v1/models?key={KEY}")
    assert status == 200
    assert [m["id"] for m in json.loads(body)["data"]] == list(PUBLIC_MODELS.keys())


def test_query_key_routing_on_post_routes(api_server):
    with mock.patch("gemini_web2api.server.generate", return_value="ok") as generate:
        status, _, _ = request(
            api_server, "POST", f"/v1/chat/completions?key={KEY}",
            {"model": "gemini-web", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert status == 200
        status, _, _ = request(
            api_server, "POST", f"/v1/responses?key={KEY}",
            {"model": "gemini-web", "input": "hi"},
        )
        assert status == 200
    assert generate.call_count == 2


def test_wrong_query_key_is_rejected_even_on_unknown_path(api_server):
    status, _, _ = request(api_server, "POST", "/x:generateContent?key=wrong", {})
    assert status == 401


def test_query_key_is_redacted_from_logs(api_server, capsys):
    CONFIG["log_requests"] = True
    request(api_server, "GET", f"/v1/models?key={KEY}")
    captured = capsys.readouterr()
    assert "key=" in captured.err
    assert KEY not in captured.err


def test_sanitize_log_strips_newlines_and_keys():
    line = sanitize_log(f'GET /v1/models?key={KEY} HTTP/1.1\nForgebot "GET /admin" 200')
    assert KEY not in line
    assert "\n" not in line


@pytest.mark.parametrize("param", ["%6bey", "%6Bey", "KE%79"])
def test_percent_encoded_key_name_is_redacted(param):
    line = sanitize_log(f"POST /v1/models?{param}={KEY}&x=1 HTTP/1.1")
    assert KEY not in line
    assert "[redacted]" in line
    assert "x=1" in line


def test_sanitize_log_stays_linear_on_question_mark_flood():
    import time as _time

    flood = "/?" + "?" * 16384
    started = _time.perf_counter()
    sanitize_log(flood)
    assert _time.perf_counter() - started < 1.0


def test_encoded_key_query_authenticates_and_is_redacted_from_logs(api_server, capsys):
    CONFIG["log_requests"] = True
    status, _, _ = request(api_server, "GET", f"/v1/models?%6bey={KEY}")
    captured = capsys.readouterr()
    assert status == 200
    assert KEY not in captured.err


# ─── CORS / body cap / error mapping ─────────────────────────────────────────


def test_cors_is_same_origin_by_default(api_server):
    status, headers, _ = request(api_server, "GET", "/", headers={"Origin": "https://evil.example"})
    assert status == 200
    assert "Access-Control-Allow-Origin" not in headers


def test_cors_widens_when_configured(api_server):
    CONFIG["cors_origins"] = ["https://app.example"]
    status, headers, _ = request(api_server, "GET", "/", headers={"Origin": "https://app.example"})
    assert status == 200
    assert headers.get("Access-Control-Allow-Origin") == "https://app.example"
    status, headers, _ = request(api_server, "GET", "/", headers={"Origin": "https://evil.example"})
    assert "Access-Control-Allow-Origin" not in headers


def test_body_cap_rejects_oversized_request(api_server):
    CONFIG["max_body_bytes"] = 64
    status, _, _ = request(
        api_server, "POST", "/v1/chat/completions",
        {"model": "gemini-web", "messages": [{"role": "user", "content": "x" * 500}]},
        headers={"Authorization": f"Bearer {KEY}"},
    )
    assert status == 413


def test_throttle_maps_to_429_with_retry_after(api_server):
    with mock.patch("gemini_web2api.server.generate", side_effect=ThrottledError(retry_after=42)):
        status, headers, body = request(
            api_server, "POST", "/v1/chat/completions",
            {"model": "gemini-web", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {KEY}"},
        )
    assert status == 429
    assert headers.get("Retry-After") == "42"
    assert json.loads(body)["error"]["code"] == "upstream_throttled"


def test_upstream_error_does_not_leak_exception_text(api_server):
    with mock.patch("gemini_web2api.server.generate", side_effect=RuntimeError("secret internal detail")):
        status, _, body = request(
            api_server, "POST", "/v1/chat/completions",
            {"model": "gemini-web", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {KEY}"},
        )
    assert status == 500
    assert "secret internal detail" not in body


def test_empty_upstream_is_an_error_not_null_content(api_server):
    with mock.patch("gemini_web2api.server.generate", return_value=""):
        status, _, body = request(
            api_server, "POST", "/v1/chat/completions",
            {"model": "gemini-web", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {KEY}"},
        )
    assert status == 502
    assert json.loads(body)["error"]["code"] == "empty_response"


def test_usage_is_zero_not_invented(api_server):
    with mock.patch("gemini_web2api.server.generate", return_value="hello"):
        _, _, body = request(
            api_server, "POST", "/v1/chat/completions",
            {"model": "gemini-web", "messages": [{"role": "user", "content": "a much longer prompt"}]},
            headers={"Authorization": f"Bearer {KEY}"},
        )
    assert json.loads(body)["usage"] == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def test_models_endpoint_advertises_single_anonymous_model(api_server):
    _, _, body = request(api_server, "GET", "/v1/models", headers={"Authorization": f"Bearer {KEY}"})
    models = json.loads(body)["data"]
    assert [m["id"] for m in models] == ["gemini-web"]


def test_unknown_model_alias_still_resolves_to_web():
    name, mode, think, err, _ = resolve_model("gemini-3.6-flash")
    assert err is None
    assert name == "gemini-3.6-flash"


def test_default_model_is_the_advertised_model():
    assert DEFAULT_CONFIG["default_model"] == "gemini-web"
    assert DEFAULT_CONFIG["default_model"] in PUBLIC_MODELS


# ─── Streaming finish / error contract ───────────────────────────────────────


def test_stream_emits_finish_reason_and_done(api_server):
    events = iter([
        {"type": "delta", "text": "hi"},
        {"type": "done", "finish_reason": "length"},
    ])
    with mock.patch("gemini_web2api.server.generate_stream", return_value=events):
        status, headers, body = request(
            api_server, "POST", "/v1/chat/completions",
            {"model": "gemini-web", "messages": [{"role": "user", "content": "hi"}], "stream": True},
            headers={"Authorization": f"Bearer {KEY}"},
        )
    assert status == 200
    assert headers["Content-Type"] == "text/event-stream"
    chunks = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: {")]
    assert chunks[-1]["choices"][0]["finish_reason"] == "length"
    assert body.endswith("data: [DONE]\n\n")


def test_stream_midstream_error_emits_error_and_done(api_server):
    def failing_stream(*args, **kwargs):
        yield {"type": "delta", "text": "part"}
        raise UpstreamError("upstream connection dropped", 502, "upstream_error")

    with mock.patch("gemini_web2api.server.generate_stream", side_effect=failing_stream):
        status, _, body = request(
            api_server, "POST", "/v1/chat/completions",
            {"model": "gemini-web", "messages": [{"role": "user", "content": "hi"}], "stream": True},
            headers={"Authorization": f"Bearer {KEY}"},
        )
    assert status == 200
    assert '"error"' in body
    assert body.endswith("data: [DONE]\n\n")


def _stream_payload(text, state=2):
    inner = [None, ["c_1", "r_1"], None, None,
             [["rc_1", [text], None, None, None, None, None, None, [state], "en"]]]
    inner += [None] * (43 - len(inner))
    inner[42] = "3.5 Flash-Lite"
    return json.dumps([["wrb.fr", None, json.dumps(inner)]])


class _FakeStreamResponse:
    status_code = 200
    headers = {}

    def __init__(self, lines, error=None):
        self.lines = lines
        self.error = error

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_text(self):
        for line in self.lines:
            yield line + "\n"
        if self.error:
            raise self.error


def _fake_client(lines, error=None):
    calls = []

    class _Client:
        def stream(self, *args, **kwargs):
            calls.append(kwargs)
            return _FakeStreamResponse(lines, error)

    return _Client(), calls


def test_stream_error_payload_from_generate_stream(monkeypatch):
    client, calls = _fake_client([")]}'"], error=ConnectionResetError("upstream connection dropped"))
    monkeypatch.setattr(gemini, "HAS_HTTPX", True)
    monkeypatch.setattr(gemini, "_get_httpx_client", lambda: client)
    monkeypatch.setattr(gemini.time, "sleep", lambda *_: None)
    CONFIG["retry_attempts"] = 2
    with pytest.raises(ConnectionResetError):
        list(gemini.generate_stream("hi", 1, 4))
    assert len(calls) == 2


def test_generate_stream_streams_deltas_from_production_parser(monkeypatch):
    lines = [_stream_payload("Hel", state=1), _stream_payload("Hello", state=2)]
    client, _ = _fake_client(lines)
    monkeypatch.setattr(gemini, "HAS_HTTPX", True)
    monkeypatch.setattr(gemini, "_get_httpx_client", lambda: client)
    events = list(gemini.generate_stream("hi", 1, 4))
    deltas = [e["text"] for e in events if e["type"] == "delta"]
    assert "".join(deltas) == "Hello"
    assert events[-1] == {"type": "done", "finish_reason": "stop", "served_model": "3.5 Flash-Lite"}


def test_stream_initial_throttle_returns_429_with_retry_after(api_server):
    def throttled(*args, **kwargs):
        raise ThrottledError(retry_after=30)
        yield  # pragma: no cover

    with mock.patch("gemini_web2api.server.generate_stream", side_effect=throttled):
        status, headers, body = request(
            api_server, "POST", "/v1/chat/completions",
            {"model": "gemini-web", "messages": [{"role": "user", "content": "hi"}], "stream": True},
            headers={"Authorization": f"Bearer {KEY}"},
        )
    assert status == 429
    assert headers.get("Retry-After") == "30"
    assert headers.get("Content-Type") == "application/json"
    assert json.loads(body)["error"]["code"] == "upstream_throttled"


def test_google_stream_initial_throttle_returns_429_with_retry_after(api_server):
    def throttled(*args, **kwargs):
        raise ThrottledError(retry_after=45)
        yield  # pragma: no cover

    with mock.patch("gemini_web2api.server.generate_stream", side_effect=throttled):
        status, headers, body = request(
            api_server, "POST", "/v1beta/models/gemini-web:streamGenerateContent",
            {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
            headers={"Authorization": f"Bearer {KEY}"},
        )
    assert status == 429
    assert headers.get("Retry-After") == "45"
    assert json.loads(body)["error"]["code"] == "upstream_throttled"


# ─── SSRF guard ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.0.0.5", "172.16.10.4", "192.168.1.1", "169.254.169.254",
    "::1", "fe80::1", "::ffff:127.0.0.1", "0.0.0.0",
])
def test_forbidden_addresses(address):
    assert multimodal.is_forbidden_ip(address) is True


@pytest.mark.parametrize("address", ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"])
def test_public_addresses_allowed(address):
    assert multimodal.is_forbidden_ip(address) is False


def test_loopback_image_url_is_blocked_without_connecting():
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"secret")

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/secret.png"
        assert multimodal.fetch_image_bytes(url) == b""
        assert hits == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_non_http_scheme_is_blocked():
    assert multimodal.fetch_image_bytes("file:///etc/passwd") == b""


@pytest.mark.parametrize("url", [
    "https://example.com:bad/image.png",
    "http://example.com:99999/image.png",
    "http://[::1/image.png",
])
def test_image_url_with_unparseable_port_or_host_is_rejected(url):
    assert multimodal.is_allowed_image_url(url) is False
    assert multimodal.fetch_image_bytes(url) == b""


def test_invalid_image_port_is_an_image_fetch_error_not_a_500(api_server):
    with mock.patch("gemini_web2api.server.generate") as generate:
        status, _, body = request(
            api_server, "POST", "/v1/chat/completions",
            {"model": "gemini-web", "messages": [{"role": "user", "content": [
                {"type": "text", "text": "look"},
                {"type": "image_url", "image_url": {"url": "https://example.com:bad/image.png"}},
            ]}]},
            headers={"Authorization": f"Bearer {KEY}"},
        )
    assert status == 502
    assert json.loads(body)["error"]["code"] == "image_fetch_failed"
    generate.assert_not_called()


def test_redirect_handler_refuses_redirect():
    with pytest.raises(urllib.error.HTTPError):
        multimodal._NoRedirectHandler().redirect_request(
            mock.Mock(full_url="https://example.com/a"), None, 302, "Found", {}, "https://127.0.0.1/"
        )


def test_image_fetch_does_not_follow_redirects(monkeypatch):
    target_hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            target_hits.append(self.path)
            if self.path == "/redir":
                self.send_response(302)
                self.send_header("Location", "/internal")
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"internal secret")

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        # Pretend the URL passed the public-address check to isolate redirect handling.
        monkeypatch.setattr(multimodal, "is_allowed_image_url", lambda _url: True)
        url = f"http://127.0.0.1:{srv.server_address[1]}/redir"
        assert multimodal.fetch_image_bytes(url) == b""
        assert target_hits == ["/redir"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_image_fetch_size_cap(monkeypatch):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"x" * 4096)

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setattr(multimodal, "is_allowed_image_url", lambda _url: True)
        CONFIG["max_image_bytes"] = 1024
        url = f"http://127.0.0.1:{srv.server_address[1]}/big.png"
        assert multimodal.fetch_image_bytes(url) == b""
    finally:
        srv.shutdown()
        srv.server_close()


# ─── Tool parser fixes ───────────────────────────────────────────────────────


def test_tool_arguments_string_is_not_double_encoded():
    text = '```tool_call\n{"name": "get_weather", "arguments": "{\\"city\\": \\"Pune\\"}"}\n```'
    clean, calls = tools.parse_tool_calls(text)
    assert clean == ""
    assert json.loads(calls[0]["function"]["arguments"]) == {"city": "Pune"}


def test_tool_args_key_is_accepted():
    text = '```tool_call\n{"name": "get_weather", "args": {"city": "Pune"}}\n```'
    _, calls = tools.parse_tool_calls(text)
    assert json.loads(calls[0]["function"]["arguments"]) == {"city": "Pune"}


def test_json_fence_tool_call_is_recognised():
    text = '```json\n{"name": "get_weather", "arguments": {"city": "Pune"}}\n```'
    clean, calls = tools.parse_tool_calls(text)
    assert calls and calls[0]["function"]["name"] == "get_weather"
    assert clean == ""


def test_json_fence_with_undeclared_name_stays_in_content():
    text = 'Sure:\n```json\n{"name": "example", "arguments": {}}\n```'
    clean, calls = tools.parse_tool_calls(text, {"lookup"})
    assert calls == []
    assert clean == text


def test_json_fence_with_declared_name_is_a_call():
    text = '```json\n{"name": "lookup", "arguments": {"q": 1}}\n```'
    clean, calls = tools.parse_tool_calls(text, {"lookup"})
    assert [c["function"]["name"] for c in calls] == ["lookup"]
    assert clean == ""


@pytest.mark.parametrize("name_json", ['["example"]', '{"a": 1}'])
def test_non_string_json_name_stays_in_content(name_json):
    text = '```json\n{"name": %s, "arguments": {}}\n```' % name_json
    clean, calls = tools.parse_tool_calls(text, {"lookup"})
    assert calls == []
    assert clean == text
    clean, calls = tools.parse_google_function_calls(text, {"lookup"})
    assert calls == []
    assert clean == text


def test_google_json_fence_with_undeclared_name_stays_in_content():
    text = '```json\n{"name": "example", "args": {}}\n```'
    clean, calls = tools.parse_google_function_calls(text, {"lookup"})
    assert calls == []
    assert clean == text


def test_google_json_fence_with_declared_name_is_a_call():
    text = '```json\n{"name": "lookup", "args": {"q": 1}}\n```'
    clean, calls = tools.parse_google_function_calls(text, {"lookup"})
    assert [c["name"] for c in calls] == ["lookup"]
    assert clean == ""


def test_chat_handler_keeps_undeclared_json_fence_as_answer_text(api_server):
    answer = '{"name": "example", "arguments": {}}'
    upstream = f"```json\n{answer}\n```"
    tools_declared = [{"type": "function", "function": {"name": "lookup", "description": "d", "parameters": {}}}]
    with mock.patch("gemini_web2api.server.generate", return_value=upstream):
        status, _, body = request(
            api_server, "POST", "/v1/chat/completions",
            {"model": "gemini-web", "messages": [{"role": "user", "content": "json?"}], "tools": tools_declared},
            headers={"Authorization": f"Bearer {KEY}"},
        )
    assert status == 200
    message = json.loads(body)["choices"][0]["message"]
    assert message.get("tool_calls") is None
    assert answer in message["content"]


def test_malformed_tool_block_is_kept_in_content():
    text = "Here you go.\n```tool_call\n{not json}\n```\nDone."
    clean, calls = tools.parse_tool_calls(text)
    assert calls == []
    assert "{not json}" in clean


def test_google_multi_format_blocks_not_corrupted():
    text = (
        '```function_call\n{"name": "a", "args": {"x": 1}}\n```\n'
        'function_call\n{"name": "b", "args": {"y": 2}}\n'
    )
    clean, calls = tools.parse_google_function_calls(text)
    assert [c["name"] for c in calls] == ["a", "b"]
    assert "}" not in clean


def test_tool_result_uses_known_tool_name_and_system_comes_first():
    messages = [
        {"role": "system", "content": "el system"},
        {"role": "user", "content": "query"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "call_1", "content": "result"},
    ]
    prompt, _ = tools.messages_to_prompt(messages, tools=[{
        "type": "function", "function": {"name": "lookup", "description": "d", "parameters": {}},
    }])
    assert prompt.index("[System instruction]: el system") < prompt.index("# Tool Use")
    assert "[Tool result for lookup]: result" in prompt


def test_developer_role_is_treated_as_system():
    prompt, _ = tools.messages_to_prompt([
        {"role": "developer", "content": "be terse"},
        {"role": "user", "content": "hello"},
    ])
    assert prompt.startswith("[System instruction]: be terse")
