// Web Serial FC reader logic (src/propwash/web/static/serial.js), driven by a fake flight
// controller over Web Streams. Run: node --test "tests/js/*.test.mjs"
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  READ_ONLY, SerialError, buildCliText, cleanOutput, describeRead, endsWithPrompt, isReadOnly, normalizeCommand,
  parseVersion, promptReady, readFlightController, runSession, serialSupport,
} from "../../src/propwash/web/static/serial.js";

test("the allowlist is the same regex as fc_serial.py READ_ONLY", () => {
  const py = readFileSync(new URL("../../src/propwash/tools/fc_serial.py", import.meta.url), "utf8");
  const m = /READ_ONLY = re\.compile\(\s*((?:r"[^"]*"\s*)+)\)/.exec(py);
  assert.ok(m, "READ_ONLY not found in fc_serial.py");
  const pattern = [...m[1].matchAll(/r"([^"]*)"/g)].map((x) => x[1]).join("");
  assert.equal(READ_ONLY.source, pattern);
});

test("read commands are allowed, normalized as fc_serial.py checks them", () => {
  for (const c of ["version", "VERSION", "  diff all  ", "diff", "diff all bare", "diff master", "diff profile",
    "dump", "dump all", "dump hardware bare", "get", "get dyn_notch", "status", "tasks", "resource",
    "resource show all", "serial", "feature", "aux", "mixer", "timer show", "dma show", "vtxtable", "help",
    "board_name", "manufacturer_id", "mcu_id", "beeper list", "motor", "batch"]) {
    assert.ok(isReadOnly(c), c);
  }
  assert.equal(normalizeCommand("  DIFF ALL "), "diff all");
});

test("anything that writes, reboots or escapes the allowlist is refused", () => {
  for (const c of ["save", "exit", "defaults", "defaults nosave", "bl", "dfu", "flash_erase", "reboot",
    "set motor_pwm_protocol = DSHOT600", "get dyn_notch_count = 3", "resource A01 NONE", "serial 0 64 115200 57600 0 115200",
    "feature -AIRMODE", "aux 0 0 0 1700 2100 0 0", "mixer QUADX", "motor 0 1500", "timer A01 AF1", "beeper -ON_USB",
    "diff all; save", "version\nsave", "version\r\nsave", "version save", "", "   ", null, undefined, 42]) {
    assert.equal(isReadOnly(c), false, JSON.stringify(c));
  }
});

test("prompt detection: the \\n# tail alone isn't enough, the line must also go quiet", () => {
  assert.ok(endsWithPrompt("\r\nEntering CLI Mode, type 'exit' to return, or 'help'\r\n\r\n# "));
  assert.ok(endsWithPrompt("foo\n# "));
  assert.equal(endsWithPrompt("# "), false);
  assert.equal(endsWithPrompt("\n# master"), false);
  assert.equal(endsWithPrompt("\n# master\n"), false);
  assert.equal(endsWithPrompt("\n#"), false);
  // A diff comment line split right after "# " looks like a prompt until more bytes arrive.
  const midDiff = "# version\r\n# Betaflight / STM32F405 (S405) 4.5.1\r\n\r\n# ";
  assert.equal(promptReady(midDiff, 20), false);
  assert.equal(promptReady(midDiff, 299), false);
  assert.equal(promptReady(midDiff, 300), true);
  assert.equal(promptReady("set x = 1\r\n", 5000), false);
});

test("cleanOutput strips the echo, CRLFs and the trailing prompt", () => {
  const raw = "version\r\n# Betaflight / STM32F405 (S405) 4.5.1 Nov  1 2024 / 12:00:00 (abcdef0) MSP API: 1.46\r\n# config rev: 1a2b3c4\r\n\r\n# ";
  assert.equal(cleanOutput("version", raw), "# Betaflight / STM32F405 (S405) 4.5.1 Nov  1 2024 / 12:00:00 (abcdef0) MSP API: 1.46\n# config rev: 1a2b3c4");
  assert.equal(cleanOutput("diff all", "\r\ndiff all\r\n\r\n# version\r\nset a = 1\r\n# "), "# version\nset a = 1");
  assert.equal(cleanOutput("status", "no echo here\n"), "no echo here");
});

test("parseVersion reads Betaflight and iNav headers and the board name", () => {
  assert.deepEqual(parseVersion("# Betaflight / STM32F7X2 (S7X2) 4.5.1 Jul 26 2024 / 04:26:28 (77d01ba3b) MSP API: 1.46\n# board: manufacturer_id: SPBE, board_name: SPEEDYBEEF7V3"),
    { firmware: "Betaflight", target: "STM32F7X2", version: "4.5.1", board: "SPEEDYBEEF7V3" });
  assert.deepEqual(parseVersion("# INAV/MATEKF405SE 7.1.2 Jun  3 2024 / 12:00:00 (abc123)"),
    { firmware: "INAV", target: "MATEKF405SE", version: "7.1.2", board: null });
  assert.equal(parseVersion("# Betaflight / STM32F405 (S405) 2025.12.0 Jan 1 2026\nboard_name MATEKF405").board, "MATEKF405");
  assert.equal(parseVersion("hello").firmware, null);
  assert.equal(describeRead({ version: "# Betaflight / STM32F405 (S405) 4.5.1 x\n# board: manufacturer_id: SPBE, board_name: SPEEDYBEEF405V4" }),
    "Betaflight 4.5.1 · SPEEDYBEEF405V4");
  assert.equal(describeRead({ version: "# INAV/MATEKF405SE 7.1.2 x" }), "INAV 7.1.2 · MATEKF405SE");
});

test("buildCliText keeps version and diff verbatim and comments out anything else", () => {
  const text = buildCliText({ version: "# Betaflight / X 4.5.1", "diff all": "# master\nset a = 1", status: "CPU load: 12%\nsystem uptime" });
  assert.equal(text, "# Betaflight / X 4.5.1\n\n# master\nset a = 1\n\n# status\n# CPU load: 12%\n# system uptime\n");
});

test("serialSupport explains why Web Serial is unavailable", () => {
  assert.deepEqual(serialSupport({ serial: {} }, { isSecureContext: true }), { ok: true });
  assert.equal(serialSupport({}, { isSecureContext: false }).reason, "insecure");
  const r = serialSupport({ userAgent: "Firefox" }, { isSecureContext: true });
  assert.equal(r.reason, "unsupported");
  assert.match(r.message, /Safari and Firefox/);
});

// ------------------------------------------------------------------ runSession against a fake FC

const VERSION_OUT = "# Betaflight / STM32F405 (S405) 4.5.1 Nov  1 2024 / 12:00:00 (abcdef0) MSP API: 1.46\r\n" +
  "# config rev: 1a2b3c4\r\n# board: manufacturer_id: SPBE, board_name: SPEEDYBEEF405V4\r\n";
// The first piece ends exactly on a comment's "# " and the FC pauses before the rest.
const DIFF_PIECES = [
  "\r\n# version\r\n" + VERSION_OUT + "\r\n# ",
  "start the command batch\r\nbatch start\r\n\r\n# reset configuration to default settings\r\ndefaults nosave\r\n\r\nboard_name SPEEDYBEEF405V4\r\n\r\n# master\r\nset gyro_lpf1_static_hz = 0\r\n",
  "set dyn_notch_count = 1\r\n\r\nprofile 0\r\n\r\n# profile 0\r\nset p_roll = 48\r\n\r\nbatch end\r\n\r\n# ",
];

/**
 * Models how Betaflight's MSP port enters the CLI: a '#' only sets a *pending* request,
 * and the CLI starts once no byte has arrived for guardMs (100 ms on real firmware).
 * resetOnEveryByte: firmware that clears the pending request on every incoming byte
 * before evaluating it (seen on a real 4.5-era F722), so "#\r\n" never enters the CLI.
 * dropHashes: the first N '#' bytes are lost (e.g. sent before the USB link settled).
 */
class FakeFC {
  constructor({ pauseMs = 30, respond = true, garbage = false, bannerMs = 0, guardMs = 20,
                resetOnEveryByte = false, dropHashes = 0 } = {}) {
    this.written = [];
    Object.assign(this, { pauseMs, respond, garbage, bannerMs, guardMs, resetOnEveryByte, dropHashes });
    this.inCli = false;
    this.pending = false;
    this.guard = null;
    let line = "";
    const dec = new TextDecoder();
    this.readable = new ReadableStream({ start: (c) => { this.ctl = c; } });
    this.writable = new WritableStream({
      write: (chunk) => {
        for (const ch of dec.decode(chunk)) {
          if (!this.inCli) { this.#idleByte(ch); continue; }
          line += ch;
          let i;
          while ((i = line.indexOf("\r\n")) !== -1) {
            const cmd = line.slice(0, i);
            line = line.slice(i + 2);
            this.written.push(cmd);
            this.#answer(cmd);
          }
        }
      },
    });
  }

  #idleByte(ch) {
    if (this.resetOnEveryByte) this.pending = false;
    if (ch !== "#") {  // outside the CLI a line like "exit" is ignored, but record that it came
      this.idleLine = (this.idleLine ?? "") + ch;
      if (this.idleLine.endsWith("\r\n")) {
        if (this.idleLine.trim()) this.written.push(this.idleLine.trim());
        this.idleLine = "";
      }
    }
    if (ch === "#") {
      this.written.push("#");
      if (this.dropHashes > 0) { this.dropHashes--; return; }
      if (this.garbage) return this.#send("\x00\x01\x02$M<");
      this.pending = true;
    }
    clearTimeout(this.guard);
    if (this.pending) this.guard = setTimeout(() => this.#enterCli(), this.guardMs);
  }

  async #enterCli() {
    if (!this.pending) return;
    this.pending = false;
    this.inCli = true;
    if (this.bannerMs) await new Promise((r) => setTimeout(r, this.bannerMs));
    this.#send("\r\nEntering CLI Mode, type 'exit' to return, or 'help'\r\n\r\n# ");
  }

  #send(s) {
    try { this.ctl.enqueue(new TextEncoder().encode(s)); } catch { /* closed */ }
  }

  async #answer(cmd) {
    if (cmd === "exit") {
      this.inCli = false;
      this.#send("\r\nLeaving CLI mode, unsaved changes lost.\r\nRebooting");
      try { this.ctl.close(); } catch { /* already */ }
      return;
    }
    if (!this.respond) return this.#send(`${cmd}\r\n`);  // echo, then silence: no prompt
    if (cmd === "version") return this.#send(`version\r\n${VERSION_OUT}\r\n# `);
    if (cmd === "diff all") {
      this.#send("diff all");
      for (const p of DIFF_PIECES) {
        await new Promise((r) => setTimeout(r, this.pauseMs));
        this.#send(p);
      }
      return;
    }
    this.#send(`${cmd}\r\nUnknown command\r\n\r\n# `);
  }
}

