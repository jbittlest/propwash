/**
 * Read a Betaflight/iNav flight controller's CLI over Web Serial (Chromium, secure context).
 *
 * The server has no USB, so the browser does what src/propwash/tools/fc_serial.py does for
 * the MCP server: same read-only allowlist, same prompt detection, same `exit` at the end
 * (which reboots the FC without saving, as the Configurator does). The prompt check needs
 * the "\n# " tail *and* a quiet line: comment lines inside a `diff all` also start with
 * "# ", and a read can end right after one.
 *
 * Everything except readFlightController() is free of browser objects so it can be tested
 * in Node; runSession() only needs Web Streams `readable`/`writable`, so a fake FC can
 * drive it.
 */

// Identical to READ_ONLY in src/propwash/tools/fc_serial.py; tests/js/serial.test.mjs
// compares the two sources, so change both together.
export const READ_ONLY = new RegExp(
  "^(version|status|tasks|diff( all| master| profile| rates| hardware)?( bare)?|" +
  "dump( all| master| profile| rates| hardware)?( bare)?|get( [a-z0-9_]*)?|resource( show( all)?)?|" +
  "serial|feature|aux|mixer|mmix|smix|timer( show)?|dma( show)?|motor|vtxtable|help|" +
  "board_name|manufacturer_id|mcu_id|rxrange|beeper( list)?|batch)$");

export const DEFAULT_COMMANDS = Object.freeze(["version", "diff all"]);
export const BAUD_RATE = 115200;
export const PROMPT_SETTLE_MS = 300;
export const COMMAND_TIMEOUT_MS = 60_000;
export const BANNER_TIMEOUT_MS = 5_000;

// USB vendor ids from fc_serial.FC_USB_IDS, used to narrow the browser's port chooser.
export const FC_USB_VENDOR_IDS = Object.freeze([0x0483, 0x2e3c, 0x1209, 0x2dae, 0x26ac, 0x3162, 0x1fc9, 0x10c4, 0x0403]);

export class SerialError extends Error {
  constructor(code, message) {
    super(message);
    this.name = "SerialError";
    this.code = code;
  }
}

/** Normalized form of a command as it will be sent, or null if it isn't read-only. */
export function normalizeCommand(command) {
  if (typeof command !== "string") return null;
  const c = command.trim().toLowerCase();
  return READ_ONLY.test(c) ? c : null;
}

export function isReadOnly(command) {
  return normalizeCommand(command) !== null;
}

export function endsWithPrompt(text) {
  return text.endsWith("\n# ");  // also covers "\r\n# "
}

export function promptReady(text, quietMs, settleMs = PROMPT_SETTLE_MS) {
  return endsWithPrompt(text) && quietMs >= settleMs;
}

/** Strip the echoed command, CRLFs and the trailing prompt from one command's output. */
export function cleanOutput(command, raw) {
  let text = raw.replace(/\r\n?/g, "\n").replace(/^\n+/, "");
  if (text.startsWith(command)) text = text.slice(command.length);
  text = text.replace(/^\n+/, "").trimEnd();
  if (text.endsWith("#")) text = text.slice(0, -1).trimEnd();
  return text;
}

const HEADER = /^#\s*(Betaflight|INAV|Cleanflight|Emuflight)\s*\/\s*(\S+)(?:\s*\((\w+)\))?\s+(\d+\.\d+\.\d+)/im;

/** Firmware, target, version and board name from `version` or `diff all` output. */
export function parseVersion(text) {
  const m = HEADER.exec(text || "");
  const board = /\bboard_name:?\s+([A-Za-z0-9_-]+)/.exec(text || "")?.[1] ?? null;
  if (!m) return { firmware: null, target: null, version: null, board };
  const firmware = m[1].toUpperCase() === "INAV" ? "INAV" : m[1];
  return { firmware, target: m[2], version: m[4], board };
}

