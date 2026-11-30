#!/usr/bin/env node
/**
 * Stand-in for the propwash backend, for working on the browser UI without Python, an
 * API key or a built index:
 *
 *   node tests/js/stub_server.mjs --port 8766 [--key-mode server|byok|both] [--token SECRET] [--password SECRET] [--no-index] [--fast]
 *
 * --password is PROPWASH_SERVER_KEY_PASSWORD: chats on the "server key" need it in
 * X-Propwash-Password, with the backend's error codes (one miss counter for everyone).
 *
 * Serves src/propwash/web/static/ the way the real app does (index at /, files under
 * /static/) with a strict CSP, so a CSP violation shows up in the browser console here
 * too. /api/chat plays a canned SSE stream that uses every event type in
 * docs/web-design.md, written in small slices so events and multi-byte UTF-8 characters
 * arrive split across network reads.
 *
 * Words in the chat message switch scenarios: "error" (error event mid-answer), "badkey"
 * (authentication error event), "ratelimit" (HTTP 429), "drop" (connection closes without
 * `done`), "cut" (max_tokens notice), "slow" (long delays, for trying Stop).
 */

import { createServer } from "node:http";
import { randomBytes } from "node:crypto";
import { readFile, stat } from "node:fs/promises";
import { extname, join, normalize, sep } from "node:path";
import { fileURLToPath } from "node:url";
import zlib from "node:zlib";

const STATIC = fileURLToPath(new URL("../../src/propwash/web/static/", import.meta.url));

function parseArgs(argv) {
  const o = { port: 8766, host: "127.0.0.1", keyMode: "server", token: null, password: null, index: true, fast: false };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--port") o.port = Number(argv[++i]);
    else if (a === "--host") o.host = argv[++i];
    else if (a === "--key-mode") o.keyMode = argv[++i];
    else if (a === "--token") o.token = argv[++i];
    else if (a === "--password") o.password = argv[++i];
    else if (a === "--no-index") o.index = false;
    else if (a === "--fast") o.fast = true;  // near-zero delays, for the automated tests
    else if (a === "--help" || a === "-h") {
      console.log("usage: node tests/js/stub_server.mjs [--port 8766] [--host 127.0.0.1] [--key-mode server|byok|both] [--token SECRET] [--password SECRET] [--no-index] [--fast]");
      process.exit(0);
    }
  }
  if (!["server", "byok", "both"].includes(o.keyMode)) throw new Error(`bad --key-mode ${o.keyMode}`);
  return o;
}

const opts = parseArgs(process.argv.slice(2));

// Same policy as src/propwash/web/app.py (CSP), so a violation shows up here first.
const CSP = "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; " +
  "frame-ancestors 'none'; base-uri 'none'; form-action 'self'";
const PLOT_ROUTE = /^\/api\/files\/([0-9a-f]{32})\/plots\/([A-Za-z0-9_.-]+\.png)$/;

const TYPES = {
  ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png", ".json": "application/json",
  ".md": "text/markdown; charset=utf-8", ".txt": "text/plain; charset=utf-8",
};

const CONFIG = {
  key_mode: opts.keyMode,
  server_key: opts.keyMode !== "byok",
  models: ["claude-opus-5", "claude-sonnet-5"],
  default_model: "claude-opus-5",
  web_search: true,
  transcripts: false,
  max_upload_mb: 64,
  access_token_required: !!opts.token,
  server_key_password_required: !!opts.password && opts.keyMode !== "byok",
  firmwares: {
    betaflight: ["4.3", "4.4", "4.5", "2025.12", "2026.6"],
    inav: ["6.1", "7.1", "8.0", "9.0"],
    ardupilot: ["4.6", "4.7"],
  },
};

const HEALTH = { ok: true, index_ready: opts.index, settings: opts.index ? 48210 : 0, boards: opts.index ? 1204 : 0, chunks: opts.index ? 91550 : 0, version: "0.1.0-stub" };

const uploads = new Map();  // file_id -> {name, kind, size}
let passwordMisses = 0;
const sleep = (ms) => new Promise((r) => setTimeout(r, opts.fast ? Math.min(ms, 1) : ms));

