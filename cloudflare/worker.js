/**
 * Cloudflare Worker port of gemini-web2api.
 *
 * A thin adapter over the hardened Python semantics:
 *  - same accept/reject rules (auth on every non-public route, body cap, CORS default same-origin)
 *  - same wire parser (rt=c framing, unframed fallback, all wrb.fr envelopes, candidate[8] finish state)
 *  - same streaming contract (prefix-extension deltas, raises upstream_rewrite, flushes the tail, [DONE])
 *  - same tool-call prompt/parse rules for /v1/chat/completions, /v1/responses and /v1beta
 *  - images are refused with 501 (the Python server uploads them; the Worker does not)
 *
 * Deploy with `wrangler deploy` (see wrangler.toml) or paste this file in the dashboard.
 * Configuration lives in env vars; see cloudflare/README.MD.
 */

const VERSION = "2.0.0-cf";
const DEFAULT_COOLDOWN_SEC = 420;
const STREAMING_STATE = 1;
const FINAL_STATE = 2;

const PUBLIC_MODELS = {
  "gemini-web": {
    mode: 1, think: 4,
    desc: "Anonymous Gemini web chat (single backend model; see README)",
  },
};

const MODELS = {
  "gemini-web": { mode: 1, think: 4, desc: PUBLIC_MODELS["gemini-web"].desc },
  "gemini-3.7-flash": { mode: 1, think: 4, desc: "Legacy alias for gemini-web" },
  "gemini-3.6-flash": { mode: 1, think: 4, desc: "Legacy alias for gemini-web" },
  "gemini-3.5-flash": { mode: 1, think: 4, desc: "Legacy alias for gemini-web" },
  "gemini-3.5-flash-thinking": { mode: 2, think: 0, desc: "Legacy alias (thinking mode; no reasoning trace is exposed)" },
  "gemini-3.1-pro": { mode: 3, think: 4, desc: "Legacy alias (Pro mode; anonymous callers are served the same backend model)" },
  "gemini-3.1-pro-enhanced": { mode: 3, think: 4, extra: { 31: 2, 80: 3 }, desc: "Legacy alias (experimental; anonymous callers are served the same backend model)" },
  "gemini-auto": { mode: 4, think: 4, desc: "Legacy alias for gemini-web" },
  "gemini-3.5-flash-thinking-lite": { mode: 5, think: 0, desc: "Legacy alias for gemini-web" },
  "gemini-flash-lite": { mode: 6, think: 4, desc: "Legacy alias for gemini-web" },
};

const DEFAULT_CONFIG = {
  retryAttempts: 3,
  retryDelaySec: 2,
  requestTimeoutSec: 180,
  geminiBl: "boq_gemini-web-uiserver_20261218.13_p0",
  authUser: null,
  xsrfToken: null,
  defaultModel: "gemini-web",
  logRequests: true,
  temporaryChats: false,
  throttleCooldownSec: DEFAULT_COOLDOWN_SEC,
  maxBodyBytes: 10 * 1024 * 1024,
  corsOrigins: [],
  apiKeys: [],
  cookieString: "",
  sapisid: "",
};

// ─── errors ──────────────────────────────────────────────────────────────────

class UpstreamError extends Error {
  constructor(message, status = 502, code = "upstream_error", retryAfter = null) {
    super(message);
    this.name = "UpstreamError";
    this.status = status;
    this.code = code;
    this.retryAfter = retryAfter;
  }
}

class ThrottledError extends UpstreamError {
  constructor(message = "Gemini upstream is rate limiting this IP", retryAfter = DEFAULT_COOLDOWN_SEC) {
    super(message, 429, "upstream_throttled", retryAfter);
    this.name = "ThrottledError";
  }
}

class BodyTooLarge extends Error {}

let cooldownUntil = 0;

function resetCooldown() {
  cooldownUntil = 0;
}

function setCooldown(seconds) {
  const delay = Math.max(1, Math.floor(seconds || DEFAULT_COOLDOWN_SEC));
  cooldownUntil = Date.now() + delay * 1000;
}

function checkCooldown() {
  const remaining = (cooldownUntil - Date.now()) / 1000;
  if (remaining > 0) throw new ThrottledError(undefined, Math.floor(remaining) + 1);
}

// ─── small utilities ─────────────────────────────────────────────────────────

const encoder = new TextEncoder();
const decoder = new TextDecoder();

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function randomHex(chars) {
  const bytes = new Uint8Array(Math.ceil(chars / 2));
  crypto.getRandomValues(bytes);
  let out = "";
  for (const b of bytes) out += b.toString(16).padStart(2, "0");
  return out.slice(0, chars);
}

function uuid() {
  return crypto.randomUUID();
}

function nowSec() {
  return Math.floor(Date.now() / 1000);
}

