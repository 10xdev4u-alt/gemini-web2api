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

## Documentation

- [docs/PROTOCOL.md](docs/PROTOCOL.md) — the Gemini web wire contract as this
  code implements it: endpoint and query params, double-encoded `f.req`,
  `inner[]` positions, `rt=c` framing, `wrb.fr` envelopes, finish state,
  error envelopes and UI-markup stripping, with links to the fixtures.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — modules, request flow
  (streaming and non-streaming), auth/validation, throttling/cooldown and the
  packaging entrypoint.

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
- **Multi-turn state is opt-in and not verified live.** By default every
  request is still a fresh Gemini conversation with the whole history flattened
  into one prompt. See "Multi-turn continuity" below.
- **Image input does not work end-to-end.** The upload succeeds, but Google's
  `StreamGenerate` rejects the file reference on the anonymous path
  (`BardErrorInfo 1003`).
- **Sampling / format parameters are ignored** (`max_tokens`, `temperature`,
  `top_p`, `stop`, `n`, `response_format`, …).
- **`usage` is not invented.** Token counts are returned as zeros (or omitted
  for Gemini-native routes) because the upstream does not report usage.
- **About 45 requests per IP**, then the abuse gate engages for roughly 7
  minutes. The proxy returns 429 while in cooldown.

## Multi-turn continuity (opt-in)

Set `"conversation_continuity": true` to reuse a Gemini conversation handle
across turns instead of starting a new conversation every time:

- **How it keys.** OpenAI and Gemini-native clients re-send the full message
  list on every request. The proxy hashes a normalized transcript prefix
  (system prompt, earlier turns, tool definitions) combined with a fingerprint
  of the presented API key, and maps that hash to the `[conversation_id,
  response_id, choice_id]` ids returned in `inner[1]` and the candidate's `rc_`
  id.
- **What it sends.** When the prefix matches, the next request carries those
  ids in `inner[2]` (`[conv_id, resp_id, choice_id, null × 6, ""]`) plus
  `inner[96] = 0`. The flattened transcript is still included in the prompt as
  a safety net, so a request still has full context even if the handle is not
  honoured or the request falls back.
- **When it starts fresh.** An edited or truncated prefix hashes differently
  and starts a fresh conversation. The store never guesses by "closest"
  prefix.
- **Store limits.** A thread-safe LRU with a TTL: `continuity_max_entries`
  (default 256) and `continuity_ttl_sec` (default 1800). Eviction is oldest
  first and expired entries are dropped.
- **Failure fallback.** If a continuation request is rejected or errors before
  any text streams, the stale entry is discarded and the same request is
  retried once as a fresh conversation. A throttle (429) is never retried.
- **Scoping.** Handles are keyed by an API-key fingerprint, so two clients
  with different keys never continue each other's threads. With no
  `api_keys` configured (loopback-only mode) the single shared scope `open` is
  used.
- **Incompatible with temporary chats.** When `temporary_chats` is `true`,
  continuity is disabled regardless of the flag.

**Verification status: inferred, not proven live.** The `inner[2]` slot shape
comes from reverse-engineered clients, not from a capture in this repository.
The offline tests prove the store, keying, payload construction, fallback and
scoping against synthesized envelopes. A single live continuation probe
against a freshly captured anonymous pair returned `BardErrorInfo 1007`, the
same error an unrelated fresh prompt returned in the same session, so it
neither confirms nor rules out the continuation path. That is why the default
is `false`: with the flag off, request payloads are byte-for-byte unchanged
from the flattened behaviour. If you enable it and see every continuation
failing, check for `Continuation failed` in the log and consider turning it
back off.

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
| `conversation_continuity` | `false` | Opt-in reuse of the Gemini conversation handle. |
| `continuity_max_entries` | 256 | LRU cap for stored conversation handles. |
| `continuity_ttl_sec` | 1800 | Stored conversation handles expire after this. |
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
apply (loopback, no key, open to local clients). To inspect the effective
configuration and check that the bundled fixtures parse without starting the
server or making any network call:

```bash
python -m gemini_web2api --doctor
```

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

