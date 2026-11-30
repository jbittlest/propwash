// Display helpers (src/propwash/web/static/format.js). Run: node --test "tests/js/*.test.mjs"
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import * as fmt from "../../src/propwash/web/static/format.js";

const ID = "0123456789abcdef0123456789abcdef";

test("model, firmware, size and token labels", () => {
  assert.equal(fmt.modelLabel("claude-opus-5"), "Opus 5");
  assert.equal(fmt.modelLabel("claude-sonnet-5"), "Sonnet 5");
  assert.equal(fmt.modelLabel("claude-sonnet-4-5-20250929"), "Sonnet 4.5");
  assert.equal(fmt.modelLabel("something-else"), "something-else");
  assert.equal(fmt.firmwareLabel("inav"), "iNav");
  assert.equal(fmt.formatBytes(812), "812 B");
  assert.equal(fmt.formatBytes(12_345), "12 KB");
  assert.equal(fmt.formatBytes(4.2 * 1024 * 1024), "4.2 MB");
  assert.equal(fmt.formatTokens(950), "950");
  assert.equal(fmt.formatTokens(12_400), "12k");
  assert.equal(fmt.formatTokens(1_500), "1.5k");
  assert.equal(fmt.formatDuration(42), "42 s");
  assert.equal(fmt.formatDuration(151), "2:31");
  assert.equal(fmt.formatDuration(3723), "1:02:03");
  assert.equal(fmt.formatHz(1600), "1.6 kHz");
  assert.equal(fmt.formatHz(8000), "8 kHz");
});

test("versions sort newest first and detected versions map onto the configured list", () => {
  assert.deepEqual(fmt.sortVersionsDesc(["4.3", "2025.12", "4.5", "2026.6", "4.4"]), ["2026.6", "2025.12", "4.5", "4.4", "4.3"]);
  assert.equal(fmt.matchVersion("4.5.1", ["4.4", "4.5"]), "4.5");
  assert.equal(fmt.matchVersion("2025.12.0", ["4.5", "2025.12"]), "2025.12");
  assert.equal(fmt.matchVersion("9.9.9", ["4.5"]), "");
  // the real /api/config lists harvested releases, not major.minor
  assert.equal(fmt.matchVersion("4.5.1", ["4.4.3", "4.5.5", "2025.12.5"]), "4.5.5");
  assert.equal(fmt.matchVersion("2025.12.0", ["4.5.5", "2025.12.5"]), "2025.12.5");
  assert.equal(fmt.matchVersion("4.5.1", ["4.50.1"]), "");
  assert.deepEqual(fmt.sortVersionsDesc(["4.3.2", "2026.6.1", "4.5.5", "2025.12.5"]), ["2026.6.1", "2025.12.5", "4.5.5", "4.3.2"]);
});

test("severity names from all three analyzers fold onto one scale", () => {
  assert.deepEqual(["error", "critical", "warn", "warning", "info", "ok", "???"].map(fmt.severityClass),
    ["err", "err", "warn", "warn", "info", "ok", "info"]);
});

test("tool chip wording", () => {
  assert.equal(fmt.toolVerb("setting", true), "Checking setting");
  assert.equal(fmt.toolVerb("setting", false), "Checked setting");
  assert.equal(fmt.toolVerb("web_search", false), "Searched the web");
  assert.equal(fmt.toolVerb("new_tool", true), "Running new tool");
  assert.equal(fmt.toolInputSummary("setting", { name: "dyn_notch_count", firmware: "betaflight", version: "4.5" }), "Betaflight 4.5 dyn_notch_count");
  assert.equal(fmt.toolInputSummary("version_changes", { firmware: "betaflight", from_version: "4.5", to_version: "2025.12" }), "Betaflight 4.5 → 2025.12");
  assert.equal(fmt.toolInputSummary("search_docs", { query: "rpm filter" }), "“rpm filter”");
  assert.equal(fmt.toolInputSummary("analyze_blackbox", { file_id: ID, log_index: 2 }, { [ID]: "btfl_001.bbl" }), "btfl_001.bbl, log 2");
  assert.equal(fmt.toolInputSummary("web_fetch", { url: "https://www.example.com/a/b?c" }), "www.example.com/a/b");
  assert.equal(fmt.latestLine("**Checking filters**\n\nNow the *RPM* notch.\n"), "Now the RPM notch.");
  assert.equal(fmt.latestLine("## Plan\n> I should look up `dyn_notch_count` for __4.5__"), "I should look up dyn_notch_count for 4.5");
  assert.deepEqual(["error", "err", "warn", "info"].map(fmt.severityLabel), ["Error", "Error", "Warning", "Info"]);
});

test("CLI paste detection", () => {
  assert.ok(fmt.looksLikeCli("# version\n# Betaflight / STM32F405 (S405) 4.5.1"));
  assert.ok(fmt.looksLikeCli(Array.from({ length: 6 }, (_, i) => `set p_roll${i} = 40`).join("\n")));
  assert.equal(fmt.looksLikeCli("Why do my motors get hot after a set of flips?"), false);
});