function sanitizeLog(message) {
  return String(message)
    .replace(/([?&])([^?=&\s"#]+)=([^?&\s"#]*)/g, (whole, sep, name) => {
      let decoded = name;
      try { decoded = decodeURIComponent(name); } catch { /* keep raw */ }
      return decoded.toLowerCase() === "key" ? `${sep}${name}=[redacted]` : whole;
    })
    .replace(/[\r\n]+/g, " ");
}

function logMessage(config, message) {
  if (config.logRequests) console.log(`[${new Date().toISOString().slice(11, 19)}] ${sanitizeLog(message)}`);
}

function timingSafeEqual(a, b) {
  const left = encoder.encode(String(a));
  const right = encoder.encode(String(b));
  let diff = left.length ^ right.length;
  const len = Math.max(left.length, right.length);
  for (let i = 0; i < len; i++) diff |= (left[i] || 0) ^ (right[i] || 0);
  return diff === 0;
}

// ─── config ──────────────────────────────────────────────────────────────────

function envNumber(env, name, fallback) {
  const raw = env[name];
  if (raw === undefined || raw === null || raw === "") return fallback;
  const value = Number(raw);
  return Number.isFinite(value) ? value : fallback;
}

function envBool(env, name, fallback) {
  const raw = env[name];
  if (raw === undefined || raw === null || raw === "") return fallback;
  return !["0", "false", "no", "off"].includes(String(raw).toLowerCase());
}

function parseList(raw) {
  if (!raw) return [];
  const text = String(raw).trim();
  if (!text) return [];
  try {
    const parsed = JSON.parse(text);
    if (Array.isArray(parsed)) return parsed.map((v) => String(v)).map((s) => s.trim()).filter(Boolean);
  } catch { /* fall through to comma list */ }
  return text.split(",").map((s) => s.trim()).filter(Boolean);
}

function loadConfig(env) {
  {
    const e = env || {};
    return {
      retryAttempts: Math.max(1, Math.floor(envNumber(e, "RETRY_ATTEMPTS", DEFAULT_CONFIG.retryAttempts))),
      retryDelaySec: Math.max(0, envNumber(e, "RETRY_DELAY_SEC", DEFAULT_CONFIG.retryDelaySec)),
      requestTimeoutSec: Math.max(5, envNumber(e, "REQUEST_TIMEOUT_SEC", DEFAULT_CONFIG.requestTimeoutSec)),
      geminiBl: e.GEMINI_BL || DEFAULT_CONFIG.geminiBl,
      authUser: e.AUTH_USER !== undefined && e.AUTH_USER !== "" ? e.AUTH_USER : null,
      xsrfToken: e.XSRF_TOKEN || null,
      defaultModel: e.DEFAULT_MODEL || DEFAULT_CONFIG.defaultModel,
      logRequests: envBool(e, "LOG_REQUESTS", DEFAULT_CONFIG.logRequests),
      temporaryChats: envBool(e, "TEMPORARY_CHATS", DEFAULT_CONFIG.temporaryChats),
      throttleCooldownSec: envNumber(e, "THROTTLE_COOLDOWN_SEC", DEFAULT_CONFIG.throttleCooldownSec),
      maxBodyBytes: envNumber(e, "MAX_BODY_BYTES", DEFAULT_CONFIG.maxBodyBytes),
      corsOrigins: parseList(e.CORS_ORIGINS),
      apiKeys: parseList(e.API_KEYS),
      cookieString: e.COOKIE_STRING || "",
      sapisid: e.SAPISID || "",
    };
  }
}

// ─── models ──────────────────────────────────────────────────────────────────

function resolveModel(requested, config) {
  let name = typeof requested === "string" ? requested : config.defaultModel;
  let thinkOverride = null;
  if (name.includes("@think=")) {
    const idx = name.lastIndexOf("@think=");
    const thinkStr = name.slice(idx + 7);
    name = name.slice(0, idx);
    const parsed = Number.parseInt(thinkStr, 10);
    if (!/^-?\d+$/.test(thinkStr.trim())) {
      return { error: `Invalid think level: ${thinkStr}` };
    }
    thinkOverride = parsed;
  }
  let cfg = MODELS[name];
  if (!cfg) {
    logMessage(config, `Unknown model '${name}', falling back to '${config.defaultModel}'`);
    name = MODELS[config.defaultModel] ? config.defaultModel : "gemini-web";
    cfg = MODELS[name] || MODELS["gemini-web"];
  }
  return {
    name,
    mode: cfg.mode,
    think: thinkOverride !== null ? thinkOverride : cfg.think,
    extra: cfg.extra || null,
    error: null,
  };
}

// ─── wire parser (mirrors gemini_web2api/wire.py) ───────────────────────────

const CODE_REF_RE = /```(?:python|javascript|text)\?code_(?:reference|stdout)&code_event_index=\d+\n[\s\S]*?```\n?/g;
const CARD_RE = /http:\/\/googleusercontent\.com\/card_content\/\d+\n?/g;
const UI_GROUP_RE = /<ElicitationsGroup\b[^>]*>[\s\S]*?<\/ElicitationsGroup>/g;
const UI_SELF_CLOSING_RE = /<(?:FollowUp|Elicitation|FollowUpSuggestion)\b[^>]*?\/>/g;
const BARD_ERROR_RE = /BardErrorInfo[^\[]*\[(\d+)/;

function cleanText(text, strip = true) {
  let out = String(text ?? "");
  out = out.replace(CODE_REF_RE, "");
  out = out.replace(CARD_RE, "");
  out = out.replace(UI_GROUP_RE, "");
  out = out.replace(UI_SELF_CLOSING_RE, "");
  return strip ? out.trim() : out;
}

function* iterJsonPayloads(raw) {
  if (typeof raw !== "string") return;
  let text = raw;
  if (text.startsWith(")]}'")) {
    const nl = text.indexOf("\n");
    text = nl !== -1 ? text.slice(nl + 1) : "";
  }
  const stripped = text.trim();
  if (!stripped) return;
  try {
    yield JSON.parse(stripped);
    return;
  } catch { /* fall through to line framing */ }
  let buf = "";
  for (const line of text.split("\n")) {
    const s = line.trim();
    if (!s || /^\d+$/.test(s)) continue;
    buf += line + "\n";
    let value;
    try {
      value = JSON.parse(buf);
    } catch {
      continue;
    }
    yield value;
    buf = "";
  }
}

function* walkLists(node) {
  const stack = [node];
  while (stack.length) {
    const current = stack.pop();
    if (Array.isArray(current)) {
      yield current;
      for (let i = current.length - 1; i >= 0; i--) {
        const item = current[i];
        if (item && typeof item === "object") stack.push(item);
      }
    } else if (current && typeof current === "object") {
      for (const item of Object.values(current).reverse()) {
        if (item && typeof item === "object") stack.push(item);
      }
    }
  }
}

function isCandidate(node) {
  return (
    Array.isArray(node) &&
    node.length >= 2 &&
    typeof node[0] === "string" &&
    node[0].startsWith("rc_") &&
    Array.isArray(node[1]) &&
    node[1].every((seg) => typeof seg === "string")
  );
}

function* iterCandidates(node) {
  const stack = [node];
  while (stack.length) {
    const current = stack.pop();
    if (Array.isArray(current)) {
      if (isCandidate(current)) {
        yield current;
        continue;
      }
      for (let i = current.length - 1; i >= 0; i--) stack.push(current[i]);
    }
  }
}

function candidateState(candidate) {
  if (!Array.isArray(candidate) || candidate.length <= 8) return null;
  const state = candidate[8];
  if (Array.isArray(state) && state.length && Number.isInteger(state[0])) return state[0];
  if (Number.isInteger(state)) return state;
  return null;
}

function* iterInnerDocs(value) {
  for (const node of walkLists(value)) {
    if (node.length >= 3 && node[0] === "wrb.fr" && typeof node[2] === "string") {
      let inner;
      try {
        inner = JSON.parse(node[2]);
      } catch {
        continue;
      }
      if (Array.isArray(inner)) yield inner;
    }
  }
}

function newParsed() {
  return {
    rawText: "",
    state: null,
    servedModel: null,
    conversationId: null,
    responseId: null,
    quotaLimited: false,
    hasCandidate: false,
  };
}

function applyInner(result, inner) {
  if (inner.length > 1 && Array.isArray(inner[1]) && inner[1].length >= 2) {
    if (typeof inner[1][0] === "string") result.conversationId = inner[1][0];
    if (typeof inner[1][1] === "string") result.responseId = inner[1][1];
  }
  if (inner.length > 42 && typeof inner[42] === "string") result.servedModel = inner[42];
  if (inner.length > 54) {
    try {
      if (JSON.stringify(inner[54]).toLowerCase().includes("usage limit")) result.quotaLimited = true;
    } catch { /* ignore */ }
  }
  const candidates = [...iterCandidates(inner)];
  if (!candidates.length && inner.length > 4 && Array.isArray(inner[4])) {
    for (const part of inner[4]) {
      if (Array.isArray(part) && part.length > 1 && Array.isArray(part[1])) candidates.push(part);
    }
  }
  for (const candidate of candidates) {
    if (candidate.length > 1 && Array.isArray(candidate[1])) {
      const text = candidate[1].filter((seg) => typeof seg === "string").join("");
      if (text) {
        result.rawText = text;
        result.hasCandidate = true;
      }
    }
    const state = candidateState(candidate);
    if (state !== null) result.state = state;
  }
}

function errorFromValue(value) {
  let status = null;
  let code = null;
  let reason = null;
  let found = false;
  for (const node of walkLists(value)) {
    if (!node.length || typeof node[0] !== "string") continue;
    if (node[0] === "er") {
      found = true;
      if (node.length > 5 && Number.isInteger(node[5])) status = node[5];
      if (node.length > 9 && Number.isInteger(node[9])) code = node[9];
    }
  }
  if (!found) return null;
  for (const node of walkLists(value)) {
    if (node.length && typeof node[0] === "string" && node[0] === "e") {
      for (const idx of [4, 3]) {
        if (node.length > idx && Number.isInteger(node[idx])) {
          reason = node[idx];
          break;
        }
      }
      if (reason !== null) break;
    }
  }
  if (code === 9 || status === 429 || status === 405) return new ThrottledError();
  return new UpstreamError(
    `Gemini upstream rejected the request (status=${status}, code=${code}, reason=${reason})`,
    502,
    "upstream_rejected",
  );
}

function errorFromBody(raw) {
  for (const value of iterJsonPayloads(raw)) {
    const err = errorFromValue(value);
    if (err) return err;
  }
  const match = BARD_ERROR_RE.exec(raw || "");
  if (match) {
    return new UpstreamError(`Gemini upstream rejected the request (BardErrorInfo ${match[1]})`, 502, "bard_error_info");
  }
  return null;
}

function parseBody(raw) {
  const result = newParsed();
  for (const value of iterJsonPayloads(raw)) {
    const err = errorFromValue(value);
    if (err) throw err;
    for (const inner of iterInnerDocs(value)) applyInner(result, inner);
  }
  const match = BARD_ERROR_RE.exec(raw || "");
  if (match && !result.hasCandidate) {
    throw new UpstreamError(`Gemini upstream rejected the request (BardErrorInfo ${match[1]})`, 502, "bard_error_info");
  }
  return result;
}

function parseStreamLine(line) {
  const stripped = line.trim();
  if (!stripped || /^\d+$/.test(stripped) || stripped.startsWith(")]}'")) return newParsed();
  return parseBody(line);
}

function parsedText(parsed) {
  return parsed.hasCandidate ? cleanText(parsed.rawText) : "";
}

function parsedFinishReason(parsed) {
  return parsed.state === FINAL_STATE ? "stop" : "length";
}

function completionFromParsed(parsed) {
  const text = parsedText(parsed);
  if (!text.trim()) {
    throw new UpstreamError("Gemini upstream returned an empty response", 502, "empty_response");
  }
  return {
    text,
    finishReason: parsedFinishReason(parsed),
    servedModel: parsed.servedModel,
    state: parsed.state,
  };
}

// ─── upstream request (mirrors gemini.py) ───────────────────────────────────

function pickCookie(config) {
  const cookies = String(config.cookieString || "").split("|").map((s) => s.trim()).filter(Boolean);
  const sapisids = String(config.sapisid || "").split("|").map((s) => s.trim());
  if (!cookies.length) {
    const present = sapisids.filter(Boolean);
    return { cookie: "", sapisid: present.length ? present[Math.floor(Math.random() * present.length)] : "" };
  }
  const index = Math.floor(Math.random() * cookies.length);
  let sapisid = sapisids[index] || "";
  if (!sapisid) {
    const match = /SAPISID=([^;]+)/.exec(cookies[index]);
    if (match) sapisid = match[1];
  }
  return { cookie: cookies[index], sapisid };
}

async function makeSapisidHash(sapisid) {
  const ts = nowSec();
  const data = encoder.encode(`${ts} ${sapisid} https://gemini.google.com`);
  const hash = await crypto.subtle.digest("SHA-1", data);
  const hex = [...new Uint8Array(hash)].map((b) => b.toString(16).padStart(2, "0")).join("");
  return `SAPISIDHASH ${ts}_${hex}`;
}

function accountPrefix(config) {
  if (config.authUser === null || config.authUser === undefined || config.authUser === "") return "";
  return `/u/${config.authUser}`;
}

async function buildHeaders(config) {
  const prefix = accountPrefix(config);
  const headers = {
    "Content-Type": "application/x-www-form-urlencoded",
    "Origin": "https://gemini.google.com",
    "Referer": `https://gemini.google.com${prefix}/app`,
    "X-Same-Domain": "1",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
  };
  if (prefix) headers["X-Goog-AuthUser"] = String(config.authUser);
  const { cookie, sapisid } = pickCookie(config);
  if (cookie) headers["Cookie"] = cookie;
  if (sapisid) headers["Authorization"] = await makeSapisidHash(sapisid);
  return headers;
}

function buildPayload(prompt, modelId, thinkMode, extraFields, config) {
  const inner = new Array(102).fill(null);
  inner[0] = [prompt, 0, null, null, null, null, 0];
  inner[1] = ["en"];
  inner[2] = ["", "", "", null, null, null, null, null, null, ""];
  inner[6] = [0];
  inner[7] = 1;
  inner[10] = 1;
  inner[11] = 0;
  inner[17] = [[thinkMode]];
  inner[18] = 0;
  inner[27] = 1;
  inner[30] = [4];
  if (config.temporaryChats) {
    inner[41] = [1];
    inner[45] = 1;
  } else {
    inner[41] = [2];
  }
  inner[53] = 0;
  inner[59] = uuid();
  inner[61] = [];
  inner[68] = 1;
  inner[79] = modelId;
  if (extraFields) {
    for (const [key, value] of Object.entries(extraFields)) inner[Number(key)] = value;
  }
  const outer = [null, JSON.stringify(inner)];
  const params = new URLSearchParams();
  params.set("f.req", JSON.stringify(outer));
  if (config.xsrfToken) params.set("at", config.xsrfToken);
  return params.toString();
}

function geminiUrl(config) {
  const reqid = nowSec() % 1000000;
  return (
    `https://gemini.google.com${accountPrefix(config)}/_/BardChatUi/data/` +
    `assistant.lamda.BardFrontendService/StreamGenerate` +
    `?bl=${encodeURIComponent(config.geminiBl)}&hl=en&_reqid=${reqid}&rt=c`
  );
}

function errorForHttp(status, raw) {
  if ([301, 302, 303, 307, 308].includes(status)) return new ThrottledError(undefined, DEFAULT_COOLDOWN_SEC);
  const bodyError = errorFromBody(raw);
  if (bodyError) return bodyError;
  if (status === 429 || status === 405) return new ThrottledError(undefined, DEFAULT_COOLDOWN_SEC);
  return new UpstreamError(`Gemini upstream returned HTTP ${status}`, 502, "upstream_error");
}

const NON_RETRYABLE = new Set(["upstream_rejected", "bard_error_info", "empty_response", "upstream_rewrite"]);

function isRetryable(error) {
  if (error instanceof ThrottledError) return false;
  if (error instanceof UpstreamError && NON_RETRYABLE.has(error.code)) return false;
  return true;
}

function abortableFetch(url, init, timeoutMs) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(new Error("timeout")), timeoutMs);
  return {
    controller,
    promise: fetch(url, { ...init, signal: controller.signal }).finally(() => clearTimeout(timer)),
  };
}

function readWithDeadline(reader, timeoutMs, controller) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      try { controller.abort(); } catch { /* ignore */ }
      reject(new UpstreamError("Gemini upstream timed out", 502, "upstream_timeout"));
    }, timeoutMs);
    reader.read().then(
      (value) => { clearTimeout(timer); resolve(value); },
      (error) => { clearTimeout(timer); reject(error); },
    );
  });
}