// ------------------------------------------------------------------ helpers

function send(res, status, body, headers = {}) {
  const data = typeof body === "string" || Buffer.isBuffer(body) ? body : JSON.stringify(body);
  res.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store", ...headers });
  res.end(data);
}

function apiError(res, status, code, message, headers) {
  send(res, status, { error: { code, message } }, headers);
}

async function readBody(req, limit = 70 * 1024 * 1024) {
  const chunks = [];
  let n = 0;
  for await (const c of req) {
    n += c.length;
    if (n > limit) throw Object.assign(new Error("too large"), { status: 413 });
    chunks.push(c);
  }
  return Buffer.concat(chunks);
}

function securityHeaders(res) {
  res.setHeader("Content-Security-Policy", CSP);
  res.setHeader("X-Content-Type-Options", "nosniff");
  res.setHeader("Referrer-Policy", "no-referrer");
  res.setHeader("X-Frame-Options", "DENY");
}

// ------------------------------------------------------------------ plots (tiny PNG encoder)

const CRC_TABLE = Array.from({ length: 256 }, (_, n) => {
  let c = n;
  for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
  return c >>> 0;
});
function crc32(buf) {
  if (zlib.crc32) return zlib.crc32(buf);
  let c = 0xffffffff;
  for (const b of buf) c = CRC_TABLE[(c ^ b) & 0xff] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}
function chunk(type, data) {
  const len = Buffer.alloc(4);
  len.writeUInt32BE(data.length);
  const td = Buffer.concat([Buffer.from(type, "ascii"), data]);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(td) >>> 0);
  return Buffer.concat([len, td, crc]);
}

/** A matplotlib-looking spectrum: white field, grid, one or two traces. */
function plotPng(name) {
  const W = 640, H = 260, L = 44, B = 226, T = 14, R = 626;
  const px = Buffer.alloc(W * H * 3, 255);
  const set = (x, y, [r, g, b]) => {
    if (x < 0 || y < 0 || x >= W || y >= H) return;
    const i = (y * W + x) * 3;
    px[i] = r; px[i + 1] = g; px[i + 2] = b;
  };
  for (let x = L; x <= R; x += 58) for (let y = T; y <= B; y++) set(x, y, [230, 230, 230]);
  for (let y = T; y <= B; y += 42) for (let x = L; x <= R; x++) set(x, y, [230, 230, 230]);
  for (let x = L; x <= R; x++) set(x, B, [60, 60, 60]);
  for (let y = T; y <= B; y++) set(L, y, [60, 60, 60]);
  let seed = [...name].reduce((a, c) => (a * 31 + c.charCodeAt(0)) >>> 0, 7);
  const rnd = () => ((seed = (seed * 1664525 + 1013904223) >>> 0) / 2 ** 32);
  const traces = [[31, 119, 180], [255, 127, 14]];
  for (const [t, color] of traces.entries()) {
    const peak1 = 0.25 + rnd() * 0.3, peak2 = 0.6 + rnd() * 0.25;
    let prev = null;
    for (let x = L + 1; x <= R; x++) {
      const f = (x - L) / (R - L);
      const v = 0.85 * Math.exp(-3.2 * f) + 0.55 * Math.exp(-((f - peak1) ** 2) / 0.0009) +
        0.3 * Math.exp(-((f - peak2) ** 2) / 0.002) + 0.06 * rnd() - t * 0.12;
      const y = Math.round(B - 8 - Math.max(0, Math.min(1, v)) * (B - T - 16));
      const from = prev ?? y;
      for (let yy = Math.min(from, y); yy <= Math.max(from, y); yy++) { set(x, yy, color); set(x, yy + 1, color); }
      prev = y;
    }
  }
  const raw = Buffer.alloc((W * 3 + 1) * H);
  for (let y = 0; y < H; y++) {
    raw[y * (W * 3 + 1)] = 0;
    px.copy(raw, y * (W * 3 + 1) + 1, y * W * 3, (y + 1) * W * 3);
  }
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(W, 0);
  ihdr.writeUInt32BE(H, 4);
  ihdr[8] = 8; ihdr[9] = 2; ihdr[10] = 0; ihdr[11] = 0; ihdr[12] = 0;
  return Buffer.concat([Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]), chunk("IHDR", ihdr),
    chunk("IDAT", zlib.deflateSync(raw)), chunk("IEND", Buffer.alloc(0))]);
}

