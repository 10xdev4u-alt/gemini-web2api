# Architecture

One page on how the Python package turns an OpenAI/Gemini request into a
Gemini web `StreamGenerate` call. The wire format itself is specified in
[PROTOCOL.md](PROTOCOL.md).

## Modules

| module | role |
|---|---|
| `__main__.py` | CLI entrypoint (`--port`, `--config`, `--cookie-file`, `--proxy`, `--version`, `--doctor`) and server startup guard |
| `config.py` | `DEFAULT_CONFIG`, `CONFIG` dict, `load_config`, `find_config`, `is_loopback_host` |
| `models.py` | model alias table, `resolve_model` → `(name, mode_id, think_mode, error, extra_fields)`; only `gemini-web` is advertised |
| `server.py` | `GeminiHandler` (routes, auth, body cap, CORS, SSE) and `ThreadedServer` |
| `gemini.py` | upstream transport: request payload/headers, cookie + SAPISIDHASH, retries, cooldown, `generate` / `generate_stream` |
| `wire.py` | wire parser: frame/envelope walking, candidate extraction, finish state, UI-markup stripping, `UpstreamError` / `ThrottledError` |
| `tools.py` | OpenAI/Google message → prompt flattening, prompt-emulated tool calling, tool-call parsing |
| `multimodal.py` | image MIME detection, SSRF-guarded image fetch, Scotty upload |

`cloudflare/worker.js` is a separate JavaScript port of the same semantics,
tested by `cloudflare/parity.test.mjs` against the shared fixtures.

## Request flow (chat, non-stream)

```mermaid
sequenceDiagram
    participant C as Client
    participant H as GeminiHandler (server.py)
    participant M as models / tools
    participant G as gemini.py
    participant W as wire.py
    participant U as gemini.google.com

    C->>H: POST /v1/chat/completions
    H->>H: _authorized() then body cap (_read_request_body)
    H->>M: resolve_model(model)
    H->>M: messages_to_prompt(messages, tools, tool_choice)
    H->>H: _upload_images(images) (only if images present)
    H->>G: generate(prompt, mode_id, think_mode, refs, extra)
    G->>G: _check_cooldown() (refuse 429 while cooling)
    G->>U: POST StreamGenerate?rt=c  (f.req double-encoded)
    U-->>G: framed wrb.fr body
    G->>W: parse_body → candidates, state, served_model
    W-->>G: ParsedResponse
    G-->>H: Completion
    H->>M: parse_tool_calls(text) (only if tools declared)
    H-->>C: JSON chat.completion
```

Streaming (`stream: true`, no active tool set) uses `generate_stream`:
`gemini.py` opens an `httpx` stream, splits lines, parses each frame with
`parse_stream_line`, and yields `delta` events for prefix extensions of the
cleaned cumulative snapshot, ending with one `done` event carrying
`finish_reason` from `candidate[8]`. `server.py` opens the SSE response only
after the first event has been pulled, so a throttle known before the first
byte is returned as HTTP 429 instead of an error inside a 200 stream. Without
`httpx` installed, `generate_stream` falls back to a single buffered `generate`
call emitted as one delta.

The other routes share the same core:

- `/v1/responses` (`_handle_responses`) maps Responses `input`/`instructions`
  to messages, calls `generate`, and emits the Responses event stream when
  `stream` is true.
- `/v1beta/models/{model}:generateContent` / `:streamGenerateContent`
  (`_handle_google_generate`) reads Google `contents`/`tools` via
  `google_contents_to_prompt`; streaming skips the prompt-emulated tool path.
- `GET /`, `/v1/models`, `/v1beta/models` are read-only.

## Auth and validation

- **Auth sits before routing.** Every path except `GET /` and `OPTIONS` goes
  through `_require_auth()` → `_authorized()`: header `Authorization: Bearer`,
  `x-api-key`, `x-goog-api-key`, or `?key=` compared with
  `hmac.compare_digest` against `api_keys`. Empty `api_keys` means open, which
  `__main__.py` allows only on a loopback host; a non-loopback host with no
  keys refuses to start.
- **Routing is exact/anchored**, on the path with the query string stripped:
  `/v1/chat/completions`, `/v1/responses`, and the anchored regex
  `^/v1beta/models/([^:]+):(generateContent|streamGenerateContent)$`. Unknown
  paths return 404 (after auth).
- **Body validation**: body size is capped by `max_body_bytes` (`413`); invalid
  JSON or empty prompts return `400`; model resolution falls back to
  `default_model` for unknown names (a bad `@think=` value is a 400).
- **SSRF guard**: `multimodal.fetch_image_bytes` accepts only public http(s)
  addresses, rejects loopback/private/reserved targets, does not follow
  redirects and caps response size. Limits worth knowing: the guard resolves
  the host before `opener.open` resolves it again, so a DNS answer that changes
  between the two lookups (DNS rebinding) can still reach a private address;
  with a `proxy` configured, the local lookup does not constrain what the
  proxy connects to. It is deny-by-default against honest DNS, not a hard
  security boundary.
- **Error surface**: `/v1` routes return JSON error bodies with no exception
  text; `GET /` is a bare liveness probe; logs redact `?key=` and collapse
  newlines.

## Throttling and cooldown

Google's abuse gate is HTTP 405 (or 3xx redirect) carrying `er[9]=9`; `wire.py`
maps those to `ThrottledError(429, retry_after=420)`. `gemini.py` keeps a
process-wide `_cooldown_until` timestamp: on a `ThrottledError` it calls
`_set_cooldown(retry_after)` before re-raising, and every subsequent
`generate` / `generate_stream` call starts with `_check_cooldown()`, which
raises `ThrottledError` immediately until the deadline passes. The server
translates that into HTTP 429 `upstream_throttled` with a `Retry-After` header.
Throttles are never retried; other transport failures are retried up to
`retry_attempts` with `retry_delay_sec` between attempts (streaming only retries
before any delta has been emitted). The Worker has the same mapping with a
per-isolate cooldown.

## Packaging and entrypoint

- `pyproject.toml` declares the `gemini-web2api` console script pointing at
  `gemini_web2api.__main__:main`; `python -m gemini_web2api` runs the same
  function. Dependencies are empty; `httpx` is the optional `streaming` extra
  (used for real SSE relay).
- `main()` builds an `argparse` parser, resolves the config path
  (`--config`, then `GEMINI_WEB2API_CONFIG`, then `find_config()`), applies
  `--port` / `--cookie-file` / `--proxy` overrides, then either prints the
  offline `--doctor` report and exits, or runs the loopback/key guard and
  serves `ThreadedServer((host, port), GeminiHandler)` until interrupted.
- Tests never touch the network: `tests/fixtures/` holds real captures, and
  the suite (`pytest`) plus `node cloudflare/parity.test.mjs` run offline in
  CI across Python 3.9–3.13.