## Cloudflare Worker

`cloudflare/worker.js` is a maintained, compact port of the hardened Python
semantics (auth, parser, framing, finish states, tool calling, error mapping).
It runs on Cloudflare Workers and is tested offline by
`cloudflare/parity.test.mjs`, which replays the real captures in
`tests/fixtures/` through a stubbed upstream and compares the delivered text
and finish reasons with the Python parser.

### Deploy

```bash
npm install -g wrangler        # or use npx wrangler
wrangler login
wrangler secret put API_KEYS   # required JSON array, e.g. ["sk-your-key"]
wrangler secret put COOKIE_STRING   # optional; "|"-separated for rotation
wrangler secret put SAPISID         # optional; "|"-separated
wrangler deploy                # uses wrangler.toml -> cloudflare/worker.js
```

Then point a client at `https://<worker>.<account>.workers.dev/v1` with the
key from `API_KEYS`. Prefer secrets over plain `[vars]`; `API_KEYS` is
required and the Worker fails closed without it. If you deploy by pasting into
the dashboard, paste `cloudflare/worker.js` unchanged and configure the same
variables in the dashboard.

### What it does and does not do

It mirrors the Python server for: `/v1/chat/completions` (streaming and
non-streaming), `/v1/responses` (including the Responses SSE event stream and
tool calls), `/v1beta/models/{model}:generateContent` and
`:streamGenerateContent` (including prompt-emulated tool calling),
`/v1/models` and `/v1beta/models` (advertising only `gemini-web`; legacy
aliases resolve but are not listed), `GET /` as the only public route, auth on
every other route, body cap, same-origin CORS by default, upstream
`405`/`er[9]=9` throttling mapped to HTTP `429` with `Retry-After`, `rt=c`
framing and unframed fallback, all `wrb.fr` envelopes, `candidate[8]` finish
states, and UI/code-reference markup stripping.

It deliberately does **not** support image input (OpenAI `image_url` parts or
Google `inlineData`): those requests are refused with HTTP `501`, never
silently dropped. It also does not implement the Python-only opt-in
conversation-continuity store; every Worker request is a fresh conversation. There is no cookie-file loading, no outbound proxy, no
in-isolate rate limiter (use Cloudflare's rate-limiting binding if you need
one), and the browser UA is fixed like the Python server. Throttle cooldown is
per isolate, so it is best-effort across a fleet.

### Limits worth knowing

- **5 KB env-var cap.** Workers caps a single variable at 5 KB. A logged-in
  Gemini cookie jar is typically 1.5–3 KB, so `COOKIE_STRING` with `|`-separated
  cookies fits roughly two accounts before truncation.
- **Free-plan CPU.** Workers Free allows 10 ms CPU per request; parsing a
  300 kB Gemini answer measured ~12 ms in Node. Long "thinking" answers can hit
  Error 1102 on Free. Use a Paid plan (30 s CPU) for anything serious.
- Cookies equal account access: keep `COOKIE_STRING`/`SAPISID` in secrets and
  rotate them when they expire.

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
pip install pytest pytest-cov httpx ruff
python -m pytest -q --cov=gemini_web2api --cov-report=term-missing
node cloudflare/parity.test.mjs   # offline Worker parity tests
ruff check .                      # lint (config in pyproject.toml)
```

All tests are offline: they use golden response captures in
`tests/fixtures/` (from the wire-protocol audit) plus synthetic frames, and no
request ever reaches `gemini.google.com`. CI runs the suite on every push and
pull request across supported Python versions
(`.github/workflows/tests.yml`), with a coverage floor configured in
`pyproject.toml`, plus a ruff lint job and the Worker parity job.

## Attribution

- Upstream: [Sophomoresty/gemini-web2api](https://github.com/Sophomoresty/gemini-web2api)
  (MIT). The original `LICENSE` is retained verbatim.
- This fork: hardened personal build — legacy `gemini_web2api.py` removed,
  parser rebuilt against the measured `StreamGenerate` contract, security and
  API-surface fixes from the five-report R&D audit.