test("usage summary counts cached input as input", () => {
  const u = fmt.usageSummary({ input_tokens: 1843, output_tokens: 612, cache_read_input_tokens: 15230, cache_creation_input_tokens: 2210 });
  assert.equal(u.text, "19k in · 612 out · 79% cache hit");
  assert.equal(fmt.usageSummary(null), null);
});

test("plot URLs: contract URLs pass, bare names map onto the upload, junk is dropped", () => {
  const url = `/api/files/${ID}/plots/gyro.png`;
  assert.deepEqual(fmt.plotUrls([url, url, "/data/uploads/x/plots/step.png", "../../etc/passwd", "a.svg", 42], ID),
    [url, `/api/files/${ID}/plots/step.png`]);
  assert.deepEqual(fmt.plotUrls({ error: "matplotlib missing" }, ID), []);
  assert.deepEqual(fmt.plotUrls(["step.png"], "not-an-id"), []);
});

test("summarizeAnalysis handles the blackbox, ArduPilot and CLI shapes and errors", () => {
  const bb = fmt.summarizeAnalysis({
    log_index: 2, logs_in_file: 3,
    metadata: { firmware_name: "Betaflight", firmware_version: "4.5.1", board: "SPBE", craft_name: "five", duration_s: 158, in_flight_s: 141, pid_rate_hz: 8000, log_rate_hz: 1600, throttle_pct_in_flight: { mean: 38.4 } },
    findings: [{ severity: "warn", area: "noise", message: "peak", evidence: { hz: 212 }, interpretation: "frame" }],
    plots: [`/api/files/${ID}/plots/g.png`],
  }, { kind: "blackbox", name: "a.bbl", fileId: ID });
  assert.equal(bb.title, "Blackbox analysis");
  assert.equal(bb.headline, "Betaflight 4.5.1 · SPBE · five");
  assert.deepEqual(bb.stats.map((s) => s.label), ["Log", "Duration", "In flight", "PID loop", "Logging", "Throttle avg"]);
  assert.equal(bb.findings[0].severity, "warn");
  assert.equal(bb.plots.length, 1);
  assert.equal(bb.logIndex, 2, "the log these findings are about");

  const ap = fmt.summarizeAnalysis({ headline: "ArduCopter V4.6.2", size_bytes: 1024, messages: 5, message_types: 2,
    findings: [{ severity: "critical", area: "vibration", message: "bad", ref: "https://ardupilot.org/x" }, { severity: "info", message: "m", ref: "ardupilot:libraries/x.cpp" }] }, { kind: "ardupilot" });
  assert.equal(ap.title, "ArduPilot log analysis");
  assert.equal(ap.findings[0].severity, "err");
  assert.equal(ap.findings[0].ref, "https://ardupilot.org/x");
  assert.equal(ap.findings[1].ref, "", "non-URL refs aren't linked");

  const cli = fmt.summarizeAnalysis({ firmware: "betaflight", declared_version: "4.5.1", validated_against: "4.5", board: "B", dump_type: "diff",
    changed_settings: 47, unknown_settings: [], invalid_values: [], key_settings: { dshot_bidir: "ON" }, serial_ports: [{ port: "UART2", functions: ["SERIAL_RX"] }], findings: [] }, { kind: "cli_text" });
  assert.equal(cli.title, "CLI diff analysis");
  assert.equal(cli.headline, "Betaflight 4.5.1 · B");
  assert.deepEqual(cli.details.map((d) => d.label), ["Key settings", "Serial ports"]);

  const err = fmt.summarizeAnalysis({ error: "log_index 9 out of range", logs: [{ index: 1 }] }, { kind: "blackbox" });
  assert.equal(err.error, "log_index 9 out of range");
  assert.equal(err.logs.length, 1);
});

