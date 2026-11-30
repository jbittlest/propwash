/**
 * Pure formatting helpers shared by the views: labels, units, tool chip wording, the
 * reduction of analyzer JSON to a findings card, and what the Settings dialog shows and
 * saves for credentials. No DOM here, so Node can test it.
 *
 * The three analyzers disagree on severity names (cli_dump and blackbox say
 * error/warn/info, aplog says critical/warning/info/ok); severityClass() folds them into
 * one scale for colouring.
 */

import { sendablePassword } from "./api.js";

// Limits the backend enforces; tests/js/format.test.mjs reads them from the Python source
// so the two sides can't drift apart.
/** Inline CLI text per attachment, in bytes: MAX_INLINE_TEXT_BYTES in web/agent.py. */
export const CLI_TEXT_MAX_BYTES = 200 * 1024;
/** Attachments per chat message: ChatRequest.attachments max_length in web/app.py. */
export const MAX_ATTACHMENTS = 10;

/** A composer attachment in the shape POST /api/chat takes. */
export function wireAttachment(a) {
  if (a.kind === "cli_text") return { kind: "cli_text", name: a.name, text: a.text };
  const w = { file_id: a.file_id, name: a.name, kind: a.kind };
  if (Number.isInteger(a.log_index) && a.log_index > 0) w.log_index = a.log_index;  // the log picked in a multi-log blackbox file
  return w;
}

export const FIRMWARE_LABELS = Object.freeze({ betaflight: "Betaflight", inav: "iNav", ardupilot: "ArduPilot" });

export function firmwareLabel(fw) {
  return FIRMWARE_LABELS[fw] ?? (fw ? String(fw) : "");
}

/** claude-opus-5 -> "Opus 5", claude-sonnet-4-5-20250929 -> "Sonnet 4.5"; unknown ids pass through. */
export function modelLabel(id) {
  const m = /^claude-([a-z]+)-(\d+(?:-\d{1,2})*)(?:-\d{8})?$/.exec(id || "");
  if (!m) return id || "";
  return `${m[1][0].toUpperCase()}${m[1].slice(1)} ${m[2].replace(/-/g, ".")}`;
}