// ------------------------------------------------------------------ uploads

function sniffKind(name, content) {
  if (content.includes(Buffer.from("H Product:"))) return "blackbox";
  if (content[0] === 0xa3 && content[1] === 0x95) return "ardupilot";
  const head = content.subarray(0, 64 * 1024).toString("latin1");
  if (/# version|^set |^diff/m.test(head)) return "cli";
  const ext = extname(name).toLowerCase();
  if (ext === ".bbl" || ext === ".bfl") return "blackbox";  // lenient for hand-made test files
  if (ext === ".bin") return "ardupilot";
  return "unknown";
}

function parseMultipart(req, body) {
  const m = /boundary=(?:"([^"]+)"|([^;]+))/i.exec(req.headers["content-type"] || "");
  if (!m) return null;
  const boundary = Buffer.from(`--${m[1] || m[2]}`);
  const start = body.indexOf(boundary);
  const headEnd = body.indexOf(Buffer.from("\r\n\r\n"), start);
  if (start < 0 || headEnd < 0) return null;
  const head = body.subarray(start, headEnd).toString("utf8");
  const end = body.indexOf(Buffer.concat([Buffer.from("\r\n"), boundary]), headEnd);
  const content = body.subarray(headEnd + 4, end < 0 ? body.length : end);
  const filename = /filename="([^"]*)"/i.exec(head)?.[1] ?? "upload";
  return { filename, content };
}

async function handleUpload(req, res) {
  const body = await readBody(req, CONFIG.max_upload_mb * 1024 * 1024 + 65536);
  const part = parseMultipart(req, body);
  if (!part) return apiError(res, 400, "bad_upload", "Expected multipart/form-data with a 'file' field.");
  const name = part.filename.replace(/[^A-Za-z0-9._-]+/g, "_").replace(/^\.+/, "").slice(0, 120) || "upload";
  const kind = sniffKind(name, part.content);
  const file_id = randomBytes(16).toString("hex");
  const out = { file_id, name, size: part.content.length, kind };
  if (kind === "blackbox") {
    const n = part.content.toString("latin1").split("H Product:").length - 1;
    const count = n > 1 ? n : 3;  // fake a multi-log file so the log picker shows
    out.logs = Array.from({ length: count }, (_, i) => ({
      index: i + 1, size_bytes: 400_000 + i * 350_000, duration_s: 35 + i * 61.5, frames: 70_000 + i * 90_000,
      firmware: "Betaflight 4.5.1 (77d01ba3b) STM32F7X2", craft: "stub5", start: null,
    }));
  }
  uploads.set(file_id, out);
  await sleep(300);
  send(res, 200, out);
}

// ------------------------------------------------------------------ canned analyzer output

function plotsFor(fileId, names) {
  return names.map((n) => `/api/files/${fileId}/plots/${n}.png`);
}

