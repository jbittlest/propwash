/**
 * The hosted (static) build's stand-in for the propwash server: the same interface as
 * api.js's createApi ({config, health, analyze, chat, upload}), so app.js runs unchanged.
 *
 * - Files never leave the browser. upload() keeps them in memory; analyze() and the
 *   analyzer tools run propwash's Python analyzers in a Web Worker (Pyodide), with
 *   blackbox_decode compiled to WebAssembly.
 * - The chat turn loop of web/agent.py runs here and emits the same UI events. Each model
 *   call goes through the Worker's /api/messages, which holds the host's key and checks the
 *   host's password; the knowledge tools are /api/tool on the Worker (D1).
 *
 * Loaded only when config.js sets globalThis.PROPWASH_HOSTED = {apiBase}.
 */

import { ApiError, SSEParser, PASSWORD_HEADER, sendablePassword } from "./api.js";

const MAX_UPLOAD_BYTES = 64 * 1024 * 1024;
const MAX_INLINE_TEXT_BYTES = 200 * 1024;
const MAX_TOOL_RESULT_CHARS = 40_000;
const MAX_MODEL_CALLS = 16;
const MAX_CONTINUATIONS = 5;
const ANALYZER_TOOLS = new Set(["analyze_blackbox", "analyze_cli_dump"]);

// ---------------------------------------------------------------------------- small helpers

function newFileId() {
  const b = crypto.getRandomValues(new Uint8Array(16));
  return [...b].map((x) => x.toString(16).padStart(2, "0")).join("");
}

function plural(n, word) {
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}

function cap(text, limit = MAX_TOOL_RESULT_CHARS) {
  if (text.length <= limit) return text;
  const note = (all, kept) => `\n[truncated: the result was ${all.toLocaleString("en-US")} characters and this is the ` +
    `first ${kept.toLocaleString("en-US")}. Narrow the request (a filter, a smaller limit or line range) to see the rest.]`;
  const keep = limit - note(text.length, limit).length;
  return text.slice(0, keep) + note(text.length, keep);
}

function front(d, keys) {
  const out = {};
  for (const k of keys) if (k in d) out[k] = d[k];
  for (const [k, v] of Object.entries(d)) if (!keys.includes(k)) out[k] = v;
  return out;
}