export function formatBytes(n) {
  if (!Number.isFinite(n) || n < 0) return "";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(n < 10 * 1024 ? 1 : 0)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

export function formatTokens(n) {
  if (!Number.isFinite(n)) return "0";
  if (n < 1000) return String(Math.round(n));
  if (n < 1_000_000) return `${(n / 1000).toFixed(n < 10_000 ? 1 : 0)}k`;
  return `${(n / 1_000_000).toFixed(1)}M`;
}

export function formatCount(n) {
  return Number.isFinite(n) ? Math.round(n).toLocaleString("en-US") : "";
}

/** A wait before trying again, as the pilot reads it: "45 seconds", "58 minutes". */
export function formatWait(seconds) {
  if (seconds < 90) return `${Math.ceil(seconds)} seconds`;
  return `${Math.ceil(seconds / 60)} minutes`;
}

/**
 * What Settings says, and which field it focuses, when a chat is (or would be) refused for
 * its credentials: the api_key_required, key_or_password_required, password_required,
 * bad_password and too_many_attempts codes of POST /api/chat (docs/web-design.md). The codes
 * the UI can foresee (missingCredential in api.js) also carry the composer's reminder:
 * `hint`, and `action` for its button. Null for codes Settings can't fix.
 */
export function credentialPrompt(code, { keyMode = null, retryAfter = null } = {}) {
  switch (code) {
    case "api_key_required":
      return {
        focus: "key", action: "Add key",
        reason: "This server runs in bring-your-own-key mode, so chatting needs your Anthropic API key. Analyze works without one.",
        hint: "Chat needs your Anthropic API key on this server. Attachments and Analyze work without one.",
      };
    case "key_or_password_required":
      return {
        focus: "key", action: "Open settings",
        reason: "Chat needs your own Anthropic API key, or the host's password to use their key. Analyze works without either.",
        hint: "Chat needs your Anthropic API key or the host's password. Attachments and Analyze work without either.",
      };
    case "password_required":
      return {
        focus: "password", action: "Enter password",
        reason: "Chat on this server needs the host's password. Analyze works without it.",
        hint: "Chat needs the host's password on this server. Attachments and Analyze work without it.",
      };
    case "bad_password":
      return { focus: "password", reason: "That isn't the host's password. Check it with them and enter it again." };
    case "too_many_attempts": {
      const when = Number.isFinite(retryAfter) && retryAfter > 0 ? `in ${formatWait(retryAfter)}` : "later";
      return keyMode === "both"
        ? { focus: "key", reason: `Too many wrong passwords from your network. Try the password again ${when}, or add your own API key.` }
        : { focus: "password", reason: `Too many wrong passwords from your network. Try again ${when}.` };
    }
    default:
      return null;
  }
}

/** Errors the pilot fixes by adding or changing their own API key (not the access token). */
export function isKeyError(code) {
  const c = String(code || "");
  return /api[_-]?key/i.test(c) || ["auth_failed", "authentication_error", "permission_denied"].includes(c);
}

/** Key errors, and the ones about the host's password. */
export function isCredentialError(code) {
  return isKeyError(code) || credentialPrompt(String(code || "")) !== null;
}

/**
 * What the UI does about a refused request, besides showing the error: "token" (a 401 that
 * isn't about a key or the host's password is the access token's), "settings" (reload the
 * config and open Settings on the field that fixes it), or "inline" (nothing more). 429s stay
 * inline even for too_many_attempts: they need a wait, not a different entry.
 */
export function credentialAction(status, code) {
  if (status === 401 && !isCredentialError(code)) return "token";
  return status !== 429 && isCredentialError(code) ? "settings" : "inline";
}

/**
 * What the Settings dialog shows for /api/config `config` (null until it loads): which
 * sections, and what the key and password sections are called and say. byok shows the key;
 * server with a password, the password; both with a password, the two as separate choices.
 * `which` (the field a prompt focuses) shows its own section too, for a server that asks for
 * something its config didn't mention, and a secret saved in this browser always keeps its
 * section, so it can be seen and removed after the host stops asking for it.
 */
export function settingsLayout(config, { which = null, saved = {}, tokenRequired = false } = {}) {
  const mode = config?.key_mode ?? null;
  const required = mode !== "byok" && !!config?.server_key_password_required;  // byok has no host key to unlock
  const choice = mode === "both" && required;
  const keyText = {
    byok: "This server doesn't pay for model usage: chat needs your own key from console.anthropic.com.",
    both: choice ? "Chat on your own Anthropic account and limits. A key saved here is always used first."
      : "Optional. This server has a key of its own; add yours to use your own account and limits instead.",
    server: "This server chats on its own key and doesn't use yours, so a saved key isn't sent.",
  }[mode] ?? "Your Anthropic API key, for chat on your own account.";
  const passwordText = !config ? "The host's password, if they gave you one, for chat on their key."
    : !required ? "This server doesn't ask for a password, so a saved one isn't sent."
      : choice ? "If the host gave you their password, enter it to chat on their key. It is used only while no key of your own is saved."
        : "This server's Anthropic key is for people who have the host's password.";
  return {
    key: mode === "byok" || mode === "both" || which === "key" || !!saved.apiKey,
    password: required || which === "password" || !!saved.hostPassword,
    token: tokenRequired || !!config?.access_token_required || which === "token" || !!saved.token,
    keyLabel: choice ? "Use your own Anthropic key" : "Anthropic API key",
    keyText,
    passwordLabel: choice ? "Or use the host's key" : "Host's password",
    passwordText,
  };
}

/**
 * What Save writes: `{changes}`, the trimmed value of each shown field (`visible`: the
 * layout's key, password and token) that differs from what the dialog showed, so an untouched
 * field can't restore a secret another tab removed meanwhile; or `{error}` for a password that
 * can't be the host's (sendablePassword), and nothing is written. `shown` and `entered` hold
 * apiKey, hostPassword and token.
 */
export function settingsChanges(shown, entered, visible) {
  const value = (name) => String(entered[name] ?? "").trim();
  if (visible.password && value("hostPassword") && !sendablePassword(value("hostPassword"))) {
    return { error: { field: "password", message: "That isn't the host's password: it can only have plain letters, digits, spaces and symbols (no accents or emoji)." } };
  }
  const changes = {};
  for (const [name, section] of [["apiKey", "key"], ["hostPassword", "password"], ["token", "token"]]) {
    if (visible[section] && value(name) !== (shown[name] ?? "")) changes[name] = value(name);
  }
  return { changes };
}

/** Seconds as "42 s", "2:31" or "1:02:03". */
export function formatDuration(s) {
  if (!Number.isFinite(s)) return "";
  if (s < 60) return `${s < 10 ? s.toFixed(1) : Math.round(s)} s`;
  const t = Math.round(s);
  const hh = Math.floor(t / 3600);
  const mm = Math.floor((t % 3600) / 60);
  const ss = String(t % 60).padStart(2, "0");
  return hh ? `${hh}:${String(mm).padStart(2, "0")}:${ss}` : `${mm}:${ss}`;
}

export function formatHz(hz) {
  if (!Number.isFinite(hz)) return "";
  return hz >= 1000 ? `${(hz / 1000).toFixed(hz % 1000 ? 1 : 0)} kHz` : `${Math.round(hz)} Hz`;
}

/** Versions newest first: 2026.6 > 2025.12 > 4.5 > 4.4. */
export function sortVersionsDesc(versions) {
  const parts = (v) => String(v).split(/[.\-]/).map((x) => (/^\d+$/.test(x) ? Number(x) : 0));
  return [...versions].sort((a, b) => {
    const pa = parts(a), pb = parts(b);
    for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
      const d = (pb[i] ?? 0) - (pa[i] ?? 0);
      if (d) return d;
    }
    return 0;
  });
}