function blackboxResult(file, logIndex) {
  const idx = logIndex || file.logs?.length || 1;
  return {
    file: file.name, log_index: idx, logs_in_file: file.logs?.length ?? 1,
    metadata: {
      firmware: "Betaflight 4.5.1 (77d01ba3b) STM32F7X2", firmware_name: "Betaflight", firmware_version: "4.5.1",
      board: "SPBE SPEEDYBEEF7V3", craft_name: "stub5", log_start: "2026-09-12T16:40:11.000+00:00",
      gyro_rate_hz: 8000, pid_rate_hz: 8000, log_rate_hz: 1600, log_rate_ratio_of_pid: 0.2,
      duration_s: 158.4, in_flight_s: 141.2, frames: 253440, throttle_pct_in_flight: { mean: 38.4, p50: 34.0, p95: 71.2 },
    },
    findings: [
      { severity: "error", area: "motors", message: "Motor 3 averages 14% more output than the others in hover: a bent prop, damaged bearing or the CG sits toward it.", evidence: { motor_mean_pct: [41.2, 40.8, 47.1, 41.5] } },
      { severity: "warn", area: "noise", message: "Gyro noise peak at 212 Hz that doesn't track throttle: a frame resonance, not motor noise.", evidence: { peak_hz: 212, prominence_db: 14.3 }, interpretation: "Frame resonances stay put as throttle changes; motor noise moves with RPM. Check arm screws and the stack's soft mounts first." },
      { severity: "warn", area: "propwash", message: "Roll/pitch oscillation after throttle chops (3 events over 25 deg/s).", evidence: { events: 3, worst_deg_s: 38.5 } },
      { severity: "info", area: "logging", message: "Logging at 1.6 kHz is enough for noise analysis up to 800 Hz." },
      { severity: "info", area: "filters", message: "RPM filter on with 3 harmonics; dynamic notch count 1." },
    ],
    notes: file.logs?.length > 1 && !logIndex ? [`file has ${file.logs.length} logs; analysed the largest (#${idx}). Pass log_index to pick another.`] : [],
    plots: plotsFor(file.file_id, [`gyro_spectrum_log${idx}`, `noise_vs_throttle_log${idx}`, `step_response_log${idx}`]),
  };
}

function ardupilotResult(file) {
  return {
    file: file.name, size_bytes: file.size, message_types: 112, messages: 1_482_211,
    headline: "ArduCopter V4.6.2 QUAD/X on MatekH743, 7.4 min flying (2 flight(s)); 1 critical, 2 warning, 2 info findings",
    findings: [
      { severity: "critical", area: "vibration", message: "VibeZ peaks at 48 m/s/s in flight, above the 30 m/s/s the wiki calls bad.", evidence: { vibe_z_max: 48.2, clip_count: 17 }, basis: "wiki", ref: "https://ardupilot.org/copter/docs/common-measuring-vibration.html" },
      { severity: "warning", area: "notch", message: "Harmonic notch is off but gyro noise shows a clear peak at 118 Hz.", evidence: { peak_hz: 118 }, basis: "wiki", ref: "https://ardupilot.org/copter/docs/common-imu-notch-filtering.html" },
      { severity: "warning", area: "ekf", message: "EKF lane switch at 312 s.", evidence: { t_s: 312.4 }, basis: "source", ref: "ardupilot:libraries/AP_NavEKF3/AP_NavEKF3.cpp" },
      { severity: "info", area: "power", message: "Battery sag 1.9 V under full throttle.", evidence: {}, basis: "heuristic", ref: null },
      { severity: "ok", area: "gps", message: "GPS: 18-21 satellites, HDOP 0.6-0.8.", evidence: {}, basis: "heuristic", ref: null },
    ],
    plots: plotsFor(file.file_id, ["vibe", "gyro_fft", "battery"]),
  };
}

function cliResult(text) {
  const bad = !/# version|Betaflight|INAV/i.test(text || "# version");
  if (bad) return { error: "No firmware version found. Paste the whole `diff all` including the '# version' header, or pass version explicitly." };
  return {
    firmware: "betaflight", declared_version: "4.5.1", validated_against: "4.5", board: "SPEEDYBEEF405V4",
    manufacturer_id: "SPBE", build: "Nov  1 2024 / 12:00:00 (abcdef0) MSP API: 1.46", dump_type: "diff",
    active_profiles: { pid_profile: 0, rate_profile: 0 }, changed_settings: 47,
    serial_ports: [{ port: "USB VCP", id: "20", functions: ["MSP"] }, { port: "UART2", id: "1", functions: ["SERIAL_RX"] }, { port: "UART4", id: "3", functions: ["VTX_MSP", "MSP"] }],
    modes: [{ mode: "ARM", switch: "AUX1 (ch5)", range: [1700, 2100] }, { mode: "ANGLE", switch: "AUX2 (ch6)", range: [1300, 1700] }],
    features_changed: { TELEMETRY: true },
    key_settings: { motor_pwm_protocol: "DSHOT600", dshot_bidir: "ON", rpm_filter_harmonics: "3 (default)", dyn_notch_count: "1", gyro_lpf1_static_hz: "0", simplified_master_multiplier: "110", failsafe_procedure: "DROP (default)" },
    findings: [
      { severity: "error", area: "settings", message: "1 setting(s) don't exist in betaflight 4.5; the FC will reject these lines (usually a preset or diff from a different version).", evidence: ["dyn_lpf_gyro_min_hz"] },
      { severity: "warn", area: "failsafe", message: "Failsafe stage 2 is DROP: the quad falls if the link is lost for longer than failsafe_delay." },
      { severity: "info", area: "filters", message: "Gyro LPF1 is off; with RPM filtering and 1 dynamic notch this is common on clean 5-inch builds." },
    ],
    unknown_settings: [{ setting: "dyn_lpf_gyro_min_hz", scope: "master", did_you_mean: ["gyro_lpf1_dyn_min_hz"] }],
    invalid_values: [],
    other_commands: { resource: 2 },
    note: "Defaults come from the settings table for the validated version; a diff omits anything left at default, so 'effective' values assume untouched = default.",
  };
}