const FAST = { settleMs: 120, bannerTimeoutMs: 1000, commandTimeoutMs: 3000 };

test("runSession reads version + diff all and doesn't stop at a comment that looks like a prompt", async () => {
  const fc = new FakeFC({ pauseMs: 40 });  // pause shorter than settleMs
  const steps = [];
  const r = await runSession(fc, { ...FAST, onStatus: (s) => steps.push(s.step === "command" ? s.command : s.step) });
  assert.deepEqual(fc.written, ["#", "version", "diff all", "exit"]);
  assert.deepEqual(steps, ["enter", "version", "diff all", "exit"]);
  assert.deepEqual(r.incomplete, []);
  assert.ok(r.outputs.version.startsWith("# Betaflight / STM32F405 (S405) 4.5.1"));
  const diff = r.outputs["diff all"];
  assert.ok(diff.startsWith("# version"), diff.slice(0, 40));
  assert.match(diff, /set gyro_lpf1_static_hz = 0/);
  assert.match(diff, /batch end$/);
  assert.equal(describeRead(r.outputs), "Betaflight 4.5.1 · SPEEDYBEEF405V4");
});

test("runSession refuses non-read-only commands before touching the port", async () => {
  const fc = new FakeFC();
  await assert.rejects(runSession(fc, { ...FAST, commands: ["version", "save"] }),
    (e) => e instanceof SerialError && e.code === "not_read_only" && /save/.test(e.message));
  assert.deepEqual(fc.written, []);
});