async function postSync(url, body, headers, config) {
  const timeoutMs = config.requestTimeoutSec * 1000;
  const { promise } = abortableFetch(url, { method: "POST", headers, body }, timeoutMs);
  const resp = await promise;
  const raw = await resp.text();
  if (resp.status !== 200) throw errorForHttp(resp.status, raw);
  return raw;
}

async function generate(prompt, modelId, thinkMode, extraFields, config) {
  const body = buildPayload(prompt, modelId, thinkMode, extraFields, config);
  const url = geminiUrl(config);
  const headers = await buildHeaders(config);
  const attempts = config.retryAttempts;
  checkCooldown();
  let lastError = null;
  for (let attempt = 0; attempt < attempts; attempt++) {
    try {
      const raw = await postSync(url, body, headers, config);
      return completionFromParsed(parseBody(raw));
    } catch (error) {
      if (error instanceof ThrottledError) {
        setCooldown(error.retryAfter || config.throttleCooldownSec);
        throw error;
      }
      lastError = error;
      if (!isRetryable(error)) throw error;
    }
    if (attempt < attempts - 1) {
      logMessage(config, `Retry ${attempt + 1}/${attempts}: ${lastError && lastError.name}`);
      await sleep(config.retryDelaySec * 1000);
    }
  }
  throw lastError;
}