// Error shapes follow src/propwash/web/app.py: an analyzer's {"error"} becomes HTTP 422
// analysis_failed (with the file's `logs` when there are some).
async function handleAnalyze(req, res) {
  const body = JSON.parse((await readBody(req)).toString("utf8") || "{}");
  if (!body.file_id === !body.text) return apiError(res, 400, "invalid_request", "Send either file_id or text.");
  const file = body.file_id ? uploads.get(body.file_id) : null;
  if (body.file_id && !file) return apiError(res, 404, "not_found", "No such upload (uploads expire).");
  const kind = file ? file.kind : "cli";
  if (kind === "cli" && !opts.index) {
    return apiError(res, 503, "index_missing", "CLI analysis needs the knowledge index, which isn't built on this server yet (`propwash setup`).");
  }
  if (kind === "cli") {
    await sleep(700);
    const r = cliResult(body.text ?? "# version");
    return r.error ? apiError(res, 422, "analysis_failed", r.error) : send(res, 200, r);
  }
  if (kind === "blackbox") {
    await sleep(2600);
    if (body.log_index && body.log_index > (file.logs?.length ?? 1)) {
      return send(res, 422, { error: { code: "analysis_failed", message: `log_index ${body.log_index} out of range: file has ${file.logs.length} log(s), numbered from 1`, logs: file.logs } });
    }
    return send(res, 200, blackboxResult({ ...file, file_id: body.file_id }, body.log_index));
  }
  if (kind === "ardupilot") {
    await sleep(1800);
    return send(res, 200, ardupilotResult({ ...file, file_id: body.file_id }));
  }
  return apiError(res, 422, "unsupported_file", "This file isn't a blackbox log, ArduPilot log or CLI dump.");
}

// ------------------------------------------------------------------ chat (SSE)

function sseFrame(type, data) {
  return Buffer.from(`event: ${type}\ndata: ${JSON.stringify(data)}\n\n`, "utf8");
}

/** Write one frame in random 1-40 byte slices with tiny gaps, so reads split anywhere. */
async function writeSliced(res, buf) {
  for (let i = 0; i < buf.length;) {
    const n = 1 + Math.floor(Math.random() * 40);
    res.write(buf.subarray(i, i + n));
    i += n;
    if (Math.random() < 0.3) await sleep(1);
  }
}