function label(name) {
  return String(name ?? "").replace(/[\x00-\x1f"<>]+/g, " ").trim().slice(0, 120) || "attachment";
}

function capBytes(text, limit, stored) {
  const raw = new TextEncoder().encode(text);
  if (raw.length <= limit) return text;
  const rest = stored ? "; analyze_cli_dump with the file_id reads all of it" : "";
  return new TextDecoder().decode(raw.slice(0, limit)).replace(/�$/, "") +
    `\n[truncated at ${Math.floor(limit / 1024)} KB of ${Math.floor(raw.length / 1024)} KB${rest}]`;
}

// web/tools.py sniff_kind
const CLI_RE = /^(?:# version|# diff|# dump|diff(?: all)?\s*$|dump(?: all)?\s*$|set \w+\s*=|feature -?\w+\s*$|serial \d+ \d+)/m;
const AP_TEXT_RE = /^FMT, *\d+, *\d+, *\w+,/m;

function latin1(bytes) {
  let s = "";
  for (let i = 0; i < bytes.length; i += 8192) s += String.fromCharCode(...bytes.subarray(i, i + 8192));
  return s;
}

function sniffKind(bytes) {
  const head = latin1(bytes.subarray(0, 262144));
  if (head.includes("H Product:")) return "blackbox";
  if ((bytes[0] === 0xa3 && bytes[1] === 0x95) || AP_TEXT_RE.test(head.slice(0, 65536))) return "ardupilot";
  if (!head.slice(0, 65536).includes("\0") && CLI_RE.test(head)) return "cli";
  return "unknown";
}

/** The logs of a blackbox file from their start headers alone (like web/tools.py's blackbox_log_list). */
function blackboxLogs(bytes) {
  const marker = "H Product:Blackbox flight data recorder";
  const text = latin1(bytes);
  const starts = [];
  for (let i = text.indexOf(marker); i !== -1; i = text.indexOf(marker, i + marker.length)) starts.push(i);
  return starts.map((s, i) => {
    const e = i + 1 < starts.length ? starts[i + 1] : bytes.length;
    const head = text.slice(s, Math.min(e, s + 16384));
    const fw = /H Firmware revision:([^\n]*)/.exec(head)?.[1]?.trim() || null;
    const craft = /H Craft name:([^\n]*)/.exec(head)?.[1]?.trim() || null;
    return { index: i + 1, offset: s, size_bytes: e - s, firmware: fw, craft };
  });
}

// ---------------------------------------------------------------------------- the analyzer worker

function createAnalyzer(apiBase) {
  let worker = null;
  let seq = 0;
  const pending = new Map();
  const listeners = new Set();

  function start() {
    if (worker) return worker;
    if (typeof Worker !== "function") throw new Error("This browser can't run the analyzer (no Web Workers).");
    worker = new Worker(new URL("../analyzer/worker.js", import.meta.url), { type: "module" });
    worker.onmessage = (e) => {
      const m = e.data || {};
      if (m.progress !== undefined) {
        for (const fn of listeners) fn(m.progress);
        return;
      }
      const p = pending.get(m.id);
      if (!p) return;
      pending.delete(m.id);
      if (m.ok) p.resolve(m.result);
      else p.reject(Object.assign(new Error(String(m.error || "the analyzer failed")), { details: m.details || null }));
    };
    worker.onerror = (e) => {
      const err = new Error(`The analyzer crashed: ${e.message || "unknown error"}`);
      for (const p of pending.values()) p.reject(err);
      pending.clear();
      worker = null;
    };
    call("init", { apiBase }).catch(() => {});
    return worker;
  }

  function call(op, args = {}, { signal, transfer = [] } = {}) {
    const w = start();
    const id = ++seq;
    return new Promise((resolve, reject) => {
      pending.set(id, { resolve, reject });
      signal?.addEventListener("abort", () => {
        if (pending.delete(id)) reject(new DOMException("Analysis cancelled.", "AbortError"));
      }, { once: true });
      w.postMessage({ id, op, ...args }, transfer);
    });
  }

  return {
    call,
    warm: () => { if (typeof Worker === "function") start(); },
    onProgress: (fn) => (listeners.add(fn), () => listeners.delete(fn)),
  };
}

/** Plot PNGs from the worker become blob URLs; "#name" keeps the analyzer's file name for captions and matching. */
function plotBlobs(plots) {
  if (!Array.isArray(plots)) return [];
  return plots.filter((p) => p && p.png).map((p) => {
    const url = URL.createObjectURL(new Blob([p.png], { type: "image/png" }));
    return `${url}#${String(p.name || "plot.png").replace(/[^A-Za-z0-9_.-]/g, "_")}`;
  });
}

// ---------------------------------------------------------------------------- Anthropic stream -> UI events

/** Accumulates one streamed Messages API response into the message the API sent. */
class MessageAccumulator {
  constructor() {
    this.message = null;
    this.blocks = [];
    this.json = new Map();
    this.usage = {};
    this.stopReason = null;
    this.stopDetails = null;
  }

  start(msg) {
    this.message = msg;
    Object.assign(this.usage, msg?.usage || {});
  }

  blockStart(index, block) {
    this.blocks[index] = structuredClone(block);
    if (block?.type === "tool_use" || block?.type === "server_tool_use" || block?.type === "mcp_tool_use") this.json.set(index, "");
  }

  delta(index, d) {
    const b = this.blocks[index];
    if (!b || !d) return;
    switch (d.type) {
      case "text_delta": b.text = (b.text || "") + d.text; break;
      case "thinking_delta": b.thinking = (b.thinking || "") + d.thinking; break;
      case "signature_delta": b.signature = d.signature; break;
      case "input_json_delta": this.json.set(index, (this.json.get(index) || "") + (d.partial_json || "")); break;
      case "citations_delta": (b.citations ||= []).push(d.citation); break;
      default: break;
    }
  }

  blockStop(index) {
    const b = this.blocks[index];
    if (b && this.json.has(index)) {
      const raw = this.json.get(index);
      try {
        b.input = raw ? JSON.parse(raw) : (b.input || {});
      } catch {
        b.input = {};
      }
      this.json.delete(index);
    }
    return b;
  }

  messageDelta(d, usage) {
    if (d?.stop_reason !== undefined) this.stopReason = d.stop_reason;
    if (d?.stop_details !== undefined) this.stopDetails = d.stop_details;
    Object.assign(this.usage, usage || {});
  }

  content() {
    return this.blocks.filter(Boolean);
  }
}

/** web/agent.py echo_content: drop the declined model's blocks before a mid-output fallback. */
function echoContent(blocks) {
  const out = blocks.map((b) => ({ ...b }));
  let last = -1;
  out.forEach((b, i) => { if (b.type === "fallback") last = i; });
  if (last <= 0) return out;
  const results = new Set(out.filter((b) => String(b.type || "").endsWith("_tool_result")).map((b) => b.tool_use_id));
  const keep = (b) => {
    const t = String(b.type || "");
    return t === "text" || t === "fallback" || t.endsWith("_tool_result") || (t === "server_tool_use" && results.has(b.id));
  };
  return [...out.slice(0, last).filter(keep), ...out.slice(last)];
}

class Calls {
  constructor() {
    this.names = new Map();
    this.open = new Map();
    this.server = new Set();
  }

  start(b) {
    if (this.names.has(b.id)) return [];
    this.names.set(b.id, b.name);
    this.open.set(b.id, true);
    if (b.type === "server_tool_use") this.server.add(b.id);
    return [["tool_start", { id: b.id, name: b.name, input: b.input || {}, server: b.type === "server_tool_use" }]];
  }

  end(id, ok, summary, plots = []) {
    if (!this.open.has(id)) return [];
    this.open.delete(id);
    return [["tool_end", { id, name: this.names.get(id), ok, summary, plots }]];
  }

  close(summary, ids = null) {
    const out = [];
    for (const id of [...this.open.keys()]) if (ids === null || ids.has(id)) out.push(...this.end(id, false, summary));
    return out;
  }
}

function serverResult(blockType, name, content) {
  if (content && typeof content === "object" && !Array.isArray(content) && "error_code" in content) {
    return [false, `${name} failed: ${content.error_code}`, []];
  }
  if (blockType === "web_search_tool_result" && Array.isArray(content)) {
    const hits = content.filter((c) => c && typeof c === "object" && c.url);
    return [true, `${plural(hits.length, "web result")}`, hits.map((c) => ({ title: c.title || c.url, url: c.url, kind: "web" }))];
  }
  if (blockType === "web_fetch_tool_result" && content && typeof content === "object" && content.url) {
    const url = content.url;
    const title = content.content?.title || url;
    return [true, `fetched ${url.replace(/^https?:\/\//, "").slice(0, 80)}`, [{ title, url, kind: "web" }]];
  }
  return [true, "done", []];
}

function apiErrorEvent(status, body, model, retryAfter) {
  const kind = body?.error?.type || body?.type;
  const msg = String(body?.error?.message || body?.message || "").slice(0, 500);
  if (kind === "authentication_error" || status === 401) {
    return { code: "auth_failed", message: "Anthropic rejected the host's API key. Tell the person who runs this site." };
  }
  if (kind === "permission_error" || status === 403) {
    return { code: "permission_denied", message: `The host's API key isn't allowed to use ${model} (or a feature the request needs).` };
  }
  if (kind === "not_found_error" || status === 404) return { code: "model_not_found", message: `The model ${model} isn't available to the host's API key.` };
  if (kind === "rate_limit_error" || status === 429) {
    const ra = Number(retryAfter);
    return { code: "rate_limited", message: "Anthropic's rate limit was reached" + (ra > 0 ? `; retry in ${Math.round(ra)} s.` : "; try again shortly."),
      ...(ra > 0 ? { retry_after: Math.round(ra) } : {}) };
  }
  if (kind === "invalid_request_error" || status === 400) return { code: "bad_request", message: `Anthropic rejected the request: ${msg}` };
  if (kind === "overloaded_error" || status === 529) return { code: "overloaded", message: "Anthropic's API is overloaded right now. Try again in a minute." };
  return { code: "api_error", message: `Anthropic API error${status >= 400 ? ` (${status})` : " partway through the answer"}. Try again.` };
}

// ---------------------------------------------------------------------------- the API

export function createHostedApi({ apiBase, getPassword = () => "", fetchImpl = (...a) => globalThis.fetch(...a) } = {}) {
  const base = String(apiBase || "").replace(/\/+$/, "");
  const url = (path) => `${base}/${path}`;
  const files = new Map();      // file_id -> {name, size, kind, bytes?, text?, logs}
  const analyzer = createAnalyzer(base);
  let agentConfig = null;

  async function getAgentConfig() {
    agentConfig ||= await fetchImpl(new URL("./agent.json", import.meta.url)).then((r) => {
      if (!r.ok) throw new Error(`agent.json: HTTP ${r.status}`);
      return r.json();
    });
    return agentConfig;
  }

  async function request(path, { method = "GET", json, signal, headers = {} } = {}) {
    let res;
    try {
      res = await fetchImpl(url(path), {
        method,
        headers: { Accept: "application/json", ...(json !== undefined ? { "Content-Type": "application/json" } : {}), ...headers },
        body: json !== undefined ? JSON.stringify(json) : undefined,
        signal,
      });
    } catch (e) {
      if (e?.name === "AbortError") throw e;
      throw new ApiError("network", "Couldn't reach propwash's server. Check your connection and try again.");
    }
    if (!res.ok) throw await errorOf(res);
    return res.json();
  }

  async function errorOf(res) {
    let body = null;
    try { body = await res.json(); } catch { /* not JSON */ }
    const e = body?.error && typeof body.error === "object" ? body.error : null;
    const code = (typeof e?.code === "string" && e.code) || (res.status === 401 ? "unauthorized" : `http_${res.status}`);
    const message = (typeof e?.message === "string" && e.message) || `Request failed (HTTP ${res.status}).`;
    const ra = Number(res.headers.get("Retry-After"));
    return new ApiError(code, message, { status: res.status, retryAfter: Number.isFinite(ra) && ra > 0 ? ra : null, details: e });
  }

  // ------------------------------------------------------------------ files

  async function upload(file, { onProgress, signal } = {}) {
    if (file.size > MAX_UPLOAD_BYTES) throw new ApiError("too_large", `Files are limited to ${MAX_UPLOAD_BYTES / 1024 / 1024} MB here.`, { status: 413 });
    const buf = await file.arrayBuffer();
    if (signal?.aborted) throw new DOMException("Upload cancelled.", "AbortError");
    onProgress?.(1);
    const bytes = new Uint8Array(buf);
    const kind = sniffKind(bytes);
    const logs = kind === "blackbox" ? blackboxLogs(bytes) : null;
    if (kind === "blackbox") analyzer.warm();  // start loading Python while the pilot looks at the chip
    const file_id = newFileId();
    files.set(file_id, { name: file.name, size: file.size, kind, bytes, logs });
    return { file_id, name: file.name, size: file.size, kind, ...(logs ? { logs } : {}) };
  }

  function saveText(name, text) {
    const file_id = newFileId();
    files.set(file_id, { name, size: new TextEncoder().encode(text).length, kind: "cli", text });
    return file_id;
  }

  function fileText(f) {
    return f.text ?? new TextDecoder("utf-8", { fatal: false }).decode(f.bytes.subarray(0, 4 * 1024 * 1024));
  }

  async function runBlackbox(f, logIndex, signal) {
    const result = await analyzer.call("analyze_blackbox", { bytes: f.bytes.slice().buffer, name: f.name, log_index: logIndex ?? null },
      { signal });
    result.file = f.name;
    result.plots = plotBlobs(result.plots);
    return result;
  }

  async function runCli(text, version, signal) {
    return analyzer.call("analyze_cli", { text, version: version || null }, { signal });
  }

  async function analyze(body, { signal } = {}) {
    try {
      if (body.text !== undefined && body.text !== null) return await runCli(body.text, body.version, signal);
      const f = files.get(body.file_id);
      if (!f) throw new ApiError("not_found", "That file isn't loaded any more. Attach it again.", { status: 404 });
      if (f.kind === "blackbox") return await runBlackbox(f, body.log_index, signal);
      if (f.kind === "cli") return await runCli(fileText(f), body.version, signal);
      if (f.kind === "ardupilot") {
        throw new ApiError("unsupported_file", "ArduPilot logs need the full propwash app; this site reads Betaflight " +
          "blackbox logs and CLI diffs.", { status: 422 });
      }
      throw new ApiError("unsupported_file", `${f.name} isn't a recognised blackbox log or CLI dump.`, { status: 422 });
    } catch (e) {
      if (e instanceof ApiError || e?.name === "AbortError") throw e;
      const f = body.file_id ? files.get(body.file_id) : null;
      throw new ApiError("analysis_failed", e?.message || "The analysis failed.",
        { status: 422, details: f?.logs?.length ? { logs: f.logs } : null });
    }
  }

  // ------------------------------------------------------------------ tools

  async function runTool(name, input, signal) {
    if (!ANALYZER_TOOLS.has(name)) {
      try {
        const r = await request("api/tool", { method: "POST", json: { name, input }, signal });
        return { content: String(r.content ?? ""), summary: String(r.summary ?? name), is_error: !!r.is_error, plots: [], sources: r.sources || [] };
      } catch (e) {
        if (e?.name === "AbortError") throw e;
        return { content: `Error: ${e.message}`, summary: `${name}: ${e.message}`, is_error: true, plots: [], sources: [] };
      }
    }
    try {
      if (name === "analyze_blackbox") {
        const f = files.get(input?.file_id);
        if (!f) throw new Error("no such file_id in this browser (attachments stay in the page that loaded them)");
        if (f.kind !== "blackbox") throw new Error(`${f.name} is ${f.kind === "cli" ? "CLI text" : `a ${f.kind} file`}, not a blackbox log`);
        const r = await runBlackbox(f, input.log_index, signal);
        if (r.error) return { content: cap(JSON.stringify(r)), summary: `Blackbox: ${String(r.error).slice(0, 80)}`, is_error: true, plots: [], sources: [] };
        const verdict = r.diagnosis?.verdict;
        const n = r.diagnosis?.issues?.length ?? 0;
        const summary = verdict?.title ? `Blackbox log ${r.log_index}: ${verdict.title} (${plural(n, "issue")})`
          : `Blackbox log ${r.log_index}: ${plural((r.findings || []).length, "finding")}`;
        const forModel = { ...r, plots: (r.plots || []).map((u) => u.split("#").pop()) };
        return { content: cap(JSON.stringify(front(forModel, ["diagnosis", "file", "log_index", "logs_in_file", "findings", "plots"]))),
          summary, is_error: false, plots: r.plots || [], sources: [] };
      }
      // analyze_cli_dump
      let text = input?.text;
      let fileName = null;
      if (!!input?.file_id === !!text) throw new Error("pass exactly one of file_id or text");
      if (input.file_id) {
        const f = files.get(input.file_id);
        if (!f) throw new Error("no such file_id in this browser");
        if (f.kind === "blackbox" || f.kind === "ardupilot") throw new Error(`${f.name} is a ${f.kind} log, not CLI text`);
        text = fileText(f);
        fileName = f.name;
      }
      let r = await runCli(text, input.version, signal);
      if (r.error) return { content: cap(JSON.stringify(r)), summary: `CLI: ${String(r.error).slice(0, 80)}`, is_error: true, plots: [], sources: [] };
      if (fileName) r = { file: fileName, ...r };
      const sev = (r.findings || []).map((x) => x.severity);
      const fw = { betaflight: "Betaflight", inav: "iNav" }[r.firmware] || r.firmware;
      const notes = ["error", "warn"].filter((l) => sev.includes(l)).map((l) => plural(sev.filter((s) => s === l).length, l === "warn" ? "warning" : l));
      const summary = `CLI ${r.dump_type}: ${fw} ${r.declared_version || r.validated_against}, ${plural(sev.length, "finding")}` +
        (notes.length ? ` (${notes.join(", ")})` : "");
      return { content: cap(JSON.stringify(front(r, ["file", "firmware", "declared_version", "validated_against", "findings"]))),
        summary, is_error: false, plots: [], sources: [] };
    } catch (e) {
      if (e?.name === "AbortError") throw e;
      return { content: `Error: ${e.message}`, summary: `${name}: ${e.message}`, is_error: true, plots: [], sources: [] };
    }
  }

  // ------------------------------------------------------------------ chat

  function userMessage(body) {
    const blocks = [];
    if (String(body.message || "").trim()) blocks.push({ type: "text", text: body.message });
    const lines = [];
    const atts = [];
    for (const a of body.attachments || []) {
      if (a.kind === "cli_text") {
        if (!String(a.text || "").trim()) continue;
        const name = a.name || "CLI text";
        const fid = saveText(name, a.text);
        blocks.push({ type: "text", text: `<attachment kind="cli_text" name="${label(name)}" file_id="${fid}">\n` +
          `${capBytes(a.text, MAX_INLINE_TEXT_BYTES, true)}\n</attachment>` });
        atts.push({ file_id: fid, name, kind: "cli" });
        continue;
      }
      const f = files.get(a.file_id);
      if (!f) {
        atts.push({ file_id: a.file_id, name: a.name || "file", kind: "unavailable (not loaded in this browser; ask the pilot to attach it again)" });
        continue;
      }
      const att = { file_id: a.file_id, name: f.name, kind: f.kind };
      if (f.logs?.length) att.log_count = f.logs.length;
      if (Number.isInteger(a.log_index) && f.kind === "blackbox") att.log_index = a.log_index;
      atts.push(att);
    }
    const fw = body.context?.firmware;
    if (["betaflight", "inav", "ardupilot"].includes(fw)) {
      const v = body.context?.version;
      lines.push(`Selected firmware: ${fw}` + (typeof v === "string" && /^[0-9][0-9A-Za-z.\-]{0,31}$/.test(v) && !v.includes("..") ? ` ${v}` : ""));
    }
    if (atts.length) {
      lines.push("Attachments:");
      for (const a of atts) {
        let extra = (a.log_count || 0) > 1 ? `, logs: ${a.log_count}` : "";
        if (a.log_index) extra += `, selected log_index: ${a.log_index}`;
        lines.push(`- ${label(a.name)} (kind: ${a.kind}, file_id: ${a.file_id}${extra})`);
      }
    }
    if (lines.length) blocks.push({ type: "text", text: `<context>\n${lines.join("\n")}\n</context>` });
    return { role: "user", content: blocks };
  }

  async function chat(body, { onEvent, signal } = {}) {
    const cfg = await getAgentConfig();
    const model = body.model || cfg.default_model;
    if (!cfg.models.includes(model)) throw new ApiError("model_not_allowed", `${model} isn't offered here.`, { status: 400 });
    const um = userMessage(body);
    if (!um.content.length) throw new ApiError("empty_message", "Type a message or attach something.", { status: 400 });
    const password = getPassword();
    const authHeaders = sendablePassword(password) ? { [PASSWORD_HEADER]: password } : {};

    const emit = (type, data = {}) => onEvent?.(type, data);
    const messages = [...(body.history || []), um];
    const newMessages = [um];
    const usage = { input_tokens: 0, output_tokens: 0, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 };
    const seen = new Set();
    const calls = new Calls();
    let fallbackNoted = false;
    let nCalls = 0;
    let continuations = 0;
    let lastStop = null;
    let failure = null;
    let unfinished = "not run";
    const sources = (list) => {
      for (const s of list || []) {
        if (s?.url && !seen.has(s.url)) {
          seen.add(s.url);
          emit("source", { title: s.title, url: s.url, kind: s.kind });
        }
      }
    };
    const out = (events) => { for (const [t, d] of events) emit(t, d); };

    emit("start", { model });
    for (;;) {
      if (nCalls >= MAX_MODEL_CALLS || continuations > MAX_CONTINUATIONS) {
        if (lastStop === "pause_turn") {
          failure = { code: "incomplete", message: "Web search was still running when the turn hit its step limit. Ask again, perhaps more narrowly." };
          unfinished = "stopped at the step limit";
          break;
        }
        emit("notice", { message: `Stopped after ${MAX_MODEL_CALLS} model calls in one turn. Send a follow-up to let it continue.` });
        break;
      }
      nCalls += 1;
      const announcedBefore = new Set(calls.names.keys());
      const params = {
        model, max_tokens: cfg.max_tokens, thinking: cfg.thinking, output_config: { effort: cfg.effort },
        system: [{ type: "text", text: cfg.system, cache_control: { type: "ephemeral" } }],
        tools: cfg.tools, messages, cache_control: { type: "ephemeral" }, stream: true,
      };
      const headers = { "Content-Type": "application/json", Accept: "text/event-stream", ...authHeaders };
      if (cfg.fallback_models.includes(model)) {
        params.fallbacks = "default";
        headers["anthropic-beta"] = cfg.fallback_beta;
      }
      let res;
      try {
        res = await fetchImpl(url("api/messages"), { method: "POST", headers, body: JSON.stringify(params), signal });
      } catch (e) {
        if (e?.name === "AbortError") throw e;
        failure = { code: "connection_error", message: "Couldn't reach propwash's server. Try again." };
        unfinished = "not run: the turn failed";
        break;
      }
      if (!res.ok) {
        let errBody = null;
        try { errBody = await res.clone().json(); } catch { /* not JSON */ }
        // The Worker's own refusals (password, limits) carry error.code: the UI handles them like the server's.
        if (errBody?.error?.code) {
          if (nCalls === 1) throw await errorOf(res);
          failure = { code: errBody.error.code, message: errBody.error.message };
        } else {
          failure = apiErrorEvent(res.status, errBody, model, res.headers.get("Retry-After"));
        }
        unfinished = "not run: the turn failed";
        break;
      }

      const acc = new MessageAccumulator();
      let streamError = null;
      const parser = new SSEParser((type, raw) => {
        let ev;
        try { ev = JSON.parse(raw); } catch { return; }
        switch (ev.type || type) {
          case "message_start": acc.start(ev.message); break;
          case "content_block_start": acc.blockStart(ev.index, ev.content_block); break;
          case "content_block_delta": {
            acc.delta(ev.index, ev.delta);
            const d = ev.delta || {};
            if (d.type === "text_delta" && d.text) emit("text", { text: d.text });
            else if (d.type === "thinking_delta" && d.thinking) emit("thinking", { text: d.thinking });
            break;
          }
          case "content_block_stop": {
            const b = acc.blockStop(ev.index);
            if (!b) break;
            const bt = String(b.type || "");
            if (bt === "tool_use" || bt === "server_tool_use") out(calls.start(b));
            else if (bt.endsWith("_tool_result") && calls.server.has(b.tool_use_id)) {
              const [ok, summary, srcs] = serverResult(bt, calls.names.get(b.tool_use_id), b.content);
              out(calls.end(b.tool_use_id, ok, summary));
              sources(srcs);
            } else if (bt === "fallback") {
              fallbackNoted = true;
              emit("notice", { message: `${b.from?.model || "the model"} declined part of this request; ${b.to?.model || "a fallback model"} answered the rest.` });
            }
            break;
          }
          case "message_delta": acc.messageDelta(ev.delta, ev.usage); break;
          case "error": streamError = ev.error || {}; break;
          default: break;
        }
      });
      const reader = res.body.getReader();
      try {
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          parser.push(value);
        }
        parser.end();
      } catch (e) {
        if (e?.name === "AbortError") throw e;
        streamError = { type: "connection", message: "lost the connection partway through the answer" };
      } finally {
        try { reader.releaseLock(); } catch { /* pending read */ }
      }
      if (streamError) {
        failure = streamError.type === "connection"
          ? { code: "connection_error", message: "Lost the connection to the Anthropic API partway through the answer. Try again." }
          : apiErrorEvent(0, { error: streamError }, model, null);
        unfinished = "not run: the turn failed";
        break;
      }

      lastStop = acc.stopReason;
      for (const k of Object.keys(usage)) usage[k] += Number(acc.usage[k]) || 0;
      emit("usage", { ...usage });
      const iters = Array.isArray(acc.usage.iterations) ? acc.usage.iterations : [];
      const fb = iters.find((it) => it?.type === "fallback_message");
      if (!fallbackNoted && fb) {
        fallbackNoted = true;
        emit("notice", { message: `${model} declined this request, so ${fb.model || acc.message?.model || "a fallback model"} answered it.` });
      }
      if (acc.stopReason === "refusal") {
        const cat = acc.stopDetails?.category;
        failure = { code: "refusal", message: `Claude declined to answer this${cat ? ` (policy category: ${String(cat).replaceAll("_", " ")})` : ""}. ` +
          "Rephrase the question, or start a new chat if it keeps happening." };
        unfinished = "not run: the request was declined";
        break;
      }

      const content = echoContent(acc.content());
      for (const b of content) if (b.type === "tool_use" || b.type === "server_tool_use") out(calls.start(b));
      const kept = new Set(content.map((b) => b.id));
      const dropped = new Set([...calls.names.keys()].filter((id) => !announcedBefore.has(id) && !kept.has(id)));
      out(calls.close("not run: another model took over this answer", dropped));
      const assistant = { role: "assistant", content };
      messages.push(assistant);
      newMessages.push(assistant);
      const uses = content.filter((b) => b.type === "tool_use");

      if (acc.stopReason === "tool_use" && uses.length) {
        const results = await Promise.all(uses.map(async (u) => {
          const r = await runTool(u.name, u.input, signal);
          out(calls.end(u.id, !r.is_error, r.summary, r.plots));
          sources(r.sources);
          return [u.id, r];
        }));
        const byId = new Map(results);
        const toolResults = { role: "user", content: uses.map((u) => {
          const r = byId.get(u.id);
          return { type: "tool_result", tool_use_id: u.id, content: r.content, ...(r.is_error ? { is_error: true } : {}) };
        }) };
        messages.push(toolResults);
        newMessages.push(toolResults);
        continue;
      }
      if (acc.stopReason === "pause_turn") {
        continuations += 1;
        continue;
      }
      if (acc.stopReason === "max_tokens") emit("notice", { message: "The answer was cut off at the length limit. Ask it to continue." });
      else if (acc.stopReason === "model_context_window_exceeded") emit("notice", { message: "This conversation is too long for the model. Start a new chat." });
      if (uses.length) {
        const skipped = { role: "user", content: uses.map((u) => ({ type: "tool_result", tool_use_id: u.id, is_error: true,
          content: "Not run: the response ended before the tool call completed." })) };
        messages.push(skipped);
        newMessages.push(skipped);
        out(calls.close("not run: the answer was cut off", new Set(uses.map((u) => u.id))));
      }
      break;
    }

    out(calls.close(unfinished));
    if (failure) emit("error", failure);
    else emit("history", { messages: newMessages });
    emit("done", {});
    return { done: true, error: failure };
  }

  return {
    hosted: true,
    config: (opts) => request("api/config", opts),
    health: (opts) => request("api/health", opts),
    analyze,
    chat,
    upload,
    analyzerProgress: analyzer.onProgress,
  };
}
