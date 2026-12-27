# Cloudflare Worker deployment

`cloudflare/worker.js` is a maintained port of the hardened Python server. It
implements the same wire parser, auth gate, error mapping, finish states, and
prompt-based tool calling for the OpenAI, Responses and Gemini-native routes.

## Deploy

```bash
npm install -g wrangler        # or npx wrangler
wrangler login
wrangler secret put API_KEYS   # required JSON array, e.g. ["sk-your-key"]
wrangler secret put COOKIE_STRING   # optional, "|"-separated
wrangler secret put SAPISID         # optional, "|"-separated
wrangler deploy                # reads ../wrangler.toml -> cloudflare/worker.js
```

The worker URL is `https://<name>.<account>.workers.dev`. `GET /` (public)
returns `{"status":"ok"}`; every other route requires the API key. `API_KEYS`
must contain at least one key or all non-public routes return 401.

Verify:

```bash
curl https://<worker>.workers.dev/v1/models \
  -H "Authorization: Bearer sk-your-key"
```

You can still paste `worker.js` into the dashboard editor, but `wrangler` is
the supported path because it pins `compatibility_date` and keeps secrets out
of source control.

## Client configuration

| Setting | Value |
|---|---|
| Base URL | `https://<worker>.workers.dev/v1` |
| API key | a key from `API_KEYS` |
| Model | `gemini-web` (legacy aliases are accepted but not advertised) |

## Environment variables

Secrets (use `wrangler secret put`):

| Name | Purpose |
|---|---|
| `API_KEYS` | JSON array of accepted keys; required |
| `COOKIE_STRING` | Gemini cookie string; `|`-separated for random rotation |
| `SAPISID` | SAPISID values matching `COOKIE_STRING`; `|`-separated |

Optional vars (dashboard `[vars]` or secrets if sensitive):

| Name | Default | Purpose |
|---|---|---|
| `GEMINI_BL` | `boq_gemini-web-uiserver_20261218.13_p0` | Gemini build label |
| `DEFAULT_MODEL` | `gemini-web` | Model when the request omits it |
| `AUTH_USER` | unset | Google account index (`/u/<n>`) |
| `XSRF_TOKEN` | unset | `at=` query parameter |
| `TEMPORARY_CHATS` | `false` | Request a temporary chat |
| `RETRY_ATTEMPTS` | `3` | Upstream attempts |
| `RETRY_DELAY_SEC` | `2` | Delay between retries |
| `REQUEST_TIMEOUT_SEC` | `180` | Upstream timeout per read |
| `THROTTLE_COOLDOWN_SEC` | `420` | Cooldown after an upstream throttle |
| `MAX_BODY_BYTES` | `10485760` | Request body cap (413 above it) |
| `CORS_ORIGINS` | same-origin | JSON array or comma list; `*` widens |
| `LOG_REQUESTS` | `1` | Log sanitized request lines (`key=` redacted) |

## What the Worker supports

- `POST /v1/chat/completions`: streaming and non-streaming, `tool_choice`, tool
  call parsing, OpenAI error envelope, zero usage counters.
- `POST /v1/responses`: non-streaming and the full Responses SSE event
  sequence, tool calls, `instructions`, `function_call_output`.
- `POST /v1beta/models/{model}:generateContent` and
  `:streamGenerateContent`: prompt-emulated `functionDeclarations` tool calling
  with `toolConfig`, streaming when no tools are active.
- `GET /v1/models` and `GET /v1beta/models`: advertise only `gemini-web`.
- Parser: `rt=c` framing with unframed fallback, all `wrb.fr` envelopes,
  `candidate[8]` finish state (`[2]` -> `stop`, partial -> `length`),
  UI/code-reference markup stripping, `er`/`e` error mapping with
  `405`/`429`/`er[9]=9` -> HTTP `429` + `Retry-After`.
- Streaming: prefix-extension deltas only, a mid-stream rewrite is reported as
  an `upstream_rewrite` error event rather than silently dropping text, the
  final unterminated line is flushed, every stream ends with a finish chunk and
  `data: [DONE]` (heartbeat comments every 2 s).
- Auth on every non-public route (no path-prefix gate), body cap, same-origin
  CORS by default.

## What it deliberately refuses or lacks

- **Image input** (`image_url`, `input_image`, Google `inlineData`) returns
  HTTP `501` instead of being silently dropped; the Python server uploads
  images, the Worker does not.
- No cookie-file loading and no outbound proxy (Workers has no filesystem).
- No in-isolate rate limiter: the old one was decorative and unauthenticated
  traffic could burn it. Use a Cloudflare rate-limiting rule/binding instead.
- Fixed User-Agent (same as Python); no fingerprint rotation.

## Operational caveats

- **5 KB env-var cap.** Workers limits one environment value to 5 KB. A
  logged-in Gemini cookie jar is typically 1.5-3 KB, so `COOKIE_STRING` with
  `|`-separated cookies fits roughly two accounts before truncation.
- **Free-plan CPU.** Workers Free allows 10 ms CPU per request; parsing a
  300 kB Gemini answer measured ~12 ms in Node. Long answers can fail with
  Error 1102 on Free. A Paid plan provides 30 s CPU.
- **Per-isolate cooldown.** Throttle cooldown is stored inside the isolate, so
  with several isolates the effective cooldown is best-effort.
- **Secrets.** `COOKIE_STRING` is equivalent to Google account access. Store it
  as a Worker secret, never in `wrangler.toml` or the dashboard source editor.

## Tests

`cloudflare/parity.test.mjs` runs offline under plain Node (no workerd
required): it stubs global `fetch` with the fixtures in `tests/fixtures/` and
compares the Worker's delivered text and finish reasons against the Python
parser. CI runs it in the `worker` job of `.github/workflows/tests.yml`.

```bash
node cloudflare/parity.test.mjs
```