const ANSWER = (ctx) => `## What the dynamic notch does in 4.5

With RPM filtering on, \`dyn_notch_count = 3\` is the 4.5 default (range 0..5). Each notch tracks one peak between \`dyn_notch_min_hz\` and \`dyn_notch_max_hz\`, so with bidirectional DShot working you rarely need all three.

| Setting | 4.4 | 4.5 |
|:--|--:|--:|
| dyn_notch_count | 3 | 3 |
| dyn_notch_q | 300 | 500 |
| dyn_notch_min_hz | 100 | 100 |

Your log shows a frame resonance at 212 Hz ±3 Hz that doesn't move with throttle, roughly 90° out of phase with the motor noise. Filter delay stays under 1.2 ms (every 100 µs counts for propwash), so:

1. Check the arm screws and the stack's soft mounts first.
2. Then drop to two notches and raise Q:

\`\`\`
set dyn_notch_count = 2
set dyn_notch_q = 500
save
\`\`\`

Sanitizer check, which should show as plain text: <img src=x onerror=alert(1)> <script>alert(1)</script> and a [bad link](javascript:alert(1)).

See the [Betaflight 4.5 release notes](https://betaflight.com/docs/wiki/release/Betaflight-4-5-Release-Notes) for why the Q default changed.

_Stub: received ${ctx.history} history message(s), attachments: ${ctx.attachments}, context ${ctx.context}, model ${ctx.model}._
`;

function textDeltas(text) {
  const out = [];
  for (let i = 0; i < text.length;) {
    const n = 2 + Math.floor(Math.random() * 10);
    out.push(text.slice(i, i + n));
    i += n;
  }
  return out;
}