function consumeStreamLine(line, emittedClean, holder) {
  const parsed = parseStreamLine(line);
  if (parsed.servedModel) holder.servedModel = parsed.servedModel;
  if (parsed.state !== null) holder.state = parsed.state;
  if (!parsed.rawText) return [emittedClean, null];
  const cleaned = cleanText(parsed.rawText, false);
  if (cleaned.startsWith(emittedClean)) {
    const delta = cleaned.slice(emittedClean.length);
    return [cleaned, delta || null];
  }
  if (emittedClean.startsWith(cleaned)) return [emittedClean, null];
  throw new UpstreamError(
    "Gemini upstream rewrote its answer mid-stream; text already sent cannot be retracted",
    502,
    "upstream_rewrite",
  );
}

async function* generateStreamEvents(prompt, modelId, thinkMode, extraFields, config) {
  const body = buildPayload(prompt, modelId, thinkMode, extraFields, config);
  const url = geminiUrl(config);
  const headers = await buildHeaders(config);
  const attempts = config.retryAttempts;
  const timeoutMs = config.requestTimeoutSec * 1000;
  checkCooldown();
  let lastError = null;
  for (let attempt = 0; attempt < attempts; attempt++) {
    let streamed = false;
    let emittedClean = "";
    const holder = { state: null, servedModel: null };
    let controller = null;
    let reader = null;
    try {
      const started = abortableFetch(url, { method: "POST", headers, body }, timeoutMs);
      controller = started.controller;
      const resp = await started.promise;
      if (resp.status !== 200) {
        const raw = await resp.text();
        throw errorForHttp(resp.status, raw);
      }
      reader = resp.body.getReader();
      let buf = "";
      const consume = function* () {
        let idx;
        while ((idx = buf.indexOf("\n")) !== -1) {
          const line = buf.slice(0, idx);
          buf = buf.slice(idx + 1);
          const [nextEmitted, delta] = consumeStreamLine(line, emittedClean, holder);
          emittedClean = nextEmitted;
          if (delta) yield delta;
        }
      };
      try {
        while (true) {
          const { value, done } = await readWithDeadline(reader, timeoutMs, controller);
          if (done) break;
          buf += decoder.decode(value, { stream: true });
          for (const delta of consume()) {
            streamed = true;
            yield { type: "delta", text: delta };
          }
        }
        buf += decoder.decode();
        if (buf.trim()) {
          const [nextEmitted, delta] = consumeStreamLine(buf, emittedClean, holder);
          emittedClean = nextEmitted;
          if (delta) {
            streamed = true;
            yield { type: "delta", text: delta };
          }
        }
      } finally {
        try { await reader.cancel(); } catch { /* ignore */ }
      }
      if (!streamed) throw new UpstreamError("Gemini upstream returned an empty response", 502, "empty_response");
      yield {
        type: "done",
        finish_reason: holder.state === FINAL_STATE ? "stop" : "length",
        served_model: holder.servedModel,
      };
      return;
    } catch (error) {
      if (error instanceof ThrottledError) {
        setCooldown(error.retryAfter || config.throttleCooldownSec);
        throw error;
      }
      lastError = error;
      if (streamed || !isRetryable(error)) throw error;
    }
    if (attempt < attempts - 1) {
      logMessage(config, `Stream retry ${attempt + 1}/${attempts}: ${lastError && lastError.name}`);
      await sleep(config.retryDelaySec * 1000);
    }
  }
  throw lastError;
}

// ─── tools (mirrors tools.py) ────────────────────────────────────────────────

function buildToolChoiceInstruction(toolChoice) {
  if (toolChoice === "none") return "\n\nIMPORTANT: Do NOT call any tools. Respond with text only.";
  if (toolChoice === "required") return "\n\nIMPORTANT: You MUST call at least one tool. Do not respond with text only.";
  if (toolChoice && typeof toolChoice === "object") {
    const fnName = toolChoice.function && toolChoice.function.name;
    if (fnName) return `\n\nIMPORTANT: You MUST call the tool "${fnName}". Do not call other tools.`;
  }
  return "";
}

function isImagePart(part) {
  if (!part || typeof part !== "object") return false;
  const type = part.type;
  if (type === "image_url" || type === "input_image" || type === "image") return true;
  return Boolean(part.image_url || part.url || part.data || part.base64);
}

function messagesToPrompt(messages, tools, toolChoice) {
  const systemParts = [];
  const convoParts = [];
  let hasImages = false;
  const toolNamesById = {};
  const list = Array.isArray(messages) ? messages : [];

  for (const msg of list) {
    if (!msg || typeof msg !== "object") continue;
    for (const tc of msg.tool_calls || []) {
      const fn = (tc && tc.function) || {};
      if (tc && tc.id && fn.name) toolNamesById[tc.id] = fn.name;
    }
  }

  let toolBlock = "";
  if (tools && toolChoice !== "none") {
    const toolDefs = [];
    for (const tool of tools) {
      if (!tool || typeof tool !== "object") continue;
      const fn = tool.type === "function" && tool.function ? tool.function : tool;
      toolDefs.push({
        name: fn.name ?? tool.name ?? "",
        description: fn.description ?? tool.description ?? "",
        parameters: fn.parameters ?? tool.parameters ?? {},
      });
    }
    if (toolDefs.length) {
      const constraint = buildToolChoiceInstruction(toolChoice);
      toolBlock =
        "# Tool Use\n\n" +
        "You can call the following tools. Call format:\n" +
        '```tool_call\n{"name": "func_name", "arguments": {...}}\n```\n' +
        "When calling tools, output ONLY the tool_call block(s).\n\n" +
        `Available tools:\n${JSON.stringify(toolDefs, null, 2)}` +
        constraint;
    }
  }

  for (const msg of list) {
    if (!msg || typeof msg !== "object") continue;
    const role = msg.role || "user";
    let content = msg.content ?? "";
    if (Array.isArray(content)) {
      const textParts = [];
      for (const part of content) {
        if (typeof part === "string") {
          textParts.push(part);
        } else if (part && typeof part === "object") {
          if (part.type === "text" || part.type === "input_text") {
            textParts.push(part.text ?? "");
          } else if (isImagePart(part)) {
            hasImages = true;
            textParts.push("[Image attached]");
          }
        }
      }
      content = textParts.join(" ");
    } else if (content === null || content === undefined) {
      content = "";
    } else if (typeof content !== "string") {
      content = String(content);
    }

    if (role === "system" || role === "developer") {
      if (content) systemParts.push(`[System instruction]: ${content}`);
    } else if (role === "assistant") {
      if (Array.isArray(msg.tool_calls) && msg.tool_calls.length) {
        const tcStrs = msg.tool_calls.map((tc) => {
          const fn = (tc && tc.function) || {};
          return `\`\`\`tool_call\n{"name": "${fn.name}", "arguments": ${fn.arguments ?? "{}"}}\n\`\`\``;
        });
        convoParts.push(`[Assistant]: ${content || ""}\n${tcStrs.join("\n")}`);
      } else {
        convoParts.push(`[Assistant]: ${content}`);
      }
    } else if (role === "tool") {
      const name = msg.name || toolNamesById[msg.tool_call_id] || "";
      convoParts.push(`[Tool result for ${name}]: ${content}`);
    } else {
      convoParts.push(content || "");
    }
  }

  const ordered = [...systemParts, ...(toolBlock ? [toolBlock] : []), ...convoParts];
  const prompt = ordered.filter(Boolean).join("\n\n");
  return { prompt, hasImages };
}

function toolArguments(raw) {
  if (typeof raw === "string") return raw;
  if (raw === null || raw === undefined) return "{}";
  return JSON.stringify(raw);
}

