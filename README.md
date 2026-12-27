# gemini-web2api (hardened personal fork)

<p align="center">
  <img src="logo.png" width="200" alt="gemini-web2api logo">
</p>

An OpenAI-compatible HTTP front end for the public Gemini web endpoint
(`gemini.google.com`'s `StreamGenerate` RPC). It wraps one anonymous Gemini web
chat in `/v1/chat/completions`, `/v1/responses` and the Gemini CLI's
`/v1beta/models` routes.

This is a **fork of [Sophomoresty/gemini-web2api](https://github.com/Sophomoresty/gemini-web2api)
at [2bb988b](https://github.com/Sophomoresty/gemini-web2api/commit/2bb988b)**
(MIT, `LICENSE` retained). The fork is a hardened personal build: it removes the
legacy single-file server, fixes the parser and the security defects found in
the upstream audit, and replaces the marketing claims with what the anonymous
endpoint actually does.

## What works today

- **Text chat, anonymous.** No cookie or token is required. The proxy speaks the
  real `StreamGenerate` wire format: `rt=c` framing, `wrb.fr` envelopes,
  candidate extraction with finish-state detection.
- **`POST /v1/chat/completions`** — OpenAI format, streaming and non-streaming.
- **`POST /v1/responses`** — Responses API for Codex-style clients.
- **`POST /v1beta/models/{model}:generateContent`** and
  **`:streamGenerateContent`** — Gemini CLI's native route.
- **`GET /v1/models`** — reports the single advertised model (`gemini-web`).
- **Real streaming relay.** Google holds the whole answer for 3–45 s and then
  emits cumulative snapshots roughly every 80 ms. The proxy genuinely relays
  those as SSE deltas, but **time-to-first-token is about the same as total
  latency**, so "streaming" feels like a burst, not a typewriter. The SSE
  response starts when the first snapshot arrives, so an upstream throttle
  known up front is still returned as HTTP 429 rather than inside a 200 stream.
- **Throttle handling.** Google's abuse gate (HTTP 405 / `er[9]=9`, or a 302 to
  `/sorry/index`) is surfaced as **HTTP 429 with `Retry-After`**, and the proxy
  backs off for `throttle_cooldown_sec` (420 s default) instead of retrying
  blindly and returning a bogus 502.
- **Finish state.** `candidate[8]` is parsed: `[2]` maps to `"stop"`, a cut
  stream maps to `"length"` instead of being reported as a clean stop.

## What does not work (be honest)

- **Tool / function calling does not fire upstream.** It is still implemented
  as a prompt-emulated `tool_call` fence and the parser is fixed, but the
  anonymous Gemini web model ignores the injected instructions (verified
  against a raw upstream POST, proxy bypassed). `tool_choice` remains supported
  as prompt text only.
- **Model selection is cosmetic.** Routing is one integer (`inner[79]`), and
  anonymous traffic is served by **one backend model** regardless of the model
  name requested (`inner[42]` echoes `3.5 Flash-Lite`). The legacy model
  aliases are still accepted for client compatibility; they are not different
  models.
- **Thinking depth does not change anything measurable anonymously**, and no
  reasoning trace is exposed (Gemini web keeps it internal; only a UI summary
  appears in the response).
- **No multi-turn state.** Every request is a fresh Gemini conversation;
  message history is flattened into one prompt.
- **Image input does not work end-to-end.** The upload succeeds, but Google's
  `StreamGenerate` rejects the file reference on the anonymous path
  (`BardErrorInfo 1003`).
- **Sampling / format parameters are ignored** (`max_tokens`, `temperature`,
  `top_p`, `stop`, `n`, `response_format`, …).
- **`usage` is not invented.** Token counts are returned as zeros (or omitted
  for Gemini-native routes) because the upstream does not report usage.
- **About 45 requests per IP**, then the abuse gate engages for roughly 7
  minutes. The proxy returns 429 while in cooldown.

## Security posture and defaults

Defaults are chosen so an accidentally exposed instance fails closed:

| Setting | Default | Meaning |
|---|---|---|
| `host` | `127.0.0.1` | Loopback only. |
| `api_keys` | `[]` | Empty means **open on loopback only**, with a loud startup warning. The server **refuses to start** if `api_keys` is empty and `host` is not loopback. |
| `cors_origins` | `[]` | Same-origin only (no `Access-Control-Allow-Origin` header). Add origins, or `"*"`, to widen. |
| `max_body_bytes` | 10 MiB | Request bodies over the cap get `413`. |
| `max_image_bytes` | 5 MiB | Cap for remote `image_url` fetches. |
| `throttle_cooldown_sec` | 420 | Back-off after an upstream throttle. |
| `request_timeout_sec` | 180 | Upstream socket timeout; client sockets also have a 60 s handler timeout. |

The 60 s handler value (`GeminiHandler.timeout`) is a **per-socket-operation
timeout, not a request deadline**: a response that keeps writing data can stay
open past 60 s, and a single request can spend `request_timeout_sec` on the
upstream call alone (times `retry_attempts` on retryable failures). Nothing in
the server aborts a request after a fixed wall-clock budget.

Hardening in this fork:

- **Auth on every non-public route**, checked before routing, regardless of
  path prefix. Only `GET /` and `OPTIONS` are public. `GET /` is a bare
  liveness probe answering `{"status": "ok"}` — no version, no model list.
  `POST /x:generateContent` returns `401` without a key (was a full auth
  bypass) and `404` with one.
- **Constant-time key comparison** (`hmac.compare_digest`) across
  `Authorization: Bearer`, `x-api-key`, `x-goog-api-key` and `?key=`.
- **`?key=` no longer breaks routing** (`?key=…` is stripped before matching);
  keys in query strings are **redacted from logs**, including percent-encoded
  parameter names such as `?%6bey=…`.
- **SSRF guard on `image_url` fetches**: http/https only, resolved address must
  be public (loopback/private/link-local/reserved/multicast blocked), redirects
  are **not** followed, and the response body is size-capped. Limitation: the
  check resolves the host and `urllib` resolves it again when connecting, so a
  DNS answer that changes between the two lookups (DNS rebinding) can still
  reach a private address; with a `proxy` set, the local lookup also does not
  constrain what the proxy connects to. Treat it as deny-by-default against
  honest DNS, not a hard boundary.
- **No exception text echoed to clients**; log lines are single-line and
  sanitized.
- **Real error mapping**: `er` envelopes are parsed (`er[5]` status, `er[9]`
  class), throttle → 429, malformed/rejected payloads → typed 502.
- **Streaming errors are explicit**: a mid-stream failure emits an SSE error
  event followed by `data: [DONE]` instead of a silently truncated 200. A
  snapshot that rewrites already-sent text (not a prefix extension) is reported
  as `upstream_rewrite` rather than concatenated onto the answer. Throttling
  known before the first byte is returned as HTTP 429 with `Retry-After`, not
  as an error inside a 200 SSE stream.

## Run locally

```bash
pip install -r requirements.txt   # only httpx
cp config.example.json config.json  # optional; edit as needed
python -m gemini_web2api --config config.json
```

The server starts at `http://127.0.0.1:8081`. Without `config.json`, defaults
apply (loopback, no key, open to local clients).

```bash
curl http://127.0.0.1:8081/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"gemini-web","messages":[{"role":"user","content":"Hello!"}]}'
```

With `api_keys` set:

```bash
curl http://127.0.0.1:8081/v1/models \
  -H "Authorization: Bearer $GEMINI_WEB2API_KEY"
```

`config.example.json` has no key baked in — generate your own (e.g.
`python -c "import secrets; print(secrets.token_urlsafe(32))"`).

## Docker caveat

The image runs as an unprivileged user (`USER 10001`) and **does not bake a
config or an API key**. You must mount your own config and give it loopback
exposure (the example `docker-compose.local.yml` binds `127.0.0.1:8081:8081`
and mounts `./config.json` read-only). `.dockerignore` excludes
`gemini-auth.json`, cookie files and `config.json`.

Two container-specific settings are required, and `config.example.json` is
deliberately **not** ready for Docker as-is:

1. **Listener.** `host` must be `0.0.0.0` inside the container. `127.0.0.1` in a
   container is the container's own loopback, so the published port forwards to
   the container interface and cannot reach it (the request is reset). Keep the
   *published* port on host loopback — `127.0.0.1:8081:8081` — so only your
   machine can connect.
2. **API keys.** Setting `host` to `0.0.0.0` also needs a non-empty `api_keys`;
   the server refuses to start otherwise.

```bash
# config.json for Docker (host loopback is not reachable through a published port)
umask 077   # create the key-bearing file private from the start
KEY=$(python -c 'import json, secrets; k = secrets.token_urlsafe(32); c = json.load(open("config.example.json")); c.update(host="0.0.0.0", api_keys=[k]); json.dump(c, open("config.json", "w"), indent=2); print(k)')
chmod 600 config.json
sudo chown 10001:10001 config.json   # readable by the container UID; keeps the key private
docker compose -f docker-compose.local.yml up --build
curl -H "Authorization: Bearer $KEY" http://127.0.0.1:8081/v1/models
```

**Mount permissions.** The build-time `chown` cannot touch a file you mount
later. A host `config.json` owned by your UID with mode `0600` is unreadable by
UID 10001, and startup fails with a permission error. Either
`sudo chown 10001:10001 config.json` (keeps it private to that UID) or
`sudo setfacl -m u:10001:r config.json`; do not make the file world-readable.

## Cloudflare Worker (unmaintained contrib port)

`cloudflare/worker.js` is kept for reference only. It is an **unmaintained
contrib port**, chat-completions-only, and has known data-loss/spec bugs
documented in the crew report `NEWG-102.md`:

- any frame that is not strictly longer than the previous one is dropped (one
  global `prevText` that is never reset per part);
- the last buffered response line is never parsed;
- `/v1beta` has no tool support (only `parts[].text` is read);
- `/v1/responses` ignores `stream` and always returns JSON;
- missing multimodal input, `gemini-3.7-flash`, `gemini-3.1-pro-enhanced`,
  `temporary_chats` and `extra` fields;
- illegal `finish_reason: "error"`, malformed `tool_calls` without a name, no
  upstream read timeout, and a per-isolate rate limiter that is not a real
  control;
- no `tool_choice` and no streaming fix for the above.

Use the Python implementation. The Worker is **not** fixed in this fork.

## Terms of service and account risk

This is an unofficial client for a private consumer web endpoint, not a
documented API. Google's Terms of Service prohibit bypassing protective
measures and presenting services as originating from Google, so use is at your
own risk. Enforcement is realistically **account-level** (429s, throttling,
session invalidation, account restriction for the Google account whose cookie
is used) and, for anonymous mode, **IP-level** (your household/CGNAT egress is
throttled for ~7 minutes after roughly 45 requests). The upstream format is
versioned by Google and can break without notice. This is risk-shaping
information, not legal advice.

## Tests and CI

```bash
pip install pytest httpx
python -m pytest -q
```

All tests are offline: they use golden response captures in
`tests/fixtures/` (from the wire-protocol audit) plus synthetic frames, and no
request ever reaches `gemini.google.com`. CI runs the suite on every push and
pull request across supported Python versions (`.github/workflows/tests.yml`).

## Attribution

- Upstream: [Sophomoresty/gemini-web2api](https://github.com/Sophomoresty/gemini-web2api)
  (MIT). The original `LICENSE` is retained verbatim.
- This fork: hardened personal build — legacy `gemini_web2api.py` removed,
  parser rebuilt against the measured `StreamGenerate` contract, security and
  API-surface fixes from the five-report R&D audit.