async function handleChat(req, res) {
  const body = JSON.parse((await readBody(req)).toString("utf8") || "{}");
  const message = String(body.message || "");
  if (body.model && !CONFIG.models.includes(body.model)) {
    return apiError(res, 400, "model_not_allowed", `${body.model} isn't offered here; choose one of ${CONFIG.models.join(", ")}.`);
  }
  if (!opts.index) {
    return apiError(res, 503, "index_missing", "The knowledge index isn't built on this server yet, so chat is unavailable. " +
      "The operator needs to run `propwash setup`. Log and diff analysis (Analyze) still work.");
  }
  const userKey = opts.keyMode !== "server" && !!req.headers["x-anthropic-key"];
  if (opts.keyMode === "byok" && !userKey) {
    return apiError(res, 401, "api_key_required", "This server doesn't provide a model key. Add your Anthropic API key in Settings.");
  }
  // As pick_key/check_password in src/propwash/web/app.py resolve it.
  if (CONFIG.server_key_password_required && !userKey) {
    const given = String(req.headers["x-propwash-password"] || "").trim();
    if (!given && opts.keyMode === "both") return apiError(res, 401, "key_or_password_required", "Add your own Anthropic API key, or enter the host's password, in Settings.");
    if (!given) return apiError(res, 401, "password_required", "Chat on this server needs the host's password. Enter it in Settings.");
    if (passwordMisses >= 10) {
      return send(res, 429, { error: { code: "too_many_attempts", message: "Too many wrong passwords from your network. Try again in 60 min.", retry_after: 3600 } },
        { "Retry-After": "3600" });
    }
    if (given !== opts.password) {
      passwordMisses++;
      return apiError(res, 401, "bad_password", "That isn't the host's password. Check it in Settings.");
    }
  }
  // Limits as src/propwash/web/app.py enforces them (ChatRequest, _attachment).
  if ((body.attachments || []).length > 10) {
    return apiError(res, 400, "invalid_request", `attachments: List should have at most 10 items after validation, not ${body.attachments.length}`);
  }
  for (const a of body.attachments || []) {
    const logs = uploads.get(a.file_id)?.logs;
    if (a.log_index && logs && a.log_index > logs.length) {
      return apiError(res, 400, "invalid_log_index", `${a.name} holds ${logs.length} log(s), so there is no log ${a.log_index}.`);
    }
  }
  if (!message.trim() && !(body.attachments || []).length) return apiError(res, 400, "empty_message", "Type a message or attach something.");
  if (/ratelimit/i.test(message)) {
    return send(res, 429, { error: { code: "rate_limited", message: "Rate limit reached (20/hour messages per person on this server's key). Try again in 2 min.", retry_after: 120 } },
      { "Retry-After": "120" });
  }
  res.writeHead(200, { "Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-store", "X-Accel-Buffering": "no" });
  res.socket?.setNoDelay(true);
  let closed = false;
  res.on("close", () => { closed = true; });  // not req's: that fires once the body is read
  const slow = /slow/i.test(message) ? 6 : 1;
  const emit = async (type, data, delay = 30) => {
    if (closed) return false;
    await sleep(delay * slow);
    if (closed) return false;
    await writeSliced(res, sseFrame(type, data));
    return true;
  };

  const attachments = Array.isArray(body.attachments) ? body.attachments : [];
  const bb = attachments.find((a) => a.kind === "blackbox" && a.file_id);
  const plotId = bb?.file_id ?? "0f".repeat(16);
  const ctx = {
    history: Array.isArray(body.history) ? body.history.length : 0,
    attachments: attachments.map((a) => `${a.name}${a.log_index ? ` (log ${a.log_index})` : ""}`).join(", ") || "none",
    context: body.context?.firmware ? `${body.context.firmware} ${body.context.version ?? ""}`.trim() : "none",
    model: body.model || CONFIG.default_model,
  };

  res.write(": stub stream\n\n");
  await emit("start", { model: ctx.model }, 120);
  for (const t of ["**Checking the dynamic notch defaults**\n\n", "The pilot is on Betaflight 4.5. ", "I should look up dyn_notch_count ",
    "for that version instead of recalling it, then check the log for a resonance."]) await emit("thinking", { text: t }, 90);

  await emit("tool_start", { id: "toolu_01", name: "setting", input: { name: "dyn_notch_count", firmware: "betaflight", version: "4.5" }, server: false }, 60);
  await emit("tool_end", { id: "toolu_01", name: "setting", ok: true, summary: "Betaflight 4.5.5: dyn_notch_count = 3 (0..5)", plots: [] }, 450);
  await emit("source", { title: "Betaflight 4.5 release notes", url: "https://betaflight.com/docs/wiki/release/Betaflight-4-5-Release-Notes", kind: "release_notes" }, 20);

  await emit("tool_start", { id: "srvtoolu_01", name: "web_search", input: { query: "betaflight 4.5 dynamic notch q default" }, server: true }, 80);
  await emit("tool_end", { id: "srvtoolu_01", name: "web_search", ok: true, summary: "8 results", plots: [] }, 700);
  await emit("source", { title: "Betaflight tuning notes 4.5", url: "https://betaflight.com/docs/wiki/tuning/4-5-Tuning-Notes", kind: "web" }, 20);
  await emit("source", { title: "Betaflight 4.5 release notes", url: "https://betaflight.com/docs/wiki/release/Betaflight-4-5-Release-Notes", kind: "release_notes" }, 10);

  await emit("tool_start", { id: "toolu_02", name: "analyze_blackbox", input: { file_id: plotId, log_index: 2 }, server: false }, 60);
  await emit("tool_end", { id: "toolu_02", name: "analyze_blackbox", ok: true, summary: "Blackbox: 5 findings, 2 warnings", plots: plotsFor(plotId, ["gyro_spectrum_log2", "noise_vs_throttle_log2"]) }, 1200);

  await emit("tool_start", { id: "toolu_03", name: "firmware_grep", input: { pattern: "DYN_NOTCH_COUNT_DEFAULT", firmware: "betaflight", version: "4.5" }, server: false }, 60);
  await emit("tool_end", { id: "toolu_03", name: "firmware_grep", ok: false, summary: "grep timed out after 20 s", plots: [] }, 500);

  for (const t of ["**Putting it together**\n\n", "Mechanical checks first, then filtering."]) await emit("thinking", { text: t }, 120);

  const answer = ANSWER(ctx);
  const deltas = textDeltas(answer);
  const errorAt = /error/i.test(message) ? Math.floor(deltas.length / 3) : -1;
  for (let i = 0; i < deltas.length; i++) {
    if (i === errorAt) {
      await emit("error", { code: "overloaded", message: "Anthropic's API is overloaded right now. Try again in a minute." }, 40);
      await emit("done", {}, 10);
      return res.end();
    }
    if (/drop/i.test(message) && i === Math.floor(deltas.length / 2)) {
      return res.destroy();
    }
    if (/badkey/i.test(message) && i === 0) {
      await emit("error", { code: "auth_failed", message: "Anthropic rejected your API key. Check it in Settings." }, 40);
      await emit("done", {}, 10);
      return res.end();
    }
    if (!(await emit("text", { text: deltas[i] }, 22))) return;
  }
  if (/cut/i.test(message)) await emit("notice", { message: "The answer hit the output limit and was cut off." }, 40);
  await emit("notice", { message: "Stub server: canned answer, no model was called." }, 40);
  await emit("usage", { input_tokens: 1843, output_tokens: 612, cache_read_input_tokens: 15230, cache_creation_input_tokens: 2210 }, 20);
  const contextBlock = `\n\n[context] attachments: ${attachments.map((a) => `${a.name} (${a.kind}${a.file_id ? `, ${a.file_id}` : ""}${a.log_index ? `, log_index ${a.log_index}` : ""})`).join("; ") || "none"}; firmware: ${ctx.context}`;
  await emit("history", {
    messages: [
      { role: "user", content: [{ type: "text", text: message + contextBlock }] },
      { role: "assistant", content: [{ type: "thinking", thinking: "Checking the dynamic notch defaults...", signature: "stub-signature" }, { type: "text", text: answer }] },
    ],
  }, 20);
  await emit("done", {}, 10);
  res.end();
}