function parseToolCalls(text, declaredNames) {
  const declared = declaredNames ? new Set(declaredNames) : null;
  const toolCalls = [];
  const spans = [];
  const pattern = /```(tool_call|json)\s*\n?([\s\S]*?)```/g;
  let match;
  while ((match = pattern.exec(text)) !== null) {
    const fence = match[1];
    const payload = match[2].trim();
    let data;
    try {
      data = JSON.parse(payload);
    } catch {
      continue;
    }
    if (!data || typeof data !== "object" || !data.name) continue;
    if (fence === "json" && !("arguments" in data) && !("args" in data)) continue;
    if (fence === "json" && declared) {
      if (typeof data.name !== "string" || !declared.has(data.name)) continue;
    }
    toolCalls.push({
      id: `call_${randomHex(8)}`,
      type: "function",
      function: { name: data.name, arguments: toolArguments(data.arguments ?? data.args) },
    });
    spans.push([match.index, match.index + match[0].length]);
  }
  if (!spans.length) return [text.trim(), toolCalls];
  const cleanParts = [];
  let lastEnd = 0;
  for (const [start, end] of spans) {
    cleanParts.push(text.slice(lastEnd, start));
    lastEnd = end;
  }
  cleanParts.push(text.slice(lastEnd));
  return [cleanParts.join("").trim(), toolCalls];
}

function declaredToolNames(tools) {
  const names = new Set();
  for (const tool of tools || []) {
    if (!tool || typeof tool !== "object") continue;
    const fn = tool.function && typeof tool.function === "object" ? tool.function : tool;
    if (typeof fn.name === "string" && fn.name) names.add(fn.name);
  }
  return names;
}

function declaredGoogleToolNames(req) {
  const names = new Set();
  for (const group of req.tools || []) {
    if (!group || typeof group !== "object") continue;
    for (const fn of group.functionDeclarations || []) {
      if (fn && typeof fn === "object" && typeof fn.name === "string" && fn.name) names.add(fn.name);
    }
  }
  return names;
}

function buildToolPrompt(toolDefs) {
  const toolSpec = JSON.stringify(toolDefs, null, 2);
  return (
    "# Tool Use\n\n" +
    "You can call the following tools to help accomplish tasks. " +
    "These tools connect to the user's local environment and will execute when called.\n\n" +
    "Call format (use this exact format):\n" +
    "```function_call\n" +
    '{"name": "<tool_name>", "args": {<arguments>}}\n' +
    "```\n\n" +
    "When calling tools:\n" +
    "- Output ONLY the function_call block(s), nothing else\n" +
    "- You may call multiple tools with multiple blocks\n" +
    "- After receiving a [Tool result for ...], use that data to answer the user\n\n" +
    `Available tools:\n${toolSpec}`
  );
}

function googleToolChoiceInstruction(req) {
  const toolConfig = req.toolConfig || {};
  const fcConfig = toolConfig.functionCallingConfig || {};
  const mode = fcConfig.mode || "AUTO";
  const allowed = fcConfig.allowedFunctionNames || [];
  if (mode === "NONE") return "\n\nIMPORTANT: Do NOT call any tools. Respond with text only.";
  if (mode === "ANY") {
    if (allowed.length) {
      const names = allowed.map((n) => `"${n}"`).join(", ");
      return `\n\nIMPORTANT: You MUST call one of these tools: ${names}. Do not respond with text only.`;
    }
    return "\n\nIMPORTANT: You MUST call at least one tool. Do not respond with text only.";
  }
  return "";
}

function googleContentsToPrompt(req) {
  const parts = [];
  let hasImages = false;
  const toolConfig = req.toolConfig || {};
  const fcMode = (toolConfig.functionCallingConfig || {}).mode || "AUTO";
  const tools = req.tools;
  const toolDefs = [];
  if (tools && fcMode !== "NONE") {
    for (const group of tools) {
      for (const fn of (group && group.functionDeclarations) || []) {
        const td = { name: fn.name ?? "", description: fn.description ?? "" };
        const params = fn.parameters || fn.parametersJsonSchema;
        if (params) td.parameters = params;
        toolDefs.push(td);
      }
    }
  }
  const sysInst = req.systemInstruction;
  if (sysInst) {
    const sysParts = sysInst.parts || [];
    const sysText = sysParts.map((p) => (p && p.text) || "").filter(Boolean).join(" ");
    if (sysText) {
      if (toolDefs.length) {
        const constraint = googleToolChoiceInstruction(req);
        parts.push(`${sysText}\n\n${buildToolPrompt(toolDefs)}${constraint}`);
      } else {
        parts.push(sysText);
      }
    }
  } else if (toolDefs.length) {
    const constraint = googleToolChoiceInstruction(req);
    parts.push(`${buildToolPrompt(toolDefs)}${constraint}`);
  }

  for (const content of req.contents || []) {
    if (!content || typeof content !== "object") continue;
    const role = content.role || "user";
    const msgParts = [];
    for (const p of content.parts || []) {
      if (!p || typeof p !== "object") continue;
      if (p.text) {
        msgParts.push(p.text);
      } else if (p.inlineData) {
        hasImages = true;
        msgParts.push("[Image attached]");
      } else if (p.functionCall) {
        const fc = p.functionCall;
        msgParts.push(`\`\`\`function_call\n${JSON.stringify({ name: fc.name, args: fc.args ?? {} })}\n\`\`\``);
      } else if (p.functionResponse) {
        const fr = p.functionResponse;
        msgParts.push(`[Tool result for ${fr.name ?? ""}]: ${JSON.stringify(fr.response ?? {})}`);
      }
    }
    const text = msgParts.join("\n");
    if (role === "model") {
      parts.push(`[Assistant]: ${text}`);
    } else {
      parts.push(text);
    }
  }
  return { prompt: parts.filter(Boolean).join("\n\n"), hasImages };
}

function parseGoogleFunctionCalls(text, declaredNames) {
  const declared = declaredNames ? new Set(declaredNames) : null;
  const functionCalls = [];
  let spans = [];
  const fencePattern = /```(function_call|tool_call|json)\s*\n?([\s\S]*?)```/g;
  let match;
  while ((match = fencePattern.exec(text)) !== null) {
    const fence = match[1];
    let data;
    try {
      data = JSON.parse(match[2].trim());
    } catch {
      continue;
    }
    if (!data || typeof data !== "object" || !data.name) continue;
    if (!("args" in data) && !("arguments" in data)) continue;
    if (fence === "json" && declared) {
      if (typeof data.name !== "string" || !declared.has(data.name)) continue;
    }
    functionCalls.push({ name: data.name, args: data.args !== undefined ? data.args : data.arguments });
    spans.push([match.index, match.index + match[0].length]);
  }
  const barePattern = /(?:^|\n)function_call\s*\n(\{[^\n]*\})/g;
  while ((match = barePattern.exec(text)) !== null) {
    if (spans.some(([start, end]) => start <= match.index && match.index < end)) continue;
    let data;
    try {
      data = JSON.parse(match[1]);
    } catch {
      continue;
    }
    if (!data || typeof data !== "object" || !data.name) continue;
    functionCalls.push({ name: data.name, args: data.args !== undefined ? data.args : (data.arguments ?? {}) });
    spans.push([match.index, match.index + match[0].length]);
  }
  spans = spans.sort((a, b) => a[0] - b[0]);
  const merged = [];
  for (const [start, end] of spans) {
    if (merged.length && start < merged[merged.length - 1][1]) {
      merged[merged.length - 1][1] = Math.max(merged[merged.length - 1][1], end);
    } else {
      merged.push([start, end]);
    }
  }
  const cleanParts = [];
  let lastEnd = 0;
  for (const [start, end] of merged) {
    cleanParts.push(text.slice(lastEnd, start));
    lastEnd = end;
  }
  cleanParts.push(text.slice(lastEnd));
  let clean = cleanParts.join("").trim();
  if (!functionCalls.length && clean.startsWith("{")) {
    try {
      const data = JSON.parse(clean);
      if (data && typeof data === "object" && data.name && ("args" in data || "arguments" in data)) {
        if (!declared || (typeof data.name === "string" && declared.has(data.name))) {
          functionCalls.push({ name: data.name, args: data.args !== undefined ? data.args : (data.arguments ?? {}) });
          clean = "";
        }
      }
    } catch { /* not JSON */ }
  }
  return [clean, functionCalls];
}

