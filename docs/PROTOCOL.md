# Gemini web wire contract

What `gemini_web2api` sends to and expects from `gemini.google.com`'s
`StreamGenerate` RPC. Derived from the protocol audit (NEWG-101) and checked
against the captures in [`tests/fixtures/`](../tests/fixtures/) and the
implementations in [`gemini_web2api/gemini.py`](../gemini_web2api/gemini.py)
and [`gemini_web2api/wire.py`](../gemini_web2api/wire.py).

This describes the anonymous path. A cookie (`Cookie` + `Authorization:
SAPISIDHASH`) is optional and, when supplied, rides on every request.

## 1. Endpoint and query string

```
POST https://gemini.google.com{/u/N}/_/BardChatUi/data/
     assistant.lamda.BardFrontendService/StreamGenerate
     ?bl={gemini_bl}&hl=en&_reqid={epoch % 1000000}&rt=c
```

- `{/u/N}` is present only when `auth_user` is configured.
- `bl`: an arbitrary build label (`config.gemini_bl`). **Inert** — junk, empty
  and current labels all return HTTP 200; it is sent for shape only.
- `hl=en`: response language hint; optional.
- `_reqid`: `int(time.time()) % 1000000`; not a counter and optional.
- `rt=c`: **load-bearing.** Selects the framed response encoding (§4). Without
  it the body is one unframed JSON array; the parser still returns the answer
  (because it falls back to envelope scanning), but the capture
  [`nort.txt`](../tests/fixtures/nort.txt) shows the unframed layout differs
  from every framed capture.
- `at` (form field, not query): sent only when `xsrf_token` is configured; the
  anonymous endpoint does not require it.

Headers: `Content-Type: application/x-www-form-urlencoded` is required (a JSON
content type is rejected with HTTP 400). `Origin`, `Referer`, `X-Same-Domain`
and `User-Agent` are sent for shape; the endpoint accepts requests with only
`Content-Type`. When a cookie file is configured, the request also carries
`Cookie` and `Authorization: SAPISIDHASH {ts}_{sha1("{ts} {sapisid}
https://gemini.google.com")}` (plus `X-Goog-AuthUser` when `auth_user` is set).

## 2. Request body: `f.req`

The body is `f.req=<urlencoded>` and the value is **double-encoded**:

```python
outer = [None, json.dumps(inner)]   # inner is a JSON string inside a 2-element array
params = {"f.req": json.dumps(outer)}
```

`outer[0]` is always `null`. Sending `inner` directly (single encoding) gets
HTTP 400 `er`/`e` envelopes.

### `inner[]` positions the proxy writes

`inner` is a 102-element array (`[None] * 102`); trailing `null`s are ignored by
the endpoint. Positions written by `_build_payload`:

| index | value | purpose |
|---|---|---|
| `[0]` | `[prompt, 0, None, refs_or_None, None, None, 0]` | user turn; `[0][0]` prompt, `[0][1]` turn index (always `0`, new chat), `[0][3]` file refs `[[None, None, ref], …]` |
| `[1]` | `["en"]` | response-language hint |
| `[2]` | `["", "", "", None ×6, ""]` | conversation context; always empty — every call starts a fresh conversation (no multi-turn state) |
| `[6]` | `[0]` | constant |
| `[7]` | `1` | constant |
| `[10]` | `1` | constant |
| `[11]` | `0` | constant (safety-level claim unverified) |
| `[17]` | `[[think_mode]]` | thinking depth, nested pair (`4` default, `0` for `@think=0` / thinking aliases) |
| `[18]` | `0` | constant |
| `[27]` | `1` | constant |
| `[30]` | `[4]` | constant |
| `[31]`, `[80]` | `2`, `3` | only for `gemini-3.1-pro-enhanced` (`extra_fields`) |
| `[41]` | `[2]` (persistent) or `[1]` (`temporary_chats`) | chat persistence |
| `[45]` | `1` only when `temporary_chats`, else `null` | |
| `[53]` | `0` | constant |
| `[59]` | `str(uuid.uuid4())` | fresh per request |
| `[61]` | `[]` | attachment list (attachments ride in `[0][3]`) |
| `[68]` | `1` | constant |
| `[79]` | `mode_id` integer | **the only model-routing field** (`MODE_CATEGORY` 1–6) |