test("markdown export includes the turns, tools and sources", () => {
  const md = fmt.conversationToMarkdown("Hot motors", [
    { role: "user", text: "why hot?", attachments: [{ name: "diff.txt", kind: "cli" }] },
    { role: "assistant", model: "claude-opus-5", blocks: [
      { type: "thinking", text: "hidden" },
      { type: "tool", name: "setting", status: "ok", summary: "Betaflight 4.5.5: motor_pwm_protocol = DSHOT600", input: {} },
      { type: "text", text: "Check **DShot**." },
    ], sources: [{ title: "Docs", url: "https://betaflight.com" }] },
  ]);
  assert.match(md, /^# Hot motors\n/);
  assert.match(md, /## You\n\nwhy hot\?\n\n- Attached: diff.txt \(CLI dump\)/);
  assert.match(md, /## propwash \(Opus 5\)/);
  assert.match(md, /> Checked setting: Betaflight 4\.5\.5: motor_pwm_protocol = DSHOT600/);
  assert.match(md, /- \[Docs\]\(https:\/\/betaflight\.com\)/);
  assert.ok(!md.includes("hidden"), "thinking isn't exported");
});

// ------------------------------------------------------------------ limits shared with the backend

const py = (f) => readFileSync(new URL(`../../src/propwash/web/${f}`, import.meta.url), "utf8");

/** Value of a Python integer constant written as literals and `*` (200 * 1024, 200_000). */
function pyInt(src, name) {
  const m = new RegExp(`^${name}\\s*(?::\\s*int\\s*)?=\\s*([0-9_\\s*]+?)\\s*(?:#.*)?$`, "m").exec(src);
  assert.ok(m, `${name} not found`);
  return m[1].split("*").reduce((n, x) => n * Number(x.trim().replace(/_/g, "")), 1);
}

test("the inline CLI text limit is the backend's (MAX_INLINE_TEXT_BYTES in web/agent.py)", () => {
  assert.equal(fmt.CLI_TEXT_MAX_BYTES, pyInt(py("agent.py"), "MAX_INLINE_TEXT_BYTES"));
  assert.equal(fmt.formatBytes(fmt.CLI_TEXT_MAX_BYTES), "200 KB", "what the paste counter shows");
});

test("the attachment limit is the backend's (ChatRequest.attachments in web/app.py)", () => {
  const m = /\battachments:\s*list\[ChatAttachment\]\s*=\s*Field\([^)]*max_length=(\d+)/.exec(py("app.py"));
  assert.ok(m, "ChatRequest.attachments max_length not found");
  assert.equal(fmt.MAX_ATTACHMENTS, Number(m[1]));
});

test("wireAttachment: the /api/chat shape, with the log picked in a multi-log file", () => {
  assert.deepEqual(fmt.wireAttachment({ kind: "cli_text", name: "FC read", text: "# version\n", size: 10, source: "usb", localId: "x" }),
    { kind: "cli_text", name: "FC read", text: "# version\n" });
  assert.deepEqual(fmt.wireAttachment({ kind: "blackbox", name: "b.bbl", file_id: ID, log_index: 2, logs: [{}, {}], status: "ready" }),
    { kind: "blackbox", name: "b.bbl", file_id: ID, log_index: 2 });
  assert.deepEqual(fmt.wireAttachment({ kind: "blackbox", name: "b.bbl", file_id: ID, log_index: null }), { kind: "blackbox", name: "b.bbl", file_id: ID });
  assert.deepEqual(fmt.wireAttachment({ kind: "cli", name: "d.txt", file_id: ID, log_index: "2" }), { kind: "cli", name: "d.txt", file_id: ID });
});

test("summarizeAnalysis only names a log for files with several", () => {
  assert.equal(fmt.summarizeAnalysis({ log_index: 1, logs_in_file: 1, metadata: {} }, { kind: "blackbox" }).logIndex, null);
  assert.equal(fmt.summarizeAnalysis({ findings: [] }, { kind: "cli" }).logIndex, null);
});

test("summarizeDiagnosis keeps the doctor's report renderable and drops anything malformed", () => {
  const d = fmt.summarizeDiagnosis({
    verdict: { level: "critical", title: "Something went wrong on this flight", summary: "Fix first: X." },
    firmware: { label: "Betaflight 4.5.1", settings_table: "4.5.5", checked: true },
    issues: [
      { id: "loss_0", severity: "critical", title: "Lost control at 4:02", what: "w", why: "y", causes: ["a", 3],
        fixes: [{ text: "Check props", cli: [] }, { text: "More D", cli: ["set simplified_d_gain = 115", "save"], in_plan: false, note: "warm" }],
        times_s: [242.3, "x"], plot: "step_response", confidence: "low" },
      { id: "odd", severity: "bogus", title: "T", fixes: "nope", plot: "../../etc" },
      null,
    ],
    healthy: ["Battery held up", 7],
    plan: { cli: ["set simplified_d_gain = 115", "save"], note: "Paste it", skipped: [] },
    next_log: [{ text: "Log faster", cli: ["set blackbox_sample_rate = 1/2"] }, { cli: [] }],
  });
  assert.equal(d.level, "critical");
  assert.equal(d.checkedAgainst, "4.5.5");
  assert.equal(d.issues.length, 2);
  assert.deepEqual(d.issues[0].causes, ["a"]);
  assert.deepEqual(d.issues[0].times, ["4:02"]);
  assert.equal(d.issues[0].fixes[1].alt, true);
  assert.equal(d.issues[0].lowConfidence, true);
  assert.equal(d.issues[1].severity, "minor");
  assert.equal(d.issues[1].plot, "");
  assert.deepEqual(d.issues[1].fixes, []);
  assert.deepEqual(d.healthy, ["Battery held up"]);
  assert.equal(d.nextLog.length, 1);
  assert.equal(fmt.summarizeDiagnosis(null), null);
  assert.equal(fmt.summarizeDiagnosis({ issues: [] }), null);
  const card = fmt.summarizeAnalysis({ metadata: { firmware: "x" }, diagnosis: { verdict: { level: "healthy", title: "ok" } } }, { kind: "blackbox" });
  assert.equal(card.title, "Blackbox doctor");
  assert.equal(card.diagnosis.level, "healthy");
});