/** Short "Betaflight 4.5.1 · SPEEDYBEEF7V3" description for the attachment name. */
export function describeRead(outputs) {
  const all = Object.values(outputs || {}).join("\n");
  const v = parseVersion(all);
  if (v.firmware) return [`${v.firmware} ${v.version}`, v.board || v.target].filter(Boolean).join(" · ");
  const first = (outputs?.version || "").split("\n").map((l) => l.replace(/^#\s*/, "").trim()).find(Boolean);
  return first ? first.slice(0, 80) : "unknown firmware";
}

/**
 * One text for analyze_cli_dump: `version` and diff/dump output verbatim (the same
 * `version + "\n" + diff` the MCP tool builds), any other command's output as comments
 * so the dump parser skips it.
 */
export function buildCliText(outputs) {
  const parts = [];
  for (const [cmd, out] of Object.entries(outputs || {})) {
    if (cmd === "version" || cmd.startsWith("diff") || cmd.startsWith("dump")) {
      parts.push(out);
    } else {
      parts.push([`# ${cmd}`, ...out.split("\n").map((l) => `# ${l}`)].join("\n"));
    }
  }
  return parts.join("\n\n").trim() + "\n";
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function abortError() {
  return new DOMException("The read was cancelled.", "AbortError");
}

/**
 * Run read-only CLI commands over an already-open port ({readable, writable}).
 * Resolves to {outputs, incomplete, banner, exitSent}; `incomplete` lists commands whose
 * prompt never came back (their output may be cut short).
 *
 * Betaflight enters CLI mode on the '#' itself, before it prints anything, so once '#' may
 * have gone out, `exit` is sent however the session ends (cancel, error, no banner yet).
 * A rejection carries `enteredCli` (whether '#' may have been sent) and `exitSent`, so the
 * UI can tell the pilot whether the FC was left in CLI mode.
 */
export async function runSession(port, {
  commands = DEFAULT_COMMANDS, onStatus = () => {}, signal, exit = true,
  settleMs = PROMPT_SETTLE_MS, commandTimeoutMs = COMMAND_TIMEOUT_MS, bannerTimeoutMs = BANNER_TIMEOUT_MS,
} = {}) {
  const normalized = commands.map(normalizeCommand);
  const bad = commands.filter((_, i) => normalized[i] === null);
  if (bad.length) {
    throw new SerialError("not_read_only", `Refusing non-read-only command(s): ${bad.join(", ")}. ` +
      "Only reads like version, status, diff [all], dump [all], get, resource, serial, feature, aux are allowed.");
  }
  if (signal?.aborted) throw Object.assign(abortError(), { enteredCli: false, exitSent: false });
  // Latin-1 (windows-1252 in WHATWG terms) maps every byte to one character, like the
  // Python side's decode("latin-1"), so a chunk boundary can never split a character.
  const decoder = new TextDecoder("latin1");
  const encoder = new TextEncoder();
  const reader = port.readable.getReader();
  const writer = port.writable.getWriter();
  let buf = "";
  let lastByte = Date.now();
  let closed = false;
  let readError = null;

  const pump = (async () => {
    try {
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        if (value && value.length) {
          buf += decoder.decode(value, { stream: true });
          lastByte = Date.now();
        }
      }
    } catch (e) {
      readError = e;
    } finally {
      closed = true;
    }
  })();

  const send = (s) => writer.write(encoder.encode(s));
  const poll = Math.max(10, Math.min(50, Math.floor(settleMs / 4)));

  async function waitPrompt(timeoutMs) {
    const start = Date.now();
    for (;;) {
      if (signal?.aborted) throw abortError();
      if (promptReady(buf, Date.now() - lastByte, settleMs)) return { text: buf, complete: true };
      if (closed) return { text: buf, complete: false, error: readError };
      if (Date.now() - start >= timeoutMs) return { text: buf, complete: false };
      await sleep(poll);
    }
  }

  const outputs = {};
  const incomplete = [];
  let banner = "";
  let enteredCli = false;
  let exitSent = false;
  let failure = null;
  try {
    onStatus({ step: "enter" });
    // Betaflight/iNav treat '#' as a *pending* CLI request and only enter the CLI after
    // 100 ms with no further input; 4.3/4.4 also cancel it when any later byte arrives.
    // So: let the USB link settle, send a bare '#' (as the Configurator does), never
    // "#\r\n", and send it once more if the banner doesn't come.
    await sleep(settleMs);
    if (signal?.aborted) throw abortError();  // nothing sent yet: leave the FC alone
    buf = "";
    enteredCli = true;  // set before the write: a write that fails may still have sent bytes
    let b = null;
    for (let attempt = 0; attempt < 2; attempt++) {
      await send("#");
      b = await waitPrompt(attempt === 0 ? Math.min(bannerTimeoutMs, 1500 + settleMs) : bannerTimeoutMs);
      if (b.complete || b.error || closed || /CLI|# $/.test(b.text)) break;
    }
    banner = b.text;
    if (!banner.includes("CLI") && !banner.includes("#")) {
      const got = banner.length ? `It sent ${banner.length} byte(s) that weren't a CLI banner.` : "It sent nothing back.";
      throw new SerialError("no_cli", `No CLI prompt. ${got} Close Betaflight/iNav Configurator and anything ` +
        "else using the port, unplug and replug the flight controller, and try again. " +
        "(ArduPilot has no CLI; use Mission Planner or QGroundControl to save its parameters.)");
    }
    for (const cmd of normalized) {
      onStatus({ step: "command", command: cmd });
      buf = "";
      await send(cmd + "\r\n");
      const r = await waitPrompt(commandTimeoutMs);
      outputs[cmd] = cleanOutput(cmd, r.text);
      if (!r.complete) {
        incomplete.push(cmd);
        if (r.error || closed) break;  // port went away: nothing more will arrive
      }
    }
  } catch (e) {
    failure = e;
    throw e;
  } finally {
    if (exit && enteredCli) {
      onStatus({ step: "exit" });
      try {
        await send("exit\r\n");  // reboots without saving
        exitSent = true;
        await sleep(200);
      } catch { /* the FC may already be gone */ }
    }
    try { await reader.cancel(); } catch { /* already closed */ }
    try { reader.releaseLock(); } catch { /* pending read */ }
    try { writer.releaseLock(); } catch { /* pending write */ }
    await pump;
    if (failure && typeof failure === "object" && Object.isExtensible(failure)) Object.assign(failure, { enteredCli, exitSent });
  }
  return { outputs, incomplete, banner, exitSent };
}

/** Whether this page can use Web Serial, and why not. */
export function serialSupport(nav = globalThis.navigator, win = globalThis.window) {
  if (nav && "serial" in nav) return { ok: true };
  if (win && win.isSecureContext === false) {
    return {
      ok: false, reason: "insecure",
      message: "USB access needs a secure page. Open propwash over https://, or at http://localhost " +
        "if it runs on this computer.",
    };
  }
  return {
    ok: false, reason: "unsupported",
    message: "This browser has no Web Serial. Desktop Chrome, Edge and other Chromium browsers do; " +
      "Safari and Firefox don't. You can still paste the output of `diff all` from the " +
      "Configurator's CLI tab.",
  };
}

function openError(e) {
  const msg = String(e?.message || e);
  if (e?.name === "NetworkError" || /open/i.test(msg)) {
    return new SerialError("busy", "Couldn't open the port. Close Betaflight/iNav Configurator " +
      "(or anything else connected to the flight controller) and try again.");
  }
  if (e?.name === "SecurityError") {
    return new SerialError("blocked", "The browser blocked USB access for this page.");
  }
  return new SerialError("open_failed", `Couldn't open the port: ${msg}`);
}

/**
 * Ask for a port, read it, close it and give up the permission. Must be called from a user
 * gesture (the port chooser requires one), before any other await. Resolves to null if the
 * user closes the chooser without picking a port.
 *
 * Chrome would otherwise remember the grant for this origin, and navigator.serial.getPorts()
 * would hand the port, without a prompt, to any later script on the origin (another app on
 * the same localhost port, say), which the allowlist here can't stop from writing to it.
 * Every read asks for the port again anyway, so forgetting it costs nothing.
 */
export async function readFlightController({
  commands = DEFAULT_COMMANDS, showAll = false, onStatus = () => {}, signal,
  nav = globalThis.navigator, win = globalThis.window, sessionOptions = {},
} = {}) {
  const support = serialSupport(nav, win);
  if (!support.ok) throw new SerialError(support.reason, support.message);
  let port;
  try {
    port = await nav.serial.requestPort(
      showAll ? {} : { filters: FC_USB_VENDOR_IDS.map((usbVendorId) => ({ usbVendorId })) });
  } catch (e) {
    if (e?.name === "NotFoundError" || e?.name === "AbortError") return null;
    throw openError(e);
  }
  try {
    onStatus({ step: "open" });
    try {
      await port.open({ baudRate: BAUD_RATE, bufferSize: 1 << 16 });
    } catch (e) {
      throw Object.assign(openError(e), { enteredCli: false, exitSent: false });
    }
    try {
      const result = await runSession(port, { ...sessionOptions, commands, onStatus, signal });
      const info = port.getInfo?.() ?? {};
      return { ...result, text: buildCliText(result.outputs), description: describeRead(result.outputs), usb: info };
    } finally {
      try { await port.close(); } catch { /* the FC reboots on exit and drops off USB */ }
    }
  } finally {
    try { await port.forget?.(); } catch { /* older Chrome: the grant stays until revoked in site settings */ }
  }
}