/**
 * The offered version that a detected one falls under: exact, else the same major.minor
 * ("4.5.1" -> "4.5" or "4.5.5"; the index lists whichever release it harvested).
 */
export function matchVersion(detected, versions) {
  if (!detected) return "";
  if (versions.includes(detected)) return detected;
  const [a, b] = String(detected).split(".");
  const mm = `${a}.${b}`;
  return versions.find((v) => v === mm || v.startsWith(`${mm}.`)) ?? "";
}

export const KIND_LABELS = Object.freeze({
  blackbox: "Blackbox", ardupilot: "ArduPilot log", cli: "CLI dump", cli_text: "CLI text", unknown: "Unrecognized",
});

export function kindLabel(kind) {
  return KIND_LABELS[kind] ?? "File";
}

export function severityClass(sev) {
  const s = String(sev || "").toLowerCase();
  if (s === "error" || s === "critical" || s === "err") return "err";
  if (s === "warn" || s === "warning") return "warn";
  if (s === "ok") return "ok";
  return "info";
}

export function severityLabel(sev) {
  return { err: "Error", warn: "Warning", info: "Info", ok: "OK" }[severityClass(sev)];
}

// [while running, when finished]
const TOOL_VERBS = {
  setting: ["Checking setting", "Checked setting"],
  find_settings: ["Searching settings", "Searched settings"],
  version_changes: ["Comparing versions", "Compared versions"],
  search_docs: ["Searching docs", "Searched docs"],
  search_presets: ["Searching presets", "Searched presets"],
  board: ["Looking up board", "Looked up board"],
  firmware_grep: ["Searching firmware source", "Searched firmware source"],
  firmware_read: ["Reading firmware source", "Read firmware source"],
  analyze_cli_dump: ["Analyzing CLI dump", "Analyzed CLI dump"],
  analyze_blackbox: ["Analyzing blackbox log", "Analyzed blackbox log"],
  analyze_ardupilot_log: ["Analyzing ArduPilot log", "Analyzed ArduPilot log"],
  knowledge_status: ["Checking the index", "Checked the index"],
  search_bardwell: ["Searching Bardwell videos", "Searched Bardwell videos"],
  web_search: ["Searching the web", "Searched the web"],
  web_fetch: ["Fetching page", "Fetched page"],
};

export function toolVerb(name, running) {
  const v = TOOL_VERBS[name];
  if (v) return v[running ? 0 : 1];
  const readable = String(name || "tool").replace(/_/g, " ");
  return running ? `Running ${readable}` : `Ran ${readable}`;
}

const clip = (s, n = 90) => {
  const t = String(s ?? "").replace(/\s+/g, " ").trim();
  return t.length > n ? `${t.slice(0, n - 1)}…` : t;
};

function hostPath(u) {
  try {
    const x = new URL(u);
    return clip(x.host + (x.pathname === "/" ? "" : x.pathname), 70);
  } catch {
    return clip(u, 70);
  }
}