Only `inner[79]` and `inner[17]` vary across the standard aliases, and
`gemini-3.1-pro-enhanced` additionally sets `inner[31]` and `inner[80]`
(`models.py`). Served model is not routed by them: the response's `inner[42]`
reports the single anonymous backend model (`3.5 Flash-Lite` in every
capture). The remaining positions stay `null`. The skeleton tolerates junk values (e.g. `inner[79]=99`
returned 200 in the audit); the "unknown constant" rows are copied from the
frontend bundle and have not been ablated field by field.

## 3. Response containers

### 3.1 `rt=c` framing (the normal case)

The body is:

```
)]}'


<prefix>
<json line>
<prefix>
<json line>
…
```

- `)]}'` guard line, blank line, then repeating `<n>\n<one JSON array>\n`.
- `<n>` is **not** a byte count. It is the JSON line's length in **UTF-16 code
  units plus 2** (`frame_prefix_for`), so it drifts from UTF-8 byte length by
  `2 × (non-ASCII code points)` and is not a usable framing length.
- The parser ignores `<n>` and splits on newlines: JSON escapes newlines inside
  strings, so every frame is exactly one line. See
  [`resp1.txt`](../tests/fixtures/resp1.txt) for a framed capture and
  [`fast_count.bin`](../tests/fixtures/fast_count.bin) /
  [`fast_long.bin`](../tests/fixtures/fast_long.bin) for multi-snapshot streams.

### 3.2 Unframed fallback (`nort.txt`)

Without a usable frame sequence the body can be one JSON array holding many
`wrb.fr` envelopes on a single line. `iter_json_payloads` tries the whole body
as one JSON value first, then accumulates lines until each parses, so both
layouts work. [`nort.txt`](../tests/fixtures/nort.txt) demonstrates the
single-array shape.

## 4. `wrb.fr` envelope and the `inner[]` response document

Each JSON frame is an array whose entries include:

```json
["wrb.fr", null, "<inner JSON string>"]
```

The third slot is a JSON **string** holding the inner document. The parser
scans every list for this triplet (DFS, not fixed indexes), decodes the string
and reads the inner document.

Inner document positions the parser uses:

| index | content | parser use |
|---|---|---|
| `[1]` | `["c_<hex>", "r_<hex>"]` | conversation id / response id (recorded on `ParsedResponse`, not yet used to continue a chat) |
| `[4]` | `[[rc_<hex>, [text, …], …, [state], "en", …], …]` | candidates; the parser DFS-walks for any list starting with `"rc_"` whose element `[1]` is a list of strings, so index drift does not break extraction |
| candidate `[1]` | list of string segments | answer text (segments are concatenated) |
| candidate `[8]` | `[1]` mid-stream, `[2]` final | **finish state**; `[2]` → `"stop"`, anything else → `"length"` |
| `[42]` | string | served model name |
| `[54]` | feature/usage matrix | quota signal if it contains "usage limit" |

Text is cumulative across snapshots: later frames repeat the answer and may
append to it. A stream that rewrites already-sent text (not a prefix extension)
raises `upstream_rewrite` rather than corrupting the response. Captures:
[`resp1.txt`](../tests/fixtures/resp1.txt) (two frames, states `1` then `2`),
[`fast_long.bin`](../tests/fixtures/fast_long.bin) (final sentence reached),
[`think.bin`](../tests/fixtures/think.bin) (thinking capture, includes a
code-reference block that is stripped), [`blocked.txt`](../tests/fixtures/blocked.txt)
(policy refusal delivered as HTTP 200 text, and it rewrites mid-stream).

