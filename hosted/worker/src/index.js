/**
 * propwash-api: the server half of the hosted propwash (static site on GitHub Pages).
 *
 *   GET  /api/health          index counts, like the server's
 *   GET  /api/config          the server's /api/config shape, for the hosted setup
 *   POST /api/messages        relays a streamed Anthropic Messages request on the host's key,
 *                             for people who have the host's password (X-Propwash-Password)
 *   POST /api/tool            runs one knowledge tool against D1: {name, input}
 *   GET  /api/params          every setting of one firmware version (the in-browser analyzer)
 *   GET  /api/params/versions which versions /api/params has
 *
 * Errors use the server's shape and codes: {"error": {"code", "message", ...}} (web/app.py).
 *
 * The free plan allows ~10 ms of CPU per request, so the Worker never parses the model's
 * stream: it validates the request body once and pipes the upstream response through as-is.
 * /api/params is served from gzip'd JSON prepared at export time (hosted/worker/export_d1.py).
 */

import { FIRMWARES, TOOL_NAMES, getInfo, indexReady, isTool, runTool } from "./knowledge.js";
import { compareVersions } from "./py.js";

// Opus only (the host's choice). A declined request falls back server-side to another Opus.
const MODELS = ["claude-opus-5-5"];
const DEFAULT_MODEL = "claude-opus-5-5";
const MAX_TOKENS = 64_000;
const MAX_MESSAGES_BODY = 4 * 1024 * 1024;
const MAX_TOOL_BODY = 256 * 1024;
const ANTHROPIC_VERSION = "2023-06-01";
// Beta headers the browser may send. The server's agent (web/agent.py) uses only the
// fallback beta, and only for Opus 5.5 / 5; web_search_20260209 / web_fetch_20260209 need none.
const ALLOWED_BETAS = new Set(["server-side-fallback-2026-07-01"]);
// Top-level request fields relayed. Anything else (speed, container, mcp_servers, ...) could
// change what the host pays for, so it is refused rather than forwarded.
const ALLOWED_FIELDS = new Set(["model", "max_tokens", "messages", "system", "tools", "tool_choice", "thinking",
  "output_config", "cache_control", "fallbacks", "stream", "metadata", "stop_sequences", "temperature", "top_p", "top_k"]);
// Server tools the browser may declare (client tools have no type, or type "custom").
const ALLOWED_TOOL_TYPES = new Set(["custom", "web_search_20260209", "web_fetch_20260209"]);
const ALLOWED_FALLBACK_MODELS = new Set([...MODELS, "claude-opus-5", "claude-opus-4-8"]);
// Wrong passwords per address bucket, and from everywhere together, per fixed window
// (web/app.py PASSWORD_ATTEMPTS / PASSWORD_ATTEMPTS_TOTAL, which slide over an hour).
const PASSWORD_WINDOW_S = 3600;
const PASSWORD_ATTEMPTS = 10;
const PASSWORD_ATTEMPTS_TOTAL = 200;
const MIN_PASSWORD_CHARS = 8;
// Shown when the index isn't imported yet (src/propwash/fetch.py).
const FALLBACK_FIRMWARES = {
  betaflight: ["3.5.7", "4.0.6", "4.1.7", "4.2.11", "4.3.2", "4.4.3", "4.5.5", "2025.12.5", "2026.6.1", "2026.6.2"],
  inav: ["2.6.1", "3.0.2", "4.1.0", "5.1.0", "6.1.1", "7.1.2", "8.0.1", "9.1.0"],
  ardupilot: ["4.1.5", "4.1.6", "4.1.7", "4.2.2", "4.2.3", "4.2.4", "4.3.8", "4.4.0", "4.4.4", "4.5.7", "4.6.3", "4.7.1"],
};
const VERSION_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$/;
const BASE_HEADERS = { "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer" };

class ApiError extends Error {
  constructor(status, code, message, { headers = {}, ...extra } = {}) {
    super(message);
    Object.assign(this, { status, code, headers, extra });
  }
}