// ------------------------------------------------------------------ routing

async function serveStatic(res, rel) {
  const path = normalize(join(STATIC, rel));
  if (!path.startsWith(STATIC.endsWith(sep) ? STATIC : STATIC + sep)) return apiError(res, 404, "not_found", "Not found.");
  try {
    const s = await stat(path);
    if (!s.isFile()) throw new Error("not a file");
    const data = await readFile(path);
    res.writeHead(200, { "Content-Type": TYPES[extname(path).toLowerCase()] ?? "application/octet-stream", "Cache-Control": "no-cache" });
    res.end(data);
  } catch {
    apiError(res, 404, "not_found", "Not found.");
  }
}

const server = createServer(async (req, res) => {
  securityHeaders(res);
  const url = new URL(req.url, "http://stub");
  const p = url.pathname;
  try {
    const get = req.method === "GET" || req.method === "HEAD";  // Node drops the body for HEAD
    if (get && (p === "/" || p === "/index.html")) return serveStatic(res, "index.html");
    if (get && p.startsWith("/static/")) return serveStatic(res, decodeURIComponent(p.slice("/static/".length)));
    if (p === "/api/health" && req.method === "GET") return send(res, 200, HEALTH);
    // Plot images skip the token like the real server: an <img> can't send one.
    const plot = get ? PLOT_ROUTE.exec(p) : null;
    if (plot) {
      res.writeHead(200, { "Content-Type": "image/png", "Cache-Control": "private, max-age=3600" });
      return res.end(plotPng(plot[2]));
    }
    if (p.startsWith("/api/") && opts.token && req.headers.authorization !== `Bearer ${opts.token}`) {
      return apiError(res, 401, "unauthorized", "This server needs an access token. Enter it in Settings.", { "WWW-Authenticate": "Bearer" });
    }
    if (p === "/api/config" && req.method === "GET") return send(res, 200, CONFIG);
    if (p === "/api/upload" && req.method === "POST") return await handleUpload(req, res);
    if (p === "/api/analyze" && req.method === "POST") return await handleAnalyze(req, res);
    if (p === "/api/chat" && req.method === "POST") return await handleChat(req, res);
    return apiError(res, 404, "not_found", "Not found.");
  } catch (e) {
    if (!res.headersSent) apiError(res, e.status || 500, e.status === 413 ? "too_large" : "stub_error", String(e.message || e));
    else res.destroy();
  }
});

server.listen(opts.port, opts.host, () => {
  const { port } = server.address();  // --port 0 picks a free one (tests/js/stub.test.mjs)
  console.log(`propwash UI stub on http://${opts.host === "0.0.0.0" ? "localhost" : opts.host}:${port}/  ` +
    `(key mode ${opts.keyMode}${opts.token ? ", access token required" : ""}` +
    `${CONFIG.server_key_password_required ? ", host's password required" : ""}${opts.index ? "" : ", index not built"})`);
});