// ─── HTTP helpers ────────────────────────────────────────────────────────────

function errorBody(message, type = "invalid_request_error", code = null) {
  return { error: { message, type, code } };
}

function corsHeaders(config, request) {
  const origins = config.corsOrigins || [];
  if (!origins.length) return {};
  const origin = request.headers.get("Origin");
  if (!origin) return {};
  if (origins.includes("*")) return { "Access-Control-Allow-Origin": "*" };
  if (origins.includes(origin)) return { "Access-Control-Allow-Origin": origin, "Vary": "Origin" };
  return {};
}

function jsonResponse(config, request, data, status = 200, extraHeaders = null) {
  const headers = {
    "Content-Type": "application/json",
    ...corsHeaders(config, request),
    ...(extraHeaders || {}),
  };
  return new Response(JSON.stringify(data), { status, headers });
}

function sendError(config, request, message, status, type = "invalid_request_error", code = null, extraHeaders = null) {
  return jsonResponse(config, request, errorBody(message, type, code), status, extraHeaders);
}

function sendUpstreamError(config, request, error) {
  if (error instanceof ThrottledError) {
    const retryAfter = String(error.retryAfter || config.throttleCooldownSec);
    return jsonResponse(
      config,
      request,
      errorBody("Gemini upstream is rate limiting this IP; retry later", "rate_limit_error", "upstream_throttled"),
      429,
      { "Retry-After": retryAfter },
    );
  }
  if (error instanceof UpstreamError) {
    const status = error.status >= 400 && error.status < 600 ? error.status : 502;
    return sendError(config, request, error.message, status, "upstream_error", error.code);
  }
  logMessage(config, `Unhandled upstream error: ${(error && error.name) || "Error"}`);
  return sendError(config, request, "internal server error", 500, "server_error", "internal_error");
}

function sseErrorPayload(error) {
  if (error instanceof ThrottledError) {
    return JSON.stringify(errorBody("Gemini upstream is rate limiting this IP; retry later", "upstream_error", "upstream_throttled"));
  }
  if (error instanceof UpstreamError) {
    return JSON.stringify(errorBody(error.message, "upstream_error", error.code));
  }
  return JSON.stringify(errorBody("internal server error", "upstream_error", "internal_error"));
}

function sseResponse(config, request, run, onCancel) {
  let closed = false;
  let heartbeat = null;
  const stream = new ReadableStream({
    async start(controller) {
      const write = (text) => {
        if (closed) return;
        try {
          controller.enqueue(encoder.encode(text));
        } catch {
          closed = true;
        }
      };
      heartbeat = setInterval(() => write(": heartbeat\n\n"), 2000);
      try {
        await run(write);
      } catch (error) {
        logMessage(config, `Stream error: ${(error && error.name) || "Error"}`);
        write(`data: ${sseErrorPayload(error)}\n\n`);
        write("data: [DONE]\n\n");
      } finally {
        if (heartbeat) clearInterval(heartbeat);
        closed = true;
        try { controller.close(); } catch { /* already closed */ }
      }
    },
    cancel() {
      closed = true;
      if (heartbeat) clearInterval(heartbeat);
      if (onCancel) {
        try { onCancel(); } catch { /* ignore */ }
      }
    },
  });
  return new Response(stream, {
    status: 200,
    headers: {
      "Content-Type": "text/event-stream",
      "Cache-Control": "no-cache",
      ...corsHeaders(config, request),
    },
  });
}

async function readBodyText(request, maxBytes) {
  const declared = Number(request.headers.get("content-length") || 0);
  if (Number.isFinite(declared) && declared > maxBytes) throw new BodyTooLarge();
  if (!request.body) return "";
  const reader = request.body.getReader();
  const chunks = [];
  let total = 0;
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > maxBytes) {
      try { await reader.cancel(); } catch { /* ignore */ }
      throw new BodyTooLarge();
    }
    chunks.push(value);
  }
  const merged = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    merged.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return decoder.decode(merged);
}