function json(data, status = 200, headers = {}) {
  return new Response(JSON.stringify(data), {
    status, headers: { "Content-Type": "application/json", "Cache-Control": "no-store", ...headers },
  });
}

function errorResponse(e) {
  return json({ error: { code: e.code, message: e.message, ...e.extra } }, e.status, e.headers);
}

function duration(seconds) {
  return seconds < 90 ? `${seconds} s` : `${Math.ceil(seconds / 60)} min`;
}

// ------------------------------------------------------------------ CORS

function allowedOrigins(env) {
  return (env.ALLOWED_ORIGINS || "").split(",").map((s) => s.trim()).filter(Boolean);
}

/** CORS headers for this request, or null when a browser sent it from another site. */
function cors(request, env) {
  const origin = request.headers.get("Origin");
  if (origin === null) return { Vary: "Origin" };  // not from a page (curl, scripts)
  if (!allowedOrigins(env).includes(origin)) return null;
  return { "Access-Control-Allow-Origin": origin, "Access-Control-Expose-Headers": "Retry-After, Request-Id, X-Propwash-Upstream",
    Vary: "Origin" };
}

function preflight(corsHeaders) {
  return new Response(null, {
    status: 204,
    headers: {
      ...corsHeaders,
      "Access-Control-Allow-Methods": "GET, POST",
      "Access-Control-Allow-Headers": "Content-Type, X-Propwash-Password, Anthropic-Beta",
      "Access-Control-Max-Age": "86400",
    },
  });
}

// ------------------------------------------------------------------ client address

/** web/app.py address_bucket: an IPv4 address as itself, IPv6 as its /64. */
function addressBucket(ip) {
  if (!ip) return "unknown";
  if (/^\d{1,3}(\.\d{1,3}){3}$/.test(ip)) return ip;
  const v6 = expandIPv6(ip);
  if (!v6) return ip;
  if (v6.slice(0, 5).every((g) => g === 0) && v6[5] === 0xffff) {  // ::ffff:192.0.2.1
    return [v6[6] >> 8, v6[6] & 255, v6[7] >> 8, v6[7] & 255].join(".");
  }
  return v6.slice(0, 4).map((g) => g.toString(16)).join(":") + "::/64";
}

function expandIPv6(ip) {
  let s = ip.replace(/%.*$/, "").toLowerCase();
  const m = /^(.*:)(\d{1,3}(?:\.\d{1,3}){3})$/.exec(s);  // trailing dotted quad
  if (m) {
    const q = m[2].split(".").map(Number);
    if (q.some((x) => x > 255)) return null;
    s = m[1] + ((q[0] << 8) | q[1]).toString(16) + ":" + ((q[2] << 8) | q[3]).toString(16);
  }
  const halves = s.split("::");
  if (halves.length > 2) return null;
  const part = (h) => (h ? h.split(":") : []);
  const head = part(halves[0]);
  const tail = halves.length === 2 ? part(halves[1]) : [];
  const fill = halves.length === 2 ? 8 - head.length - tail.length : 0;
  if (fill < 0 || (halves.length === 1 && head.length !== 8)) return null;
  const groups = [...head, ...Array(fill).fill("0"), ...tail];
  if (groups.length !== 8 || groups.some((g) => !/^[0-9a-f]{1,4}$/.test(g))) return null;
  return groups.map((g) => parseInt(g, 16));
}

function who(request) {
  return addressBucket(request.headers.get("CF-Connecting-IP") || "");
}

async function throttle(limiter, request, what) {
  if (!limiter) return;
  const { success } = await limiter.limit({ key: who(request) });
  if (!success) {
    throw new ApiError(429, "rate_limited", `Rate limit reached (${what}). Try again in ${duration(60)}.`,
      { headers: { "Retry-After": "60" }, retry_after: 60 });
  }
}

// ------------------------------------------------------------------ bodies

function requireJson(request) {
  const type = (request.headers.get("Content-Type") || "").split(";")[0].trim().toLowerCase();
  if (type !== "application/json") {
    throw new ApiError(415, "unsupported_media_type", "Send the body as JSON with Content-Type: application/json.");
  }
}

