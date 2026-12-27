#!/usr/bin/env node
/**
 * Offline parity tests for cloudflare/worker.js.
 *
 * Loads the Worker module under plain Node (no workerd needed), stubs global
 * fetch with the real response captures in tests/fixtures/, and compares the
 * text and finish reasons it delivers with the Python parser's output for the
 * same captures. Run with: node cloudflare/parity.test.mjs
 */
import { readFileSync, writeFileSync, unlinkSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { dirname, join } from "node:path";
import { spawnSync } from "node:child_process";
import { tmpdir } from "node:os";

const here = dirname(fileURLToPath(import.meta.url));
const repoRoot = join(here, "..");
const fixturesDir = join(repoRoot, "tests", "fixtures");
const workerSource = join(here, "worker.js");

const tmpWorker = join(tmpdir(), `gemini-worker-parity-${process.pid}.mjs`);
writeFileSync(tmpWorker, readFileSync(workerSource));
process.on("exit", () => {
  try { unlinkSync(tmpWorker); } catch { /* ignore */ }
});
const mod = await import(pathToFileURL(tmpWorker).href);
const worker = mod.default;
const internal = mod._internal;

// ─── Python oracle ───────────────────────────────────────────────────────────

const pythonOracle = String.raw`
import json, sys
from pathlib import Path
from gemini_web2api.wire import parse_body, parse_stream_line, completion_from_parsed
from gemini_web2api.gemini import _consume_stream_line

fixtures = sorted(p.name for p in Path("tests/fixtures").iterdir() if p.is_file())
out = {}
for name in fixtures:
    raw = Path("tests/fixtures", name).read_text(errors="replace")
    parsed = parse_body(raw)
    try:
        completion = completion_from_parsed(parsed)
        text, finish, error = completion.text, completion.finish_reason, None
    except Exception as exc:
        text, finish, error = None, None, getattr(exc, "code", type(exc).__name__)
    emitted, holder, deltas, stream_error = "", {}, [], None
    for line in raw.split("\n"):
        try:
            emitted, delta = _consume_stream_line(line, emitted, holder)
        except Exception as exc:
            stream_error = getattr(exc, "code", type(exc).__name__)
            break
        if delta:
            deltas.append(delta)
    stream_finish = "stop" if holder.get("state") == 2 else "length"
    out[name] = {
        "text": text, "finish_reason": finish, "error": error,
        "stream_text": "".join(deltas), "stream_error": stream_error,
        "stream_finish": stream_finish,
    }
print(json.dumps(out))
`;

const oracleRun = spawnSync("python3", ["-c", pythonOracle], { cwd: repoRoot, encoding: "utf8" });
if (oracleRun.status !== 0) {
  console.error("Failed to run the Python oracle:\n" + oracleRun.stderr);
  process.exit(1);
}
const oracle = JSON.parse(oracleRun.stdout);

const FIXTURES = [
  { name: "resp1.txt", expectText: "PONG", expectFinish: "stop" },
  { name: "nort.txt", expectText: "PONG", expectFinish: "stop" },
  { name: "blocked.txt", expectText: "Your request may go against my [guidelines]", expectFinish: "stop" },
  { name: "fast_count.bin", expectText: "1\n2\n3", expectFinish: "stop" },
  { name: "fast_long.bin", expectText: "The history of tea begins in ancient southwest China", expectFinish: "stop" },
  { name: "think.bin", expectFinish: "stop" },
];

// ─── harness ─────────────────────────────────────────────────────────────────

let passed = 0;
const failures = [];
async function test(name, fn) {
  try {
    await fn();
    passed += 1;
    console.log(`ok   ${name}`);
  } catch (error) {
    failures.push({ name, error });
    console.error(`FAIL ${name}\n     ${error && error.message}`);
  }
}
function assert(condition, message) {
  if (!condition) throw new Error(message || "assertion failed");
}
function assertEqual(actual, expected, label) {
  if (actual !== expected) {
    throw new Error(`${label || "value"}: expected ${JSON.stringify(expected)} got ${JSON.stringify(actual)}`);
  }
}

const enc = new TextEncoder();
function makeFetch(body, options = {}) {
  const calls = [];
  const fn = async (url, init) => {
    calls.push({ url: String(url), body: init && init.body, headers: init && init.headers });
    if (options.onCall) options.onCall(url, init);
    const status = options.status ?? 200;
    const chunks = [];
    const text = typeof body === "string" ? body : JSON.stringify(body);
    const chunkSize = options.chunkSize || 4096;
    for (let i = 0; i < text.length; i += chunkSize) chunks.push(enc.encode(text.slice(i, i + chunkSize)));
    const stream = new ReadableStream({
      start(controller) {
        for (const chunk of chunks) controller.enqueue(chunk);
        controller.close();
      },
    });
    if (options.hang) {
      const stalled = new ReadableStream({
        start(controller) {
          controller.enqueue(enc.encode(text));
        },
      });
      return new Response(stalled, { status });
    }
    return new Response(stream, { status });
  };
  return { fn, calls };
}

function withFetch(fn) {
  const original = globalThis.fetch;
  globalThis.fetch = fn;
  return () => { globalThis.fetch = original; };
}

const ENV = {
  API_KEYS: '["sk-test"]',
  LOG_REQUESTS: "0",
  RETRY_DELAY_SEC: "0",
  RETRY_ATTEMPTS: "1",
};

function makeRequest(path, body, options = {}) {
  const headers = { "content-type": "application/json", ...(options.headers || {}) };
  if (!options.noAuth) headers.authorization = "Bearer sk-test";
  return new Request("https://worker.test" + path, {
    method: options.method || "POST",
    headers,
    body: body === undefined ? undefined : (typeof body === "string" ? body : JSON.stringify(body)),
  });
}

async function readAll(response) {
  return await response.text();
}

function parseChatSSE(sse) {
  const deltas = [];
  const errors = [];
  let finish = null;
  let sawDone = false;
  for (const rawLine of sse.split("\n")) {
    const line = rawLine.trim();
    if (!line || line.startsWith(":") || !line.startsWith("data: ")) continue;
    const payload = line.slice(6);
    if (payload === "[DONE]") {
      sawDone = true;
      continue;
    }
    const data = JSON.parse(payload);
    if (data.error) {
      errors.push(data.error);
      continue;
    }
    const choice = data.choices && data.choices[0];
    if (!choice) continue;
    if (choice.delta && typeof choice.delta.content === "string") deltas.push(choice.delta.content);
    if (choice.finish_reason) finish = choice.finish_reason;
  }
  return { text: deltas.join(""), errors, finish, sawDone };
}

function wrbLine(text, options = {}) {
  const candidate = [
    "rc_test",
    [text],
    null, null, null, null, null, null,
    options.state === undefined ? [2] : [options.state],
    "en",
  ];
  const inner = [null, ["c_test", "r_test"], null, null, [candidate]];
  while (inner.length < 43) inner.push(null);
  inner[42] = "3.5 Flash-Lite";
  if (options.rawInner) return options.rawInner;
  return JSON.stringify([["wrb.fr", null, JSON.stringify(inner)]]);
}

// ─── 1. fixture parity against the Python parser ─────────────────────────────

for (const fixture of FIXTURES) {
  await test(`fixture ${fixture.name}: non-stream matches Python parser`, async () => {
    const raw = readFileSync(join(fixturesDir, fixture.name), "utf8");
    const expected = oracle[fixture.name];
    assertEqual(expected.error, null, "python oracle error");
    if (fixture.expectText) {
      assert(expected.text.startsWith(fixture.expectText), `unexpected python text start: ${expected.text.slice(0, 40)}`);
    }
    const { fn } = makeFetch(raw);
    const restore = withFetch(fn);
    let json;
    try {
      const response = await worker.fetch(
        makeRequest("/v1/chat/completions", { model: "gemini-web", messages: [{ role: "user", content: "hi" }] }),
        ENV,
      );
      assertEqual(response.status, 200, "status");
      json = await response.json();
    } finally {
      restore();
    }
    assertEqual(json.choices[0].message.content, expected.text, "text");
    assertEqual(json.choices[0].finish_reason, expected.finish_reason, "finish_reason");
    assertEqual(json.usage.total_tokens, 0, "usage");
  });

  await test(`fixture ${fixture.name}: streaming matches Python stream consumer`, async () => {
    const raw = readFileSync(join(fixturesDir, fixture.name), "utf8");
    const expected = oracle[fixture.name];
    const { fn } = makeFetch(raw, { chunkSize: 777 });
    const restore = withFetch(fn);
    let parsed;
    try {
      const response = await worker.fetch(
        makeRequest("/v1/chat/completions", {
          model: "gemini-web", stream: true, messages: [{ role: "user", content: "hi" }],
        }),
        ENV,
      );
      assertEqual(response.status, 200, "status");
      assertEqual(response.headers.get("content-type"), "text/event-stream", "content type");
      parsed = parseChatSSE(await readAll(response));
    } finally {
      restore();
    }
    if (expected.stream_error) {
      assert(parsed.errors.length > 0, "expected an SSE error event");
      assertEqual(parsed.errors[0].code, expected.stream_error, "stream error code");
      assert(parsed.text.startsWith(expected.stream_text.slice(0, expected.stream_text.length)), "partial text prefix");
      assert(parsed.sawDone, "expected [DONE] after mid-stream error");
    } else {
      assertEqual(parsed.text.trim(), expected.stream_text.trim(), "streamed text");
      assertEqual(parsed.errors.length, 0, "unexpected errors");
      assertEqual(parsed.finish, expected.stream_finish, "stream finish_reason");
      assert(parsed.sawDone, "expected [DONE]");
    }
  });
}

// ─── 2. data-loss regressions from NEWG-102 ───────────────────────────────────

await test("last upstream frame without trailing newline is flushed", async () => {
  const first = "first part of the answer ".padEnd(80, "a");
  const second = `${first}and the tail every client must receive`;
  const body = `${wrbLine(first)}\n${wrbLine(second)}`;
  const { fn } = makeFetch(body);
  const restore = withFetch(fn);
  try {
    const response = await worker.fetch(
      makeRequest("/v1/chat/completions", { model: "gemini-web", stream: true, messages: [{ role: "user", content: "hi" }] }),
      ENV,
    );
    const parsed = parseChatSSE(await readAll(response));
    assertEqual(parsed.text.trim(), second.trim(), "tail text");
    assertEqual(parsed.finish, "stop", "finish_reason");
  } finally {
    restore();
  }
});

await test("non-prefix stream rewrite raises upstream_rewrite instead of dropping silently", async () => {
  const first = "A".repeat(120);
  const second = "B".repeat(120);
  const body = `${wrbLine(first)}\n${wrbLine(second)}\n`;
  const { fn } = makeFetch(body);
  const restore = withFetch(fn);
  try {
    const response = await worker.fetch(
      makeRequest("/v1/chat/completions", { model: "gemini-web", stream: true, messages: [{ role: "user", content: "hi" }] }),
      ENV,
    );
    const parsed = parseChatSSE(await readAll(response));
    assertEqual(parsed.errors.length, 1, "error event count");
    assertEqual(parsed.errors[0].code, "upstream_rewrite", "error code");
    assertEqual(parsed.text, first, "text before rewrite");
    assert(parsed.sawDone, "expected [DONE]");
  } finally {
    restore();
  }
});

await test("stream shorter snapshot is ignored, later extension still streams", async () => {
  const body = `${wrbLine("Hel", { state: 1 })}\n${wrbLine("Hello", { state: 2 })}\n${wrbLine("Hell", { state: 2 })}\n`;
  const { fn } = makeFetch(body);
  const restore = withFetch(fn);
  try {
    const response = await worker.fetch(
      makeRequest("/v1/chat/completions", { model: "gemini-web", stream: true, messages: [{ role: "user", content: "hi" }] }),
      ENV,
    );
    const parsed = parseChatSSE(await readAll(response));
    assertEqual(parsed.text, "Hello", "streamed text");
    assertEqual(parsed.finish, "stop", "finish reason");
  } finally {
    restore();
  }
});

await test("candidate[8] partial state maps to finish_reason length", async () => {
  const body = `${wrbLine("cut off", { state: 1 })}\n${wrbLine("cut off", { state: 1 })}\n`;
  const { fn } = makeFetch(body);
  const restore = withFetch(fn);
  try {
    const response = await worker.fetch(
      makeRequest("/v1/chat/completions", { model: "gemini-web", messages: [{ role: "user", content: "hi" }] }),
      ENV,
    );
    const json = await response.json();
    assertEqual(json.choices[0].finish_reason, "length", "finish reason");
  } finally {
    restore();
  }
});

await test("empty candidate is 502 empty_response", async () => {
  const body = `${wrbLine("", { state: 2 })}\n`;
  const { fn } = makeFetch(body);
  const restore = withFetch(fn);
  try {
    const response = await worker.fetch(
      makeRequest("/v1/chat/completions", { model: "gemini-web", messages: [{ role: "user", content: "hi" }] }),
      ENV,
    );
    assertEqual(response.status, 502, "status");
    const json = await response.json();
    assertEqual(json.error.code, "empty_response", "error code");
  } finally {
    restore();
  }
});

// ─── 3. throttle / error envelopes ───────────────────────────────────────────

await test("er/e throttle envelope maps to HTTP 429 with Retry-After", async () => {
  internal.resetCooldown();
  const er = JSON.stringify([["er", null, null, null, null, 405, null, null, null, 9]]);
  const e = JSON.stringify([["e", 4, null, null, 140]]);
  const { fn } = makeFetch(`${er}\n${e}\n`);
  const restore = withFetch(fn);
  try {
    const response = await worker.fetch(
      makeRequest("/v1/chat/completions", { model: "gemini-web", messages: [{ role: "user", content: "hi" }] }),
      ENV,
    );
    assertEqual(response.status, 429, "status");
    assert(response.headers.get("retry-after"), "expected Retry-After");
    const json = await response.json();
    assertEqual(json.error.code, "upstream_throttled", "code");
  } finally {
    restore();
    internal.resetCooldown();
  }
});

await test("stream initial throttle returns HTTP 429, not SSE", async () => {
  internal.resetCooldown();
  const er = JSON.stringify([["er", null, null, null, null, 405, null, null, null, 9]]);
  const { fn } = makeFetch(`${er}\n`);
  const restore = withFetch(fn);
  try {
    const response = await worker.fetch(
      makeRequest("/v1/chat/completions", { model: "gemini-web", stream: true, messages: [{ role: "user", content: "hi" }] }),
      ENV,
    );
    assertEqual(response.status, 429, "status");
    assertEqual(response.headers.get("content-type"), "application/json", "content type");
    assert(response.headers.get("retry-after"), "expected Retry-After");
  } finally {
    restore();
    internal.resetCooldown();
  }
});

// ─── 4. auth / routing / surface ─────────────────────────────────────────────

const PROTECTED = [
  ["GET", "/v1/models"],
  ["GET", "/v1beta/models"],
  ["POST", "/v1/chat/completions"],
  ["POST", "/v1/responses"],
  ["POST", "/v1beta/models/gemini-web:generateContent"],
  ["POST", "/v1beta/models/gemini-web:streamGenerateContent"],
  ["POST", "/x:generateContent"],
  ["POST", "/v1/embeddings"],
];

for (const [method, path] of PROTECTED) {
  await test(`auth required on ${method} ${path}`, async () => {
    const response = await worker.fetch(makeRequest(path, method === "POST" ? {} : undefined, { method, noAuth: true }), ENV);
    assertEqual(response.status, 401, "status");
    assertEqual(response.headers.get("www-authenticate"), "Bearer", "WWW-Authenticate");
    const json = await response.json();
    assertEqual(json.error.code, "invalid_api_key", "error code");
  });
}

await test("GET / is public and returns {status: ok}", async () => {
  const response = await worker.fetch(makeRequest("/", undefined, { method: "GET", noAuth: true }), ENV);
  assertEqual(response.status, 200, "status");
  assertEqual(JSON.stringify(await response.json()), JSON.stringify({ status: "ok" }), "body");
});

await test("valid key on a bypass-looking path is 404, never forwarded", async () => {
  let called = 0;
  const restore = withFetch(async () => { called += 1; return new Response("", { status: 200 }); });
  try {
    const response = await worker.fetch(makeRequest("/x:generateContent", { contents: [] }), ENV);
    assertEqual(response.status, 404, "status");
    assertEqual(called, 0, "upstream call count");
  } finally {
    restore();
  }
});

await test("query key authenticates and is accepted on models", async () => {
  for (const path of ["/v1/models", "/v1beta/models"]) {
    const response = await worker.fetch(
      new Request(`https://worker.test${path}?key=sk-test`, { method: "GET" }),
      ENV,
    );
    assertEqual(response.status, 200, `${path} status`);
  }
});

await test("/v1/models advertises only gemini-web", async () => {
  const response = await worker.fetch(makeRequest("/v1/models", undefined, { method: "GET" }), ENV);
  const json = await response.json();
  assertEqual(JSON.stringify(json.data.map((m) => m.id)), JSON.stringify(["gemini-web"]), "model ids");
});

await test("legacy aliases resolve without being advertised", async () => {
  const resolved = internal.resolveModel("gemini-3.7-flash", { defaultModel: "gemini-web", logRequests: false });
  assertEqual(resolved.name, "gemini-3.7-flash", "alias name");
  const unknown = internal.resolveModel("gpt-4o", { defaultModel: "gemini-web", logRequests: false });
  assertEqual(unknown.name, "gemini-web", "unknown falls back to gemini-web");
});

await test("missing API_KEYS fails closed", async () => {
  const response = await worker.fetch(makeRequest("/v1/models", undefined, { method: "GET", noAuth: true }), { LOG_REQUESTS: "0" });
  assertEqual(response.status, 401, "status");
});

await test("body cap rejects oversized bodies with 413", async () => {
  const big = JSON.stringify({ model: "gemini-web", messages: [{ role: "user", content: "x".repeat(5000) }] });
  const response = await worker.fetch(makeRequest("/v1/chat/completions", big), { ...ENV, MAX_BODY_BYTES: "1024" });
  assertEqual(response.status, 413, "status");
  const json = await response.json();
  assertEqual(json.error.code, "body_too_large", "code");
});

await test("CORS is same-origin by default and widens when configured", async () => {
  const defaultResponse = await worker.fetch(
    makeRequest("/", undefined, { method: "GET", noAuth: true, headers: { origin: "https://app.example" } }),
    ENV,
  );
  assert(!defaultResponse.headers.get("access-control-allow-origin"), "no CORS by default");

  const widened = await worker.fetch(
    makeRequest("/", undefined, { method: "GET", noAuth: true, headers: { origin: "https://app.example" } }),
    { ...ENV, CORS_ORIGINS: '["https://app.example"]' },
  );
  assertEqual(widened.headers.get("access-control-allow-origin"), "https://app.example", "CORS origin");
});

// ─── 5. tool calling parity (chat, responses, v1beta) ────────────────────────

function upstreamPrompt(calls) {
  const form = new URLSearchParams(calls[0].body);
  const outer = JSON.parse(form.get("f.req"));
  const inner = JSON.parse(outer[1]);
  return inner[0][0];
}

await test("tool_choice=none keeps tools out of the prompt and returns no tool_calls", async () => {
  const reply = "```tool_call\n{\"name\":\"get_weather\",\"arguments\":{\"city\":\"Paris\"}}\n```\nAnswer text";
  const body = wrbLine(reply) + "\n";
  const stub = makeFetch(body);
  const restore = withFetch(stub.fn);
  try {
    const response = await worker.fetch(
      makeRequest("/v1/chat/completions", {
        model: "gemini-web",
        tool_choice: "none",
        tools: [{ type: "function", function: { name: "get_weather", parameters: { type: "object" } } }],
        messages: [{ role: "user", content: "weather?" }],
      }),
      ENV,
    );
    const json = await response.json();
    const prompt = upstreamPrompt(stub.calls);
    assert(!prompt.includes("Available tools:"), "tools were injected despite tool_choice=none");
    assert(!json.choices[0].message.tool_calls, "tool_calls returned despite tool_choice=none");
    assertEqual(json.choices[0].finish_reason, "stop", "finish reason");
  } finally {
    restore();
  }
});

await test("declared tool_call fence parses to tool_calls and finish_reason tool_calls", async () => {
  const reply = "```tool_call\n{\"name\":\"get_weather\",\"arguments\":{\"city\":\"Paris\"}}\n```";
  const stub = makeFetch(wrbLine(reply) + "\n");
  const restore = withFetch(stub.fn);
  try {
    const response = await worker.fetch(
      makeRequest("/v1/chat/completions", {
        model: "gemini-web",
        tools: [{ type: "function", function: { name: "get_weather", parameters: { type: "object" } } }],
        messages: [{ role: "user", content: "weather?" }],
      }),
      ENV,
    );
    const json = await response.json();
    assertEqual(json.choices[0].finish_reason, "tool_calls", "finish reason");
    assertEqual(json.choices[0].message.tool_calls[0].function.name, "get_weather", "tool name");
    assertEqual(json.choices[0].message.tool_calls[0].function.arguments, '{"city":"Paris"}', "arguments");
  } finally {
    restore();
  }
});

await test("malformed tool_call without a name is not emitted as a tool call", async () => {
  const reply = "```tool_call\n{\"arguments\":{\"a\":1}}\n```";
  const stub = makeFetch(wrbLine(reply) + "\n");
  const restore = withFetch(stub.fn);
  try {
    const response = await worker.fetch(
      makeRequest("/v1/chat/completions", {
        model: "gemini-web",
        tools: [{ type: "function", function: { name: "x", parameters: {} } }],
        messages: [{ role: "user", content: "hi" }],
      }),
      ENV,
    );
    const json = await response.json();
    assert(!json.choices[0].message.tool_calls, "malformed tool call should be ignored");
  } finally {
    restore();
  }
});

await test("/v1beta tools return functionCall parts, not prose-only", async () => {
  const reply = "```function_call\n{\"name\":\"read_file\",\"args\":{\"path\":\"a.txt\"}}\n```";
  const stub = makeFetch(wrbLine(reply) + "\n");
  const restore = withFetch(stub.fn);
  try {
    const response = await worker.fetch(
      makeRequest("/v1beta/models/gemini-web:generateContent", {
        contents: [{ role: "user", parts: [{ text: "read a.txt" }] }],
        tools: [{ functionDeclarations: [{ name: "read_file", description: "read", parameters: { type: "object" } }] }],
      }),
      ENV,
    );
    assertEqual(response.status, 200, "status");
    const json = await response.json();
    const parts = json.candidates[0].content.parts;
    const callPart = parts.find((p) => p.functionCall);
    assert(callPart, "expected a functionCall part");
    assertEqual(callPart.functionCall.name, "read_file", "function name");
    assertEqual(callPart.functionCall.args.path, "a.txt", "args");
    const prompt = upstreamPrompt(stub.calls);
    assert(prompt.includes("Available tools:"), "tool prompt was not injected");
  } finally {
    restore();
  }
});

await test("/v1beta plain request still returns text", async () => {
  const stub = makeFetch(wrbLine("hello there") + "\n");
  const restore = withFetch(stub.fn);
  try {
    const response = await worker.fetch(
      makeRequest("/v1beta/models/gemini-web:generateContent", {
        contents: [{ role: "user", parts: [{ text: "hi" }] }],
      }),
      ENV,
    );
    const json = await response.json();
    assertEqual(json.candidates[0].content.parts[0].text, "hello there", "text");
    assertEqual(json.candidates[0].finishReason, "STOP", "finishReason");
  } finally {
    restore();
  }
});

await test("/v1/responses streaming emits the Responses SSE event sequence", async () => {
  const stub = makeFetch(wrbLine("hello from responses") + "\n");
  const restore = withFetch(stub.fn);
  try {
    const response = await worker.fetch(
      makeRequest("/v1/responses", {
        model: "gemini-web",
        stream: true,
        input: "say hi",
      }),
      ENV,
    );
    assertEqual(response.status, 200, "status");
    assertEqual(response.headers.get("content-type"), "text/event-stream", "content type");
    const sse = await readAll(response);
    for (const eventType of ["response.created", "response.in_progress", "response.output_text.delta", "response.output_text.done", "response.completed"]) {
      assert(sse.includes(`event: ${eventType}\n`), `missing event ${eventType}`);
    }
  } finally {
    restore();
  }
});

await test("/v1/responses non-stream returns the output message", async () => {
  const stub = makeFetch(wrbLine("hello from responses") + "\n");
  const restore = withFetch(stub.fn);
  try {
    const response = await worker.fetch(
      makeRequest("/v1/responses", { model: "gemini-web", input: "say hi" }),
      ENV,
    );
    const json = await response.json();
    assertEqual(json.output[0].content[0].text, "hello from responses", "text");
  } finally {
    restore();
  }
});

await test("image input is refused with 501 instead of silently dropped", async () => {
  const response = await worker.fetch(
    makeRequest("/v1/chat/completions", {
      model: "gemini-web",
      messages: [{ role: "user", content: [{ type: "text", text: "what is this" }, { type: "image_url", image_url: { url: "data:image/png;base64,AAAA" } }] }],
    }),
    ENV,
  );
  assertEqual(response.status, 501, "status");
  const json = await response.json();
  assertEqual(json.error.code, "not_implemented", "code");
});

await test("upstream payload keeps the hardened slot map", async () => {
  const stub = makeFetch(wrbLine("ok") + "\n");
  const restore = withFetch(stub.fn);
  try {
    const response = await worker.fetch(
      makeRequest("/v1/chat/completions", { model: "gemini-3.1-pro-enhanced", messages: [{ role: "user", content: "hi" }] }),
      ENV,
    );
    assertEqual(response.status, 200, "status");
    const form = new URLSearchParams(stub.calls[0].body);
    const outer = JSON.parse(form.get("f.req"));
    const inner = JSON.parse(outer[1]);
    assertEqual(inner.length, 102, "inner length");
    assertEqual(inner[79], 3, "mode");
    assertEqual(JSON.stringify(inner[17]), JSON.stringify([[4]]), "think mode");
    assertEqual(inner[31], 2, "extra field 31");
    assertEqual(inner[80], 3, "extra field 80");
    assertEqual(JSON.stringify(inner[41]), JSON.stringify([2]), "persistence flag");
  } finally {
    restore();
  }
});

await test("tool_call JSON fence with undeclared name stays in content", async () => {
  const reply = "```json\n{\"name\":\"not_declared\",\"arguments\":{}}\n```";
  const stub = makeFetch(wrbLine(reply) + "\n");
  const restore = withFetch(stub.fn);
  try {
    const response = await worker.fetch(
      makeRequest("/v1/chat/completions", {
        model: "gemini-web",
        tools: [{ type: "function", function: { name: "declared", parameters: {} } }],
        messages: [{ role: "user", content: "hi" }],
      }),
      ENV,
    );
    const json = await response.json();
    assert(!json.choices[0].message.tool_calls, "undeclared json fence must not be a call");
  } finally {
    restore();
  }
});

console.log(`\n${passed} passed, ${failures.length} failed`);
if (failures.length) process.exit(1);
process.exit(0);