function parseJsonRequest(raw) {
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

function authorized(request, url, config) {
  const keys = config.apiKeys;
  if (!keys.length) return false;
  const candidates = [];
  const auth = request.headers.get("authorization") || "";
  if (auth.startsWith("Bearer ")) candidates.push(auth.slice(7));
  for (const header of ["x-api-key", "x-goog-api-key"]) {
    const value = request.headers.get(header);
    if (value) candidates.push(value);
  }
  for (const value of url.searchParams.getAll("key")) candidates.push(value);
  for (const candidate of candidates) {
    for (const key of keys) {
      if (timingSafeEqual(candidate, key)) return true;
    }
  }
  return false;
}

function unauthorized(config, request) {
  return sendError(
    config,
    request,
    config.apiKeys.length ? "invalid api key" : "invalid api key (API_KEYS is not configured)",
    401,
    "authentication_error",
    "invalid_api_key",
    { "WWW-Authenticate": "Bearer" },
  );
}

const ZERO_USAGE = { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 };
const ZERO_RESPONSES_USAGE = { input_tokens: 0, output_tokens: 0, total_tokens: 0 };

// ─── routes ──────────────────────────────────────────────────────────────────

function listModels(config) {
  return {
    object: "list",
    data: Object.entries(PUBLIC_MODELS).map(([id, cfg]) => ({
      id,
      object: "model",
      created: 1700000000,
      owned_by: "google",
      description: cfg.desc,
    })),
  };
}

function listGoogleModels() {
  return {
    models: Object.entries(PUBLIC_MODELS).map(([name, cfg]) => ({
      name: `models/${name}`,
      displayName: name,
      description: cfg.desc,
      supportedGenerationMethods: ["generateContent", "streamGenerateContent"],
    })),
  };
}

async function handleChat(request, config, rawBody) {
  const req = parseJsonRequest(rawBody);
  if (!req) return sendError(config, request, "invalid JSON", 400);
  const resolved = resolveModel(req.model ?? config.defaultModel, config);
  if (resolved.error) return sendError(config, request, resolved.error, 400);

  const tools = Array.isArray(req.tools) && req.tools.length ? req.tools : null;
  const toolChoice = req.tool_choice ?? "auto";
  const { prompt, hasImages } = messagesToPrompt(req.messages ?? [], tools, toolChoice);
  if (!prompt.trim()) return sendError(config, request, "empty prompt", 400);
  if (hasImages) {
    return sendError(
      config, request,
      "image input is not supported by the Cloudflare Worker; use the Python server",
      501, "not_implemented", "not_implemented",
    );
  }

  const stream = Boolean(req.stream);
  const cid = `chatcmpl-${randomHex(12)}`;

  if (stream && (!tools || toolChoice === "none")) {
    const events = generateStreamEvents(prompt, resolved.mode, resolved.think, resolved.extra, config);
    let first;
    try {
      first = await events.next();
    } catch (error) {
      return sendUpstreamError(config, request, error);
    }
    return sseResponse(
      config,
      request,
      async (write) => {
        const created = nowSec();
        const roleChunk = {
          id: cid,
          object: "chat.completion.chunk",
          created,
          model: resolved.name,
          choices: [{ index: 0, delta: { role: "assistant" }, finish_reason: null }],
        };
        write(`data: ${JSON.stringify(roleChunk)}\n\n`);
        let finishReason = "stop";
        const handleEvent = (event) => {
          if (event.type === "delta") {
            const chunk = {
              id: cid,
              object: "chat.completion.chunk",
              created,
              model: resolved.name,
              choices: [{ index: 0, delta: { content: event.text }, finish_reason: null }],
            };
            write(`data: ${JSON.stringify(chunk)}\n\n`);
          } else if (event.type === "done") {
            finishReason = event.finish_reason || "stop";
          }
        };
        if (!first.done) handleEvent(first.value);
        for await (const event of events) handleEvent(event);
        const end = {
          id: cid,
          object: "chat.completion.chunk",
          created,
          model: resolved.name,
          choices: [{ index: 0, delta: {}, finish_reason: finishReason }],
        };
        write(`data: ${JSON.stringify(end)}\n\n`);
        write("data: [DONE]\n\n");
      },
      () => events.return?.(),
    );
  }

  let completion;
  try {
    completion = await generate(prompt, resolved.mode, resolved.think, resolved.extra, config);
  } catch (error) {
    return sendUpstreamError(config, request, error);
  }
  let text = completion.text;
  let toolCalls = null;
  if (tools && text && toolChoice !== "none") {
    [text, toolCalls] = parseToolCalls(text, declaredToolNames(tools));
  }
  if (!text && !(toolCalls && toolCalls.length)) {
    return sendUpstreamError(config, request, new UpstreamError("Gemini upstream returned an empty response", 502, "empty_response"));
  }
  const msg = { role: "assistant", content: text || null };
  if (toolCalls && toolCalls.length) msg.tool_calls = toolCalls;
  const finish = toolCalls && toolCalls.length ? "tool_calls" : completion.finishReason;

  if (stream) {
    return sseResponse(config, request, async (write) => {
      const chunk = {
        id: cid,
        object: "chat.completion.chunk",
        created: nowSec(),
        model: resolved.name,
        choices: [{ index: 0, delta: msg, finish_reason: finish }],
      };
      write(`data: ${JSON.stringify(chunk)}\n\n`);
      write("data: [DONE]\n\n");
    });
  }
  return jsonResponse(config, request, {
    id: cid,
    object: "chat.completion",
    created: nowSec(),
    model: resolved.name,
    choices: [{ index: 0, message: msg, finish_reason: finish }],
    usage: ZERO_USAGE,
  });
}

function buildResponsesMessages(req) {
  const messages = [];
  if (req.instructions) messages.push({ role: "system", content: req.instructions });
  const inputItems = req.input ?? [];
  if (typeof inputItems === "string") {
    messages.push({ role: "user", content: inputItems });
  } else if (Array.isArray(inputItems)) {
    for (const item of inputItems) {
      if (typeof item === "string") {
        messages.push({ role: "user", content: item });
      } else if (item && typeof item === "object") {
        if (item.type === "function_call_output") {
          messages.push({
            role: "tool",
            tool_call_id: item.call_id ?? "",
            name: item.name ?? "",
            content: item.output ?? "",
          });
        } else if (["input_text", "input_image", "image"].includes(item.type)) {
          messages.push({ role: "user", content: [item] });
        } else if (item.role === "assistant" || (item.type === "message" && item.role === "assistant")) {
          const cp = item.content ?? [];
          let textAcc = "";
          const tcList = [];
          if (Array.isArray(cp)) {
            for (const c of cp) {
              if (!c || typeof c !== "object") continue;
              if (c.type === "output_text") textAcc += c.text ?? "";
              else if (c.type === "function_call") tcList.push(c);
            }
          } else if (typeof cp === "string") {
            textAcc = cp;
          }
          const m = { role: "assistant", content: textAcc || null };
          if (tcList.length) {
            m.tool_calls = tcList.map((tc, i) => ({
              id: tc.call_id ?? `call_${i}`,
              type: "function",
              function: { name: tc.name ?? "", arguments: tc.arguments ?? "{}" },
            }));
          }
          messages.push(m);
        } else {
          messages.push({ role: item.role || "user", content: item.content ?? "" });
        }
      }
    }
  }
  return messages;
}

function normalizeResponsesTools(tools) {
  if (!tools) return tools;
  return tools.map((t) => {
    if (t && t.type === "function" && !("function" in t)) {
      return {
        type: "function",
        function: { name: t.name, description: t.description ?? "", parameters: t.parameters ?? {} },
      };
    }
    return t;
  });
}

async function handleResponses(request, config, rawBody) {
  const req = parseJsonRequest(rawBody);
  if (!req) return sendError(config, request, "invalid JSON", 400);
  const resolved = resolveModel(req.model ?? config.defaultModel, config);
  if (resolved.error) return sendError(config, request, resolved.error, 400);

  const messages = buildResponsesMessages(req);
  const normalizedTools = normalizeResponsesTools(req.tools);
  const tools = Array.isArray(normalizedTools) && normalizedTools.length ? normalizedTools : null;
  const toolChoice = req.tool_choice ?? "auto";
  const { prompt, hasImages } = messagesToPrompt(messages, tools, toolChoice);
  if (!prompt.trim()) return sendError(config, request, "empty input", 400);
  if (hasImages) {
    return sendError(
      config, request,
      "image input is not supported by the Cloudflare Worker; use the Python server",
      501, "not_implemented", "not_implemented",
    );
  }

  let completion;
  try {
    completion = await generate(prompt, resolved.mode, resolved.think, resolved.extra, config);
  } catch (error) {
    return sendUpstreamError(config, request, error);
  }
  let text = completion.text;
  let toolCalls = null;
  if (tools && text && toolChoice !== "none") {
    [text, toolCalls] = parseToolCalls(text, declaredToolNames(tools));
  }
  if (!text && !(toolCalls && toolCalls.length)) {
    return sendUpstreamError(config, request, new UpstreamError("Gemini upstream returned an empty response", 502, "empty_response"));
  }

  const rid = `resp_${randomHex(16)}`;
  const mid = `msg_${randomHex(12)}`;
  const output = [];
  if (toolCalls && toolCalls.length) {
    for (const tc of toolCalls) {
      output.push({
        type: "function_call",
        id: tc.id,
        call_id: tc.id,
        name: tc.function.name,
        arguments: tc.function.arguments,
        status: "completed",
      });
    }
  }
  if (text || !(toolCalls && toolCalls.length)) {
    output.push({
      type: "message",
      id: mid,
      role: "assistant",
      status: "completed",
      content: [{ type: "output_text", text: text || "", annotations: [] }],
    });
  }

  if (req.stream) {
    return sseResponse(config, request, async (write) => {
      let sequenceNumber = 0;
      const emit = (eventType, fields) => {
        sequenceNumber += 1;
        const event = { type: eventType, sequence_number: sequenceNumber, ...fields };
        write(`event: ${eventType}\ndata: ${JSON.stringify(event)}\n\n`);
      };
      const baseResponse = { id: rid, object: "response", created_at: nowSec(), model: resolved.name };
      emit("response.created", { response: { ...baseResponse, status: "in_progress", output: [], usage: null } });
      emit("response.in_progress", { response: { ...baseResponse, status: "in_progress", output: [], usage: null } });
      for (let outputIndex = 0; outputIndex < output.length; outputIndex++) {
        const item = output[outputIndex];
        if (item.type === "function_call") {
          const pendingItem = {
            type: "function_call",
            id: item.id,
            call_id: item.call_id,
            name: item.name,
            arguments: "",
            status: "in_progress",
          };
          emit("response.output_item.added", { output_index: outputIndex, item: pendingItem });
          emit("response.function_call_arguments.delta", { item_id: item.id, output_index: outputIndex, delta: item.arguments });
          emit("response.function_call_arguments.done", { item_id: item.id, output_index: outputIndex, arguments: item.arguments });
          emit("response.output_item.done", { output_index: outputIndex, item });
        } else if (item.type === "message") {
          const pendingItem = {
            type: "message",
            id: item.id,
            role: "assistant",
            status: "in_progress",
            content: [],
          };
          emit("response.output_item.added", { output_index: outputIndex, item: pendingItem });
          for (let contentIndex = 0; contentIndex < item.content.length; contentIndex++) {
            const contentPart = item.content[contentIndex];
            const fields = { item_id: item.id, output_index: outputIndex, content_index: contentIndex };
            emit("response.content_part.added", { ...fields, part: { type: "output_text", text: "", annotations: [] } });
            emit("response.output_text.delta", { ...fields, delta: contentPart.text });
            emit("response.output_text.done", { ...fields, text: contentPart.text });
            emit("response.content_part.done", { ...fields, part: contentPart });
          }
          emit("response.output_item.done", { output_index: outputIndex, item });
        }
      }
      emit("response.completed", {
        response: { ...baseResponse, status: "completed", output, usage: ZERO_RESPONSES_USAGE },
      });
    });
  }

  return jsonResponse(config, request, {
    id: rid,
    object: "response",
    created_at: nowSec(),
    status: "completed",
    model: resolved.name,
    output,
    usage: ZERO_RESPONSES_USAGE,
  });
}

async function handleGoogleGenerate(request, config, rawBody, stream, modelName) {
  const req = parseJsonRequest(rawBody);
  if (!req) return sendError(config, request, "invalid JSON", 400);
  const resolved = resolveModel(modelName || config.defaultModel, config);
  if (resolved.error) return sendError(config, request, resolved.error, 400);

  const toolConfig = req.toolConfig || {};
  const fcMode = (toolConfig.functionCallingConfig || {}).mode || "AUTO";
  const hasTools = Boolean(req.tools && (Array.isArray(req.tools) ? req.tools.length : true)) && fcMode !== "NONE";
  const { prompt, hasImages } = googleContentsToPrompt(req);
  if (!prompt.trim()) return sendError(config, request, "empty content", 400);
  if (hasImages) {
    return sendError(
      config, request,
      "inline image data is not supported by the Cloudflare Worker; use the Python server",
      501, "not_implemented", "not_implemented",
    );
  }
  logMessage(config, `Google API: model=${resolved.name} stream=${stream} tools=${hasTools} prompt_len=${prompt.length}`);

  if (stream && !hasTools) {
    const events = generateStreamEvents(prompt, resolved.mode, resolved.think, resolved.extra, config);
    let first;
    try {
      first = await events.next();
    } catch (error) {
      return sendUpstreamError(config, request, error);
    }
    return sseResponse(
      config,
      request,
      async (write) => {
        let finishReason = "STOP";
        const handleEvent = (event) => {
          if (event.type === "delta" && event.text) {
            const chunkObj = {
              candidates: [{ content: { parts: [{ text: event.text }], role: "model" }, index: 0 }],
              modelVersion: resolved.name,
            };
            write(`data: ${JSON.stringify(chunkObj)}\n\n`);
          } else if (event.type === "done") {
            finishReason = event.finish_reason === "length" ? "MAX_TOKENS" : "STOP";
          }
        };
        if (!first.done) handleEvent(first.value);
        for await (const event of events) handleEvent(event);
        const finalChunk = { candidates: [{ finishReason, index: 0 }], modelVersion: resolved.name };
        write(`data: ${JSON.stringify(finalChunk)}\n\n`);
      },
      () => events.return?.(),
    );
  }

  let completion;
  try {
    completion = await generate(prompt, resolved.mode, resolved.think, resolved.extra, config);
  } catch (error) {
    return sendUpstreamError(config, request, error);
  }

  let text = completion.text;
  const responseParts = [];
  if (hasTools && text) {
    const [clean, functionCalls] = parseGoogleFunctionCalls(text, declaredGoogleToolNames(req));
    if (functionCalls.length) {
      if (clean) responseParts.push({ text: clean });
      for (const fc of functionCalls) responseParts.push({ functionCall: { name: fc.name, args: fc.args } });
    } else {
      responseParts.push({ text });
    }
  } else if (text) {
    responseParts.push({ text });
  }
  if (!responseParts.length) {
    return sendUpstreamError(config, request, new UpstreamError("Gemini upstream returned an empty response", 502, "empty_response"));
  }

  const finishReason = completion.finishReason === "length" ? "MAX_TOKENS" : "STOP";
  const responseObj = {
    candidates: [{ content: { parts: responseParts, role: "model" }, finishReason, index: 0 }],
    modelVersion: resolved.name,
  };
  if (stream) {
    return sseResponse(config, request, async (write) => {
      write(`data: ${JSON.stringify(responseObj)}\n\n`);
    });
  }
  return jsonResponse(config, request, responseObj);
}

async function handleRequest(request, env) {
  const config = loadConfig(env);
  const url = new URL(request.url);
  const path = url.pathname || "/";
  const method = request.method.toUpperCase();

  if (method === "OPTIONS") {
    const headers = { ...corsHeaders(config, request) };
    if (headers["Access-Control-Allow-Origin"]) {
      headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS";
      headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type, x-api-key, x-goog-api-key";
    }
    return new Response(null, { status: 204, headers });
  }

  if (method === "GET") {
    if (path === "/") return jsonResponse(config, request, { status: "ok" });
    if (!authorized(request, url, config)) return unauthorized(config, request);
    if (path === "/v1/models") return jsonResponse(config, request, listModels(config));
    if (path === "/v1beta/models") return jsonResponse(config, request, listGoogleModels());
    return sendError(config, request, "not found", 404, "invalid_request_error", "not_found");
  }

  if (method !== "POST") {
    return sendError(config, request, "not found", 404, "invalid_request_error", "not_found");
  }

  if (!authorized(request, url, config)) return unauthorized(config, request);

  let rawBody;
  try {
    rawBody = await readBodyText(request, config.maxBodyBytes);
  } catch (error) {
    if (error instanceof BodyTooLarge) {
      return sendError(config, request, "request body too large", 413, "invalid_request_error", "body_too_large");
    }
    throw error;
  }

  if (path === "/v1/chat/completions") return handleChat(request, config, rawBody);
  if (path === "/v1/responses") return handleResponses(request, config, rawBody);

  const googleMatch = /^\/v1beta\/models\/([^:]+):(generateContent|streamGenerateContent)$/.exec(path);
  if (googleMatch) {
    return handleGoogleGenerate(request, config, rawBody, googleMatch[2] === "streamGenerateContent", googleMatch[1]);
  }
  return sendError(config, request, "not found", 404, "invalid_request_error", "not_found");
}

export default {
  async fetch(request, env) {
    try {
      return await handleRequest(request, env);
    } catch (error) {
      const config = loadConfig(env);
      logMessage(config, `Unhandled error: ${(error && error.name) || "Error"}`);
      return sendError(config, request, "internal server error", 500, "server_error", "internal_error");
    }
  },
};

export const _internal = {
  VERSION,
  resetCooldown,
  parseBody,
  parsedText,
  parsedFinishReason,
  cleanText,
  resolveModel,
  messagesToPrompt,
  parseToolCalls,
  googleContentsToPrompt,
  parseGoogleFunctionCalls,
};