/** The body as bytes, refused past `limit` without reading the rest. */
async function readBody(request, limit) {
  const tooLarge = () => new ApiError(413, "too_large", `Request body is over ${limit >= 1048576 ? `${limit / 1048576} MB` : `${limit / 1024} KB`}.`);
  const length = request.headers.get("Content-Length");
  if (length && /^\d+$/.test(length) && Number(length) > limit) throw tooLarge();
  if (!request.body) return new Uint8Array(0);
  const reader = request.body.getReader();
  const parts = [];
  let total = 0;
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > limit) {
      await reader.cancel().catch(() => {});
      throw tooLarge();
    }
    parts.push(value);
  }
  const out = new Uint8Array(total);
  let at = 0;
  for (const p of parts) {
    out.set(p, at);
    at += p.byteLength;
  }
  return out;
}

function parseJsonBody(bytes) {
  try {
    return JSON.parse(new TextDecoder().decode(bytes));
  } catch {
    throw new ApiError(400, "invalid_json", "Request body must be JSON.");
  }
}

// ------------------------------------------------------------------ the host's password

async function digest(text) {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text)));
}

/** Constant-time comparison: both sides are hashed first, so lengths don't leak either. */
async function samePassword(given, expected) {
  const [a, b] = await Promise.all([digest(given), digest(expected)]);
  return crypto.subtle.timingSafeEqual(a, b);
}

/**
 * web/app.py check_password: X-Propwash-Password against PROPWASH_SERVER_KEY_PASSWORD. A
 * missing one costs nothing; a wrong one counts against the client's address and the total.
 * Once either is out of attempts, every password is refused unchecked (right ones too, or the
 * refusals would still tell a guesser when they hit). Counts live in D1 (pw_failures), so they
 * hold across Cloudflare locations; only wrong passwords are written.
 */
async function checkPassword(request, env) {
  const expected = env.PROPWASH_SERVER_KEY_PASSWORD || "";
  if (expected.length < MIN_PASSWORD_CHARS || !/^[ -~]+$/.test(expected)) {
    throw new ApiError(503, "server_misconfigured", "This service's password isn't set up (it needs at least " +
      `${MIN_PASSWORD_CHARS} printable ASCII characters). Tell the host.`);
  }
  const given = (request.headers.get("X-Propwash-Password") || "").trim();
  if (!given) {
    throw new ApiError(401, "password_required", "Chat on this server needs the host's password. Enter it in Settings.");
  }
  const bucket = who(request);
  const now = Math.floor(Date.now() / 1000);
  let rows;
  try {
    rows = (await env.DB.prepare("SELECT bucket, window_start, count FROM pw_failures WHERE bucket IN (?1, '*')")
      .bind(bucket).all()).results;
  } catch {
    throw new ApiError(503, "unavailable", "This service's database isn't reachable or isn't set up. Try again later.");
  }
  for (const r of rows) {
    const limit = r.bucket === "*" ? PASSWORD_ATTEMPTS_TOTAL : PASSWORD_ATTEMPTS;
    const left = r.window_start + PASSWORD_WINDOW_S - now;
    if (left > 0 && r.count >= limit) {
      const retry = Math.max(1, left);
      throw new ApiError(429, "too_many_attempts", r.bucket === "*"
        ? "Too many wrong passwords have been tried here lately, so the host's key is locked for everyone. " +
          `Try again in ${duration(retry)}.`
        : `Too many wrong passwords from your network. Try again in ${duration(retry)}.`,
      { headers: { "Retry-After": String(retry) }, retry_after: retry });
    }
  }
  if (!(await samePassword(given, expected))) {
    const bump = env.DB.prepare(
      "INSERT INTO pw_failures (bucket, window_start, count) VALUES (?1, ?2, 1) ON CONFLICT (bucket) DO UPDATE SET " +
      "count = CASE WHEN ?2 - window_start >= ?3 THEN 1 ELSE count + 1 END, " +
      "window_start = CASE WHEN ?2 - window_start >= ?3 THEN ?2 ELSE window_start END");
    await env.DB.batch([
      bump.bind(bucket, now, PASSWORD_WINDOW_S),
      bump.bind("*", now, PASSWORD_WINDOW_S),
      env.DB.prepare("DELETE FROM pw_failures WHERE window_start < ?1 AND bucket != '*'").bind(now - 2 * PASSWORD_WINDOW_S),
    ]).catch(() => {});
    throw new ApiError(401, "bad_password", "That isn't the host's password. Check it in Settings.");
  }
}