test("no CLI prompt: '#' is tried twice, the error says what came back, and the FC is still told to exit", async () => {
  const fc = new FakeFC({ garbage: true });
  await assert.rejects(runSession(fc, { ...FAST, bannerTimeoutMs: 300 }),
    (e) => e.code === "no_cli" && /byte\(s\) that weren't a CLI banner/.test(e.message));
  assert.deepEqual(fc.written, ["#", "#", "exit"]);
  const silent = new FakeFC({ dropHashes: 9 });
  await assert.rejects(runSession(silent, { ...FAST, bannerTimeoutMs: 300 }),
    (e) => e.code === "no_cli" && /sent nothing back/.test(e.message));
});

test("firmware that clears the pending CLI request on every byte: a bare '#' still gets in", async () => {
  // Regression: a real Betaflight F722 ignored "#\r\n" entirely (the \r cancels the '#').
  const probe = new FakeFC({ resetOnEveryByte: true });
  const got = [];
  const reader = probe.readable.getReader();
  const w = probe.writable.getWriter();
  await w.write(new TextEncoder().encode("#\r\n"));
  const timeout = new Promise((r) => setTimeout(() => r({ timeout: true }), 150));
  const first = await Promise.race([reader.read(), timeout]);
  if (!first.timeout) got.push(first.value);
  assert.equal(got.length, 0, "the model reproduces the silence \"#\\r\\n\" gets on real hardware");
  reader.releaseLock(); w.releaseLock();

  const fc = new FakeFC({ resetOnEveryByte: true });
  const r = await runSession(fc, { ...FAST, commands: ["version"] });
  assert.deepEqual(fc.written, ["#", "version", "exit"]);
  assert.ok(r.outputs.version.startsWith("# Betaflight"));
});

test("a lost first '#' is retried once", async () => {
  const fc = new FakeFC({ dropHashes: 1 });
  const r = await runSession(fc, { ...FAST, commands: ["version"] });
  assert.deepEqual(fc.written, ["#", "#", "version", "exit"]);
  assert.deepEqual(r.incomplete, []);
});

test("cancelled while the USB link settles: nothing is sent", async () => {
  const fc = new FakeFC();
  const ac = new AbortController();
  setTimeout(() => ac.abort(), 30);  // settleMs is 120
  await assert.rejects(runSession(fc, { ...FAST, signal: ac.signal }),
    (e) => e.name === "AbortError" && e.enteredCli === false && e.exitSent === false);
  assert.deepEqual(fc.written, []);
});

test("a command whose prompt never comes back is reported incomplete after the timeout", async () => {
  // "#" still gets its banner (the fake answers it before checking `respond`); "version"
  // is only echoed, so its prompt never arrives.
  const fc = new FakeFC({ respond: false });
  const r = await runSession(fc, { ...FAST, commands: ["version"], commandTimeoutMs: 400 });
  assert.deepEqual(r.incomplete, ["version"]);
  assert.deepEqual(fc.written, ["#", "version", "exit"]);
});

test("aborting mid-read rejects with AbortError and still sends exit", async () => {
  const fc = new FakeFC({ pauseMs: 400 });
  const ac = new AbortController();
  setTimeout(() => ac.abort(), 250);
  await assert.rejects(runSession(fc, { ...FAST, signal: ac.signal }), (e) => e.name === "AbortError");
  assert.equal(fc.written.at(-1), "exit");
});

test("a finished read reports that exit was sent", async () => {
  const fc = new FakeFC();
  const r = await runSession(fc, { ...FAST, commands: ["version"] });
  assert.equal(r.exitSent, true);
  assert.equal(fc.inCli, false);
});

test("cancelled while the banner is still coming: exit is sent anyway, and the error says so", async () => {
  // The FC is in CLI mode from the '#' on; the abort lands before its banner does.
  const fc = new FakeFC({ bannerMs: 600 });
  const ac = new AbortController();
  setTimeout(() => ac.abort(), 150);
  await assert.rejects(runSession(fc, { ...FAST, signal: ac.signal }),
    (e) => e.name === "AbortError" && e.enteredCli === true && e.exitSent === true);
  assert.equal(fc.written.at(-1), "exit");
  assert.equal(fc.inCli, false, "the FC was told to leave CLI mode");
});

test("cancelled during the prompt's quiet window after the banner: exit is sent", async () => {
  const fc = new FakeFC();
  const ac = new AbortController();
  setTimeout(() => ac.abort(), 200);  // '#' at ~120 ms, banner at ~140 ms, prompt settles at ~260 ms
  await assert.rejects(runSession(fc, { ...FAST, signal: ac.signal }), (e) => e.name === "AbortError" && e.exitSent === true);
  assert.deepEqual(fc.written, ["#", "exit"]);
});

test("already cancelled (e.g. while the port was opening): nothing at all is sent", async () => {
  const fc = new FakeFC();
  const ac = new AbortController();
  ac.abort();
  await assert.rejects(runSession(fc, { ...FAST, signal: ac.signal }),
    (e) => e.name === "AbortError" && e.enteredCli === false && e.exitSent === false);
  assert.deepEqual(fc.written, []);
  assert.equal(fc.inCli, false);
});

test("exit that can't be written is reported, not claimed", async () => {
  const fc = new FakeFC({ bannerMs: 400 });
  const writable = fc.writable;
  let broken = false;
  const w = writable.getWriter();
  fc.writable = new WritableStream({ write: (chunk) => (broken ? Promise.reject(new Error("device lost")) : w.write(chunk)) });
  const ac = new AbortController();
  setTimeout(() => { broken = true; ac.abort(); }, 200);  // after '#' (sent at ~120 ms)
  await assert.rejects(runSession(fc, { ...FAST, signal: ac.signal }), (e) => e.name === "AbortError" && e.enteredCli && e.exitSent === false);
});

/** navigator.serial with one port wired to a FakeFC; records the port calls in order. */
function fakeNavigator(fc, { openError = null, openDelayMs = 0 } = {}) {
  const calls = [];
  const port = {
    get readable() { return fc.readable; },
    get writable() { return fc.writable; },
    async open(opts) {
      calls.push(["open", opts.baudRate]);
      if (openDelayMs) await new Promise((r) => setTimeout(r, openDelayMs));
      if (openError) throw openError;
    },
    async close() { calls.push(["close"]); },
    async forget() { calls.push(["forget"]); },
    getInfo: () => ({ usbVendorId: 0x0483, usbProductId: 0x5740 }),
  };
  return { calls, nav: { serial: { requestPort: async () => { calls.push(["requestPort"]); return port; } } } };
}

test("readFlightController closes the port and then forgets it, so no later script gets it without a prompt", async () => {
  const fc = new FakeFC({ pauseMs: 20 });
  const { calls, nav } = fakeNavigator(fc);
  const r = await readFlightController({ nav, win: { isSecureContext: true }, sessionOptions: FAST });
  assert.equal(r.description, "Betaflight 4.5.1 · SPEEDYBEEF405V4");
  assert.equal(r.exitSent, true);
  assert.deepEqual(calls.map((c) => c[0]), ["requestPort", "open", "close", "forget"]);
  assert.deepEqual(calls[1], ["open", 115200]);
});

test("readFlightController forgets the port when opening fails or the read is cancelled during open", async () => {
  const busy = fakeNavigator(new FakeFC(), { openError: new DOMException("Failed to open serial port.", "NetworkError") });
  await assert.rejects(readFlightController({ nav: busy.nav, win: { isSecureContext: true }, sessionOptions: FAST }),
    (e) => e instanceof SerialError && e.code === "busy" && e.enteredCli === false);
  assert.deepEqual(busy.calls.map((c) => c[0]), ["requestPort", "open", "forget"]);

  const fc = new FakeFC();
  const slow = fakeNavigator(fc, { openDelayMs: 150 });
  const ac = new AbortController();
  setTimeout(() => ac.abort(), 50);
  await assert.rejects(readFlightController({ nav: slow.nav, win: { isSecureContext: true }, signal: ac.signal, sessionOptions: FAST }),
    (e) => e.name === "AbortError" && e.enteredCli === false && e.exitSent === false);
  assert.deepEqual(fc.written, [], "nothing sent to the FC");
  assert.deepEqual(slow.calls.map((c) => c[0]), ["requestPort", "open", "close", "forget"]);
});