/** What a tool call is about, from its input alone (shown until tool_end brings a summary). */
export function toolInputSummary(name, input = {}, fileNames = {}) {
  const i = input && typeof input === "object" ? input : {};
  const fwv = [firmwareLabel(i.firmware), i.version].filter(Boolean).join(" ");
  switch (name) {
    case "setting":
      return clip([fwv, i.name].filter(Boolean).join(" "));
    case "version_changes":
      return clip(`${firmwareLabel(i.firmware)} ${i.from_version ?? "?"} → ${i.to_version ?? "?"}${i.name_filter ? ` (${i.name_filter})` : ""}`);
    case "firmware_grep":
      return clip(`${i.pattern ?? ""}${fwv ? ` in ${fwv}` : ""}${i.path ? ` ${i.path}` : ""}`);
    case "firmware_read":
      return clip(`${i.path ?? ""}${i.start ? `:${i.start}${i.end ? `-${i.end}` : ""}` : ""}${fwv ? ` (${fwv})` : ""}`);
    case "analyze_cli_dump":
    case "analyze_blackbox":
    case "analyze_ardupilot_log": {
      const f = i.file_id ? fileNames[i.file_id] || "uploaded file" : i.text ? "pasted text" : "";
      return clip(`${f}${i.log_index ? `, log ${i.log_index}` : ""}`);
    }
    case "web_fetch":
      return hostPath(i.url);
    case "knowledge_status":
      return "";
    default:
      if (typeof i.query === "string") return clip(`“${i.query}”${fwv ? ` · ${fwv}` : ""}`);
      return "";
  }
}

/**
 * Last non-empty line of a thinking summary, without markdown markers. Single
 * underscores stay: they are in half the setting names (dyn_notch_count).
 */