// ------------------------------------------------------------------ routes

async function health(env) {
  const info = await getInfo(env);
  const c = info?.counts || {};
  return json({ ok: true, index_ready: indexReady(info), settings: c.settings || 0, boards: c.boards || 0,
    chunks: c.chunks || 0, version: info?.version || "unknown", hosted: true });
}

async function config(env) {
  const info = await getInfo(env);
  const known = info?.firmwares || {};
  return json({
    key_mode: "server",
    server_key: Boolean(env.ANTHROPIC_API_KEY),
    models: MODELS,
    default_model: DEFAULT_MODEL,
    web_search: true,
    transcripts: false,
    max_upload_mb: 64,
    access_token_required: false,
    server_key_password_required: true,
    firmwares: Object.fromEntries(FIRMWARES.map((fw) => [fw, known[fw]?.length ? known[fw] : FALLBACK_FIRMWARES[fw]])),
    hosted: true,
    tool_password_required: toolsNeedPassword(env),
  });
}

function toolsNeedPassword(env) {
  return /^(1|true|yes|on)$/i.test(env.TOOLS_REQUIRE_PASSWORD || "");
}

function validateMessages(body, betas) {
  if (!body || typeof body !== "object" || Array.isArray(body)) {
    throw new ApiError(400, "invalid_request", "The body must be a Messages API request object.");
  }
  for (const k of Object.keys(body)) {
    if (!ALLOWED_FIELDS.has(k)) throw new ApiError(400, "invalid_request", `${k} isn't relayed by this service.`);
  }
  if (body.stream !== true) {
    throw new ApiError(400, "invalid_request", "stream must be true: this service only relays streamed responses.");
  }
  if (typeof body.model !== "string" || !MODELS.includes(body.model)) {
    const model = typeof body.model === "string" ? body.model.slice(0, 64) : "That model";
    throw new ApiError(400, "model_not_allowed", `${model} isn't offered here; choose one of ${MODELS.join(", ")}.`);
  }
  if (!Number.isInteger(body.max_tokens) || body.max_tokens < 1 || body.max_tokens > MAX_TOKENS) {
    throw new ApiError(400, "invalid_request", `max_tokens must be an integer from 1 to ${MAX_TOKENS}.`);
  }
  if (!Array.isArray(body.messages)) throw new ApiError(400, "invalid_request", "messages must be a list.");
  if (body.tools !== undefined) {
    if (!Array.isArray(body.tools)) throw new ApiError(400, "invalid_request", "tools must be a list.");
    for (const t of body.tools) {
      if (!t || typeof t !== "object") throw new ApiError(400, "invalid_request", "Each tool must be an object.");
      if (t.type !== undefined && !ALLOWED_TOOL_TYPES.has(t.type)) {
        throw new ApiError(400, "invalid_request", `Tool type ${String(t.type).slice(0, 64)} isn't relayed by this service.`);
      }
    }
  }
  if (body.fallbacks !== undefined && body.fallbacks !== "default") {
    const ok = Array.isArray(body.fallbacks) && body.fallbacks.every((f) => f && ALLOWED_FALLBACK_MODELS.has(f.model));
    if (!ok) throw new ApiError(400, "invalid_request", `fallbacks must be "default" or name only ${[...ALLOWED_FALLBACK_MODELS].join(", ")}.`);
  }
  for (const b of betas) {
    if (!ALLOWED_BETAS.has(b)) {
      throw new ApiError(400, "invalid_request", `The beta ${b.slice(0, 80)} isn't relayed by this service; allowed: ` +
        `${[...ALLOWED_BETAS].join(", ")}.`);
    }
  }
}