Thinking traces are not exposed upstream: the response carries only a UI
summary at candidate `[37]`, never reasoning text, and there is no
`reasoning_content` field.

## 5. Error envelopes

Errors are HTTP non-200 bodies with `["er", …]` / `["e", …]` envelopes, not
prose. Fields the parser reads:

- `er[5]`: upstream HTTP status (`405`, `400`, …).
- `er[9]`: error class; **`9` is the abuse throttle** (paired with HTTP 405 in
  the audit).
- `e[3]` / `e[4]`: numeric reason code (`137`, `139`, …), diagnostic only.

Mapping:

| upstream signal | proxy error |
|---|---|
| Structured `er` envelope with `er[9] == 9` or `er[5]` ∈ {405, 429} | `ThrottledError` with fixed `retry_after` 420 s → HTTP 429 `upstream_throttled` with `Retry-After`, and a process-wide cooldown (`throttle_cooldown_sec` does not apply to this path) |
| HTTP 3xx redirect, or HTTP 405/429 with no `er`/`e` envelope | `ThrottledError` with `retry_after` = `throttle_cooldown_sec` (default 420 s) → HTTP 429 `upstream_throttled` with `Retry-After`, and a process-wide cooldown |
| another `er` envelope | `UpstreamError` → HTTP 502 `upstream_rejected`. Structured errors take precedence over the HTTP status: HTTP 405 with `er[5]=400`, `er[9]=3` is rejected, not throttled |
| `BardErrorInfo [<n>]` text with no candidate | `UpstreamError` → HTTP 502 `bard_error_info` |
| any other non-200 HTTP status | `UpstreamError` → HTTP 502 `upstream_error` |
| response with no candidate or empty text, or a mid-stream text rewrite | `UpstreamError` → HTTP 502 with `empty_response` / `upstream_rewrite`; not retried |
| transport exception (network, TLS, timeout) | retried up to `retry_attempts`; if it still fails the untyped exception reaches the handler, which returns HTTP 500 `internal_error` |

The trailing `["e", 10, …]` envelope that appears in normal streams is not an
error (see the assertion in `test_wire_golden.py`). A safety refusal is **not**
an error envelope: it is HTTP 200 with refusal text in the candidate
([`blocked.txt`](../tests/fixtures/blocked.txt)).

## 6. UI markup stripping

`clean_text` removes artifacts Google embeds in the answer text before it
reaches a client:

- fenced `python` / `javascript` / `text` `?code_reference&code_event_index=`
  blocks (real interpreter output); other languages are not stripped;
- `http://googleusercontent.com/card_content/<n>` URLs;
- `<ElicitationsGroup>…</ElicitationsGroup>` blocks and self-closing
  `<FollowUp …/>`, `<Elicitation …/>`, `<FollowUpSuggestion …/>` tags
  (`fast_long.bin` contains `<FollowUp>` markup that must not leak).

The result is stripped of leading/trailing whitespace before it is returned;
streaming checks prefix extension on the cleaned text.

## 7. Fixture index

| fixture | demonstrates |
|---|---|
| [`resp1.txt`](../tests/fixtures/resp1.txt) | framed `rt=c`, UTF-16 prefixes, two snapshots (`[1]` → `[2]`), `inner[42]` |
| [`nort.txt`](../tests/fixtures/nort.txt) | unframed single-array body, same answer |
| [`fast_count.bin`](../tests/fixtures/fast_count.bin) | 30-line answer across incremental snapshots |
| [`fast_long.bin`](../tests/fixtures/fast_long.bin) | long answer, final sentence, `<FollowUp>` markup stripped |
| [`think.bin`](../tests/fixtures/think.bin) | thinking capture with `code_reference` markup |
| [`blocked.txt`](../tests/fixtures/blocked.txt) | policy refusal as HTTP 200; mid-stream text rewrite |

Offline parser tests covering each section live in
[`tests/test_wire_golden.py`](../tests/test_wire_golden.py).