export function latestLine(text, max = 160) {
  const lines = String(text || "").split("\n")
    .map((l) => l.replace(/^\s*(?:#+|>)\s*/, "").replace(/\*+|`+|(?<!\w)__|__(?!\w)/g, "").trim())
    .filter(Boolean);
  return clip(lines.at(-1) ?? "", max);
}

export function titleFromMessage(text, attachments = []) {
  const line = String(text || "").split("\n").map((l) => l.trim()).find(Boolean);
  if (line) return clip(line, 60);
  if (attachments.length) return clip(attachments[0].name, 60);
  return "New chat";
}

/** Heuristic: pasted text is a Betaflight/iNav CLI diff or dump rather than a question. */
export function looksLikeCli(text) {
  const t = String(text || "");
  if (/^#\s*(Betaflight|INAV)\s*\//im.test(t) || /^#\s*version\s*$/im.test(t)) return true;
  const cmds = t.match(/^\s*(set \w+\s*=|feature -?\w+|serial \w+ \d+|aux \d+ |resource \w+|profile \d|rateprofile \d|batch start)/gim);
  return (cmds?.length ?? 0) >= 5;
}

export function usageSummary(u) {
  if (!u) return null;
  const input = (u.input_tokens ?? 0) + (u.cache_read_input_tokens ?? 0) + (u.cache_creation_input_tokens ?? 0);
  const hit = input ? Math.round((100 * (u.cache_read_input_tokens ?? 0)) / input) : 0;
  return {
    text: `${formatTokens(input)} in · ${formatTokens(u.output_tokens ?? 0)} out · ${hit}% cache hit`,
    title: `input ${formatCount(u.input_tokens ?? 0)}, cache read ${formatCount(u.cache_read_input_tokens ?? 0)}, ` +
      `cache write ${formatCount(u.cache_creation_input_tokens ?? 0)}, output ${formatCount(u.output_tokens ?? 0)}`,
  };
}

/**
 * Plot entries from an analyzer result as URLs this page can load. /api/analyze sends
 * URLs; a bare file name or server path is mapped onto the upload's plot route.
 */
export function plotUrls(plots, fileId) {
  if (!Array.isArray(plots)) return [];
  const out = [];
  for (const p of plots) {
    if (typeof p !== "string") continue;
    // The hosted build's plots are made in this browser: blob URLs, "#name" carrying the file name.
    if (/^blob:[^#\s]+#[A-Za-z0-9_.-]+\.png$/.test(p)) out.push(p);
    else if (/^\/api\/files\/[0-9a-f]{32}\/plots\/[A-Za-z0-9_.-]+\.png$/.test(p)) out.push(p);
    else if (fileId && /^[0-9a-f]{32}$/.test(fileId)) {
      const name = p.split(/[\\/]/).pop();
      if (/^[A-Za-z0-9_.-]+\.png$/.test(name)) out.push(`/api/files/${fileId}/plots/${name}`);
    }
  }
  return [...new Set(out)];
}

function stat(label, value) {
  return value === undefined || value === null || value === "" ? null : { label, value: String(value) };
}

const str = (v) => (typeof v === "string" ? v : "");
const strs = (v) => (Array.isArray(v) ? v.filter((x) => typeof x === "string") : []);
const VERDICT_LEVELS = new Set(["critical", "problems", "minor", "healthy", "no_flight", "error"]);
const ISSUE_SEVERITIES = new Set(["critical", "problem", "minor"]);
const PLOT_KINDS = new Set(["step_response", "spectra", "noise_vs_throttle"]);

/** Seconds from log start as m:ss. */
export function formatClock(t) {
  if (typeof t !== "number" || !Number.isFinite(t) || t < 0) return "";
  return `${Math.floor(t / 60)}:${String(Math.floor(t % 60)).padStart(2, "0")}`;
}

/**
 * The blackbox doctor's diagnosis, reduced to plain strings and arrays the card can render
 * (it is stored with the conversation, so nothing here may assume the server's shape).
 */
export function summarizeDiagnosis(d) {
  if (!d || typeof d !== "object" || !d.verdict || typeof d.verdict !== "object") return null;
  const v = d.verdict;
  const fw = d.firmware && typeof d.firmware === "object" ? d.firmware : {};
  const fix = (f) => ({
    text: str(f?.text), note: str(f?.note), cli: strs(f?.cli), alt: f?.in_plan === false,
  });
  const issues = (Array.isArray(d.issues) ? d.issues : []).filter((i) => i && typeof i === "object").map((i) => ({
    id: str(i.id),
    severity: ISSUE_SEVERITIES.has(i.severity) ? i.severity : "minor",
    title: str(i.title),
    what: str(i.what),
    why: str(i.why),
    causes: strs(i.causes),
    fixes: (Array.isArray(i.fixes) ? i.fixes : []).map(fix).filter((f) => f.text || f.cli.length),
    times: (Array.isArray(i.times_s) ? i.times_s : []).map(formatClock).filter(Boolean),
    plot: PLOT_KINDS.has(i.plot) ? i.plot : "",
    lowConfidence: i.confidence === "low",
  }));
  const plan = d.plan && typeof d.plan === "object" && strs(d.plan.cli).length
    ? { cli: strs(d.plan.cli), note: str(d.plan.note), skipped: strs(d.plan.skipped) } : null;
  return {
    level: VERDICT_LEVELS.has(v.level) ? v.level : "minor",
    title: str(v.title),
    summary: str(v.summary),
    firmware: str(fw.label),
    checkedAgainst: fw.checked && typeof fw.settings_table === "string" ? fw.settings_table : "",
    issues,
    healthy: strs(d.healthy),
    plan,
    nextLog: (Array.isArray(d.next_log) ? d.next_log : []).map((t) => ({ text: str(t?.text), cli: strs(t?.cli) }))
      .filter((t) => t.text),
  };
}

/** Reduce analyzer JSON to what the findings card shows. */
export function summarizeAnalysis(result, { kind, name, fileId } = {}) {
  const r = result && typeof result === "object" ? result : {};
  const titles = { blackbox: "Blackbox analysis", ardupilot: "ArduPilot log analysis", cli: "CLI analysis", cli_text: "CLI analysis" };
  const out = {
    title: titles[kind] ?? "Analysis",
    name: name || r.file || "",
    headline: "",
    stats: [],
    findings: [],
    plots: plotUrls(r.plots, fileId),
    notes: [],
    details: [],
    logs: Array.isArray(r.logs) ? r.logs : [],
    // The log these findings are about when the file holds several; "Ask" sends it along.
    logIndex: Number.isInteger(r.log_index) && r.logs_in_file > 1 ? r.log_index : null,
    error: typeof r.error === "string" ? r.error : null,
    diagnosis: summarizeDiagnosis(r.diagnosis),
  };
  if (Array.isArray(r.findings)) {
    out.findings = r.findings.filter((f) => f && typeof f === "object").map((f) => ({
      severity: severityClass(f.severity),
      area: f.area ? String(f.area) : "",
      message: String(f.message ?? ""),
      interpretation: typeof f.interpretation === "string" ? f.interpretation : "",
      evidence: f.evidence ?? null,
      ref: typeof f.ref === "string" && /^https?:\/\//.test(f.ref) ? f.ref : "",
    }));
  }
  if (Array.isArray(r.notes)) out.notes = r.notes.filter((n) => typeof n === "string");
  if (typeof r.note === "string") out.notes.push(r.note);

  const m = r.metadata;
  if (m && typeof m === "object") {  // blackbox
    out.title = "Blackbox analysis";
    out.headline = [m.firmware_name && m.firmware_version ? `${m.firmware_name} ${m.firmware_version}` : m.firmware,
      m.board, m.craft_name].filter(Boolean).join(" · ");
    const cell = r.battery?.per_cell;
    out.stats = [
      r.logs_in_file > 1 ? stat("Log", `${r.log_index} of ${r.logs_in_file}`) : null,
      stat("Duration", formatDuration(m.duration_s)),
      stat("In flight", formatDuration(m.in_flight_s)),
      stat("PID loop", formatHz(m.pid_rate_hz)),
      stat("Logging", formatHz(m.log_rate_hz)),
      m.throttle_pct_in_flight ? stat("Throttle avg", `${Math.round(m.throttle_pct_in_flight.mean)}%`) : null,
      typeof cell?.v_p1 === "number" && r.battery?.cells_estimated
        ? stat("Battery low", `${cell.v_p1.toFixed(2)} V/cell (${r.battery.cells_estimated}S)`) : null,
    ].filter(Boolean);
    if (out.diagnosis) out.title = "Blackbox doctor";
  } else if (typeof r.headline === "string") {  // ardupilot
    out.title = "ArduPilot log analysis";
    out.headline = r.headline;
    out.stats = [
      stat("File size", formatBytes(r.size_bytes)),
      stat("Messages", formatCount(r.messages)),
      stat("Types", formatCount(r.message_types)),
    ].filter(Boolean);
  } else if (r.dump_type || r.validated_against) {  // cli dump
    out.title = r.dump_type === "dump" ? "CLI dump analysis" : "CLI diff analysis";
    out.headline = [r.firmware && `${firmwareLabel(r.firmware)} ${r.declared_version ?? ""}`.trim(), r.board].filter(Boolean).join(" · ");
    out.stats = [
      stat("Validated against", r.validated_against),
      stat("Changed settings", r.changed_settings),
      stat("Unknown settings", Array.isArray(r.unknown_settings) ? r.unknown_settings.length : null),
      stat("Invalid values", Array.isArray(r.invalid_values) ? r.invalid_values.length : null),
    ].filter(Boolean);
    if (r.key_settings && typeof r.key_settings === "object") {
      out.details.push({ label: "Key settings", rows: Object.entries(r.key_settings).map(([k, v]) => [k, String(v)]) });
    }
    if (Array.isArray(r.serial_ports) && r.serial_ports.length) {
      out.details.push({ label: "Serial ports", rows: r.serial_ports.map((p) => [String(p.port), (p.functions || []).join(", ")]) });
    }
    if (Array.isArray(r.modes) && r.modes.length) {
      out.details.push({ label: "Modes", rows: r.modes.map((x) => [String(x.mode), `${x.switch} ${Array.isArray(x.range) ? x.range.join("–") : ""}`]) });
    }
  }
  return out;
}

/** Plain Markdown transcript of a conversation's display state, for export. */
export function conversationToMarkdown(title, turns) {
  const out = [`# ${title || "propwash conversation"}`, ""];
  for (const t of turns || []) {
    if (t.role === "user") {
      out.push("## You", "");
      if (t.text) out.push(t.text, "");
      for (const a of t.attachments || []) out.push(`- Attached: ${a.name} (${kindLabel(a.kind)})`);
      if (t.attachments?.length) out.push("");
    } else if (t.role === "assistant") {
      out.push(`## propwash${t.model ? ` (${modelLabel(t.model)})` : ""}`, "");
      for (const b of t.blocks || []) {
        if (b.type === "text") out.push(b.text, "");
        else if (b.type === "tool") {
          out.push(`> ${toolVerb(b.name, false)}${b.status === "failed" ? " (failed)" : ""}: ${b.summary || toolInputSummary(b.name, b.input)}`, "");
        } else if (b.type === "notice") out.push(`> Note: ${b.message}`, "");
        else if (b.type === "error") out.push(`> Error: ${b.message}`, "");
      }
      if (t.sources?.length) {
        out.push("Sources:", "");
        for (const s of t.sources) out.push(`- [${s.title || s.url}](${s.url})`);
        out.push("");
      }
    } else if (t.role === "analysis" && t.card) {
      const c = t.card;
      out.push(`## ${c.title}: ${c.name}`, "");
      if (c.headline) out.push(c.headline, "");
      if (c.error) out.push(`Error: ${c.error}`, "");
      for (const f of c.findings || []) out.push(`- **${severityLabel(f.severity)}** ${f.area ? `[${f.area}] ` : ""}${f.message}`);
      if (c.findings?.length) out.push("");
    }
  }
  return out.join("\n").replace(/\n{3,}/g, "\n\n").trim() + "\n";
}