async function messages(request, env, corsHeaders) {
  if (!env.ANTHROPIC_API_KEY) {
    throw new ApiError(503, "server_key_missing", "This service has no Anthropic API key configured. Tell the host.");
  }
  requireJson(request);
  const length = request.headers.get("Content-Length");
  if (length && /^\d+$/.test(length) && Number(length) > MAX_MESSAGES_BODY) {
    throw new ApiError(413, "too_large", `Request body is over ${MAX_MESSAGES_BODY / 1048576} MB.`);
  }
  await checkPassword(request, env);
  if (!indexReady(await getInfo(env))) {
    throw new ApiError(503, "index_missing", "The knowledge index isn't loaded on this server yet, so chat is " +
      "unavailable. Log and diff analysis still work.");
  }
  await throttle(env.MESSAGES_LIMITER, request, "model requests per minute per person on this server's key");
  const bytes = await readBody(request, MAX_MESSAGES_BODY);
  const betas = (request.headers.get("Anthropic-Beta") || "").split(",").map((s) => s.trim()).filter(Boolean);
  validateMessages(parseJsonBody(bytes), betas);

  const headers = { "Content-Type": "application/json", "x-api-key": env.ANTHROPIC_API_KEY,
    "anthropic-version": ANTHROPIC_VERSION };
  if (betas.length) headers["anthropic-beta"] = [...new Set(betas)].join(",");
  const base = (env.ANTHROPIC_BASE_URL || "https://api.anthropic.com").replace(/\/+$/, "");
  let upstream;
  try {
    upstream = await fetch(`${base}/v1/messages`, { method: "POST", headers, body: bytes });
  } catch {
    throw new ApiError(502, "connection_error", "Couldn't reach the Anthropic API. Try again.");
  }
  // X-Propwash-Upstream marks a response (and error body) that is Anthropic's, not this service's
  const out = new Headers({ ...BASE_HEADERS, ...corsHeaders, "Cache-Control": "no-store", "X-Propwash-Upstream": "anthropic" });
  out.set("Content-Type", upstream.headers.get("Content-Type") || "application/octet-stream");
  for (const h of ["Retry-After", "Request-Id"]) {
    const v = upstream.headers.get(h);
    if (v) out.set(h, v);
  }
  return new Response(upstream.body, { status: upstream.status, headers: out });
}

async function tool(request, env) {
  requireJson(request);
  if (toolsNeedPassword(env)) await checkPassword(request, env);
  await throttle(env.TOOL_LIMITER, request, "knowledge lookups per minute per person");
  const body = parseJsonBody(await readBody(request, MAX_TOOL_BODY));
  if (!body || typeof body !== "object" || Array.isArray(body) || typeof body.name !== "string") {
    throw new ApiError(400, "invalid_request", 'Send {"name": <tool name>, "input": {...}}.');
  }
  if (!isTool(body.name)) {
    throw new ApiError(400, "unknown_tool", `There is no tool ${JSON.stringify(body.name.slice(0, 64))} here; ` +
      `the tools are ${TOOL_NAMES.join(", ")}.`);
  }
  return json(await runTool(env, body.name, body.input));
}

function base64ToBytes(b64) {
  if (typeof Uint8Array.fromBase64 === "function") return Uint8Array.fromBase64(b64);
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

async function params(request, env, url) {
  await throttle(env.PARAMS_LIMITER, request, "settings downloads per minute per person");
  const fw = url.searchParams.get("firmware") || "";
  const version = (url.searchParams.get("version") || "").trim().replace(/^[vV]+/, "");
  if (!FIRMWARES.includes(fw)) throw new ApiError(400, "invalid_request", `firmware must be one of ${FIRMWARES.join(", ")}.`);
  if (!VERSION_PATTERN.test(version) || version.includes("..")) {
    throw new ApiError(400, "invalid_request", "version must be a firmware version such as 4.5.5 (see /api/params/versions).");
  }
  const info = await getInfo(env);
  const known = info?.firmwares?.[fw] || [];
  let v = known.includes(version) ? version : null;
  if (!v) {
    const matches = known.filter((k) => k.startsWith(version + ".")).sort(compareVersions);
    v = matches.length ? matches[matches.length - 1] : null;
  }
  if (!v) throw new ApiError(404, "not_found", `No ${fw} ${version} settings here; see /api/params/versions.`);
  const etag = `"${info.exported_at}/${fw}/${v}"`;
  const cache = { "Cache-Control": "public, max-age=3600", ETag: etag };
  if ((request.headers.get("If-None-Match") || "").split(",").map((s) => s.trim()).includes(etag)) {
    return new Response(null, { status: 304, headers: cache });
  }
  const { results } = await env.DB.prepare("SELECT data FROM pw_params_json WHERE firmware = ?1 AND version = ?2 ORDER BY part")
    .bind(fw, v).all();
  if (!results.length) throw new ApiError(404, "not_found", `No ${fw} ${v} settings here; see /api/params/versions.`);
  const gz = base64ToBytes(results.map((r) => r.data).join(""));
  const headers = { "Content-Type": "application/json", ...cache };
  // Cloudflare rewrites Accept-Encoding on the way in and keeps the client's own value here
  const accepts = request.cf?.clientAcceptEncoding ?? request.headers.get("Accept-Encoding") ?? "";
  if (/\bgzip\b/i.test(accepts)) {
    return new Response(gz, { headers: { ...headers, "Content-Encoding": "gzip" }, encodeBody: "manual" });
  }
  return new Response(new Blob([gz]).stream().pipeThrough(new DecompressionStream("gzip")), { headers });
}

async function paramVersions(env) {
  const info = await getInfo(env);
  const known = info?.firmwares || {};
  return json(Object.fromEntries(FIRMWARES.map((fw) => [fw, [...(known[fw] || [])].sort(compareVersions)])), 200,
    { "Cache-Control": "public, max-age=300" });
}

const ROUTES = {
  "/api/health": { GET: (req, env) => health(env) },
  "/api/config": { GET: (req, env) => config(env) },
  "/api/messages": { POST: (req, env, url, c) => messages(req, env, c) },
  "/api/tool": { POST: (req, env) => tool(req, env) },
  "/api/params": { GET: (req, env, url) => params(req, env, url) },
  "/api/params/versions": { GET: (req, env) => paramVersions(env) },
};

async function handle(request, env, corsHeaders) {
  const url = new URL(request.url);
  const route = ROUTES[url.pathname.replace(/\/+$/, "") || "/"];
  if (request.method === "OPTIONS") {
    if (!route) throw new ApiError(404, "not_found", "Not found.");
    return preflight(corsHeaders);
  }
  if (!route) throw new ApiError(404, "not_found", "Not found.");
  const run = route[request.method] || (request.method === "HEAD" ? route.GET : null);
  if (!run) {
    throw new ApiError(405, "method_not_allowed", "Method Not Allowed",
      { headers: { Allow: Object.keys(route).join(", ") } });
  }
  return run(request, env, url, corsHeaders);
}

export default {
  async fetch(request, env) {
    const corsHeaders = cors(request, env);
    let response;
    if (corsHeaders === null) {
      response = errorResponse(new ApiError(403, "cross_site", "This API only accepts requests from its own pages."));
    } else {
      try {
        response = await handle(request, env, corsHeaders);
      } catch (e) {
        if (!(e instanceof ApiError)) console.error(`unhandled ${e?.name}: ${e?.message}`);
        response = errorResponse(e instanceof ApiError ? e : new ApiError(500, "internal", "Something went wrong on the server."));
      }
    }
    // the upstream response's headers are immutable; everything else gets CORS + basics here
    if (response.headers.get("X-Propwash-Upstream")) return response;
    const headers = new Headers(response.headers);
    for (const [k, v] of Object.entries({ ...BASE_HEADERS, ...(corsHeaders || { Vary: "Origin" }) })) headers.set(k, v);
    return new Response(response.body, { status: response.status, statusText: response.statusText, headers,
      encodeBody: headers.get("Content-Encoding") ? "manual" : "automatic" });
  },
};
