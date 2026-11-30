// Checks the in-browser analyzer against the native one, in Node:
//   1. blackbox_decode.wasm (under node:wasi, and under the vendored browser shim the worker
//      uses) prints byte-identical CSV and stderr to the native decoder, for every log of the
//      sample files;
//   2. analyze_blackbox in Pyodide gives the native diagnosis (verdict, issue ids) and numbers;
//   3. sniff and analyze_cli give the native answers (CLI exactly).
// The hosted API is stubbed from the native index (rows in rowid order), and jsDelivr's
// GitHub mirror from the native firmware sources.
//
//   cd hosted/analyzer && npm ci && node test-node.mjs [--quick]
//
// Needs: a native install with data (PROPWASH_DATA, default ~/Library/Application Support/
// propwash: bin/blackbox_decode, propwash.db, sources/, samples/), the repo's .venv, and
// hosted/dist/site/analyzer/blackbox_decode.wasm (hosted/decoder/build-wasm.sh). Pyodide's
// packages are downloaded once into $PROPWASH_HOSTED_CACHE/pyodide-packages.

import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { closeSync, existsSync, mkdirSync, openSync, readFileSync, readdirSync, rmSync, statSync, copyFileSync } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, join, resolve } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { fileURLToPath, pathToFileURL } from "node:url";
import { WASI } from "node:wasi";
import { loadPyodide } from "pyodide";

const HERE = dirname(fileURLToPath(import.meta.url));
const REPO = resolve(HERE, "../..");
const DATA = process.env.PROPWASH_DATA || join(homedir(), "Library/Application Support/propwash");
const CACHE = process.env.PROPWASH_HOSTED_CACHE || (process.platform === "darwin"
  ? join(homedir(), "Library/Application Support/propwash/hosted-cache")
  : join(process.env.XDG_CACHE_HOME || join(homedir(), ".cache"), "propwash-hosted"));
const WASM = process.env.DECODER_WASM || join(REPO, "hosted/dist/site/analyzer/blackbox_decode.wasm");
const NATIVE = join(DATA, "bin/blackbox_decode");
const SAMPLES = join(DATA, "samples/blackbox");
const PYTHON = join(REPO, ".venv/bin/python");
const API = "https://api.test.invalid";
const QUICK = process.argv.includes("--quick");

let failures = 0;
const check = (ok, what) => {
  if (!ok) failures++;
  console.log(`  ${ok ? "ok  " : "FAIL"} ${what}`);
};
const secs = (ms) => `${(ms / 1000).toFixed(2)} s`;

for (const p of [WASM, NATIVE, SAMPLES, PYTHON, join(DATA, "propwash.db")]) {
  if (!existsSync(p)) throw new Error(`missing ${p} (see the header of this file)`);
}

// ------------------------------------------------------------------ the staged site
// Exactly what build_site.py publishes: copy_into(), plus the wasm.
const STAGE = join(CACHE, "test-site");
rmSync(STAGE, { recursive: true, force: true });
execFileSync(PYTHON, [join(HERE, "build_site_part.py"), STAGE], { stdio: "inherit" });
copyFileSync(WASM, join(STAGE, "analyzer/blackbox_decode.wasm"));
const core = await import(pathToFileURL(join(STAGE, "analyzer/core.js")).href);
const npmPyodide = JSON.parse(readFileSync(join(HERE, "node_modules/pyodide/package.json"), "utf8")).version;
check(core.PYODIDE_VERSION === npmPyodide, `worker's Pyodide (${core.PYODIDE_VERSION}) is the tested npm one (${npmPyodide})`);

const sampleFiles = readdirSync(SAMPLES).filter((f) => /\.(bbl|bfl|txt)$/i.test(f)).sort();
const START = Buffer.from("H Product:Blackbox flight data recorder by Nicholas Sherlock\n");
const logCount = (buf) => {
  let n = 0;
  for (let i = buf.indexOf(START); i >= 0; i = buf.indexOf(START, i + 1)) n++;
  return n;
};

// ------------------------------------------------------------------ 1. decoder output
const decodeArgs = (i) => ["--stdout", "--unit-flags", "raw", "--unit-vbat", "raw", "--index", String(i)];

function nativeDecode(file, i) {
  const p = spawnSync(NATIVE, [...decodeArgs(i), file], { maxBuffer: 1 << 30 });
  return { stdout: p.stdout, stderr: p.stderr };
}

const wasmModule = await WebAssembly.compile(readFileSync(WASM));
const scratch = join(CACHE, "test-scratch");
mkdirSync(scratch, { recursive: true });

function nodeWasiDecode(file, i) {
  const out = join(scratch, "stdout"), err = join(scratch, "stderr");
  const o = openSync(out, "w"), e = openSync(err, "w");
  const wasi = new WASI({ version: "preview1", args: ["blackbox_decode", ...decodeArgs(i), `/in/${basename(file)}`],
    preopens: { "/in": dirname(file) }, stdout: o, stderr: e, returnOnExit: true });
  wasi.start(new WebAssembly.Instance(wasmModule, wasi.getImportObject()));
  closeSync(o);
  closeSync(e);
  return { stdout: readFileSync(out), stderr: readFileSync(err) };
}

console.log("1. blackbox_decode.wasm vs native, every log of every sample (node:wasi)");
let logsChecked = 0, bytesChecked = 0;
for (const f of sampleFiles) {
  const file = join(SAMPLES, f);
  const n = logCount(readFileSync(file));
  let same = 0;
  for (let i = 1; i <= n; i++) {
    const a = nativeDecode(file, i), b = nodeWasiDecode(file, i);
    if (a.stdout.equals(b.stdout) && a.stderr.equals(b.stderr)) same++;
    else console.log(`    log ${i}: stdout ${a.stdout.length}/${b.stdout.length} bytes, equal ${a.stdout.equals(b.stdout)}; stderr equal ${a.stderr.equals(b.stderr)}`);
    bytesChecked += a.stdout.length;
  }
  logsChecked += n;
  check(same === n, `${f}: ${same}/${n} logs byte-identical`);
}
console.log(`  (${logsChecked} logs, ${(bytesChecked / 1e6).toFixed(0)} MB of CSV)`);

// ------------------------------------------------------------------ stubs: the hosted API, jsDelivr
const index = new DatabaseSync(join(DATA, "propwash.db"), { readOnly: true });
const requests = [];
async function stubFetch(url) {
  const u = new URL(url);
  requests.push(u.host + u.pathname + u.search);
  const json = (obj) => new Response(JSON.stringify(obj), { headers: { "content-type": "application/json" } });
  if (u.origin === API && u.pathname === "/api/params") {
    const rows = index.prepare("SELECT * FROM params WHERE firmware=? AND version=? ORDER BY rowid")
      .all(u.searchParams.get("firmware"), u.searchParams.get("version"));
    if (!rows.length) return new Response("not found", { status: 404 });
    const columns = Object.keys(rows[0]);
    return json({ columns, rows: rows.map((r) => columns.map((c) => r[c])) });
  }
  if (u.origin === API && u.pathname === "/api/params/versions") {
    const out = {};
    for (const r of index.prepare("SELECT firmware, version FROM params GROUP BY firmware, version ORDER BY MIN(rowid)").all()) {
      (out[r.firmware] ??= []).push(r.version);
    }
    return json(out);
  }
  const gh = u.host === "cdn.jsdelivr.net" && u.pathname.match(/^\/gh\/([^/]+)\/([^@/]+)@([^/]+)\/(.+)$/);
  if (gh) {
    const key = `${{ betaflight: "betaflight", inav: "inav" }[gh[2].toLowerCase()]}-${gh[3]}`;
    const p = join(DATA, "sources", key, gh[4]);
    return existsSync(p) ? new Response(readFileSync(p)) : new Response("not found", { status: 404 });
  }
  return new Response("unexpected request", { status: 599 });
}

// ------------------------------------------------------------------ the analyzer, through the protocol
const analyzer = new core.Analyzer({
  loadPyodide,
  pyodideOptions: { packageCacheDir: join(CACHE, "pyodide-packages") },
  asset: async (rel) => new Uint8Array(readFileSync(join(STAGE, "analyzer", rel))),
  fetch: stubFetch,
});
let nextId = 1;
async function call(msg) {
  const id = nextId++;
  const progress = [];
  let reply, transfer;
  await core.serve(analyzer, { id, ...msg }, (m, t) => {
    assert.equal(m.id, id);
    if ("progress" in m) progress.push(m.progress);
    else [reply, transfer] = [m, t];
  });
  return { ...reply, progress, transfer };
}
const fileMsg = (file) => {
  const b = readFileSync(file);
  return { bytes: b.buffer.slice(b.byteOffset, b.byteOffset + b.length), name: basename(file) };
};

console.log("\n2. Pyodide");
const t0 = performance.now();
const init = await call({ op: "init", apiBase: `${API}/` });
check(init.ok, `init: ${JSON.stringify(init.result ?? init.error)} (${secs(performance.now() - t0)} in this process)`);

// The worker's own decoder path (vendored shim, Sink fds), on a few logs incl. the multi-log file.
const shimLogs = [["bf451_speedybeef405_LOG00001.BFL", [1]], ["bf2025125_geprcf405_btfl_blackbox_log_20260831_023912_geprcf405.bbl", [1, 33, 66]],
  ["bf429_mambaf722_btfl_001.bbl", [1, 2, 3]], ["bf315_omnibusf4_good_tune.BBL", [1]]];
for (const [f, idxs] of shimLogs) {
  const file = join(SAMPLES, f);
  const fsPath = `/work/shim-test/${f}`;
  analyzer.py.FS.mkdirTree("/work/shim-test");
  analyzer.py.FS.writeFile(fsPath, readFileSync(file));
  let same = 0;
  let ms = 0;
  for (const i of idxs) {
    const a = nativeDecode(file, i);
    const t = performance.now();
    const b = analyzer._decode([...decodeArgs(i), fsPath], 1e6, true);
    ms += performance.now() - t;
    if (b.code === 0 && a.stdout.equals(Buffer.from(b.stdout)) && a.stderr.equals(Buffer.from(b.stderr))) same++;
  }
  analyzer.py.FS.unlink(fsPath);
  check(same === idxs.length, `shim decoder ${f} logs ${idxs}: ${same}/${idxs.length} byte-identical (${secs(ms)})`);
}

// ------------------------------------------------------------------ native reference runs
// One Python process for all jobs; each job's time is measured inside it.
const NATIVE_RUNNER = `
import json, math, sys, tempfile, time
from pathlib import Path
from propwash.tools import blackbox, cli_dump
from propwash.web.tools import _front, sniff_kind

def clean(x):
    if isinstance(x, float) and not math.isfinite(x): return None
    if isinstance(x, dict): return {str(k): clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)): return [clean(v) for v in x]
    return x

out = []
for j in json.load(sys.stdin):
    t = time.perf_counter()
    if j["op"] == "blackbox":
        with tempfile.TemporaryDirectory() as d:
            r = blackbox.analyze_blackbox(j["path"], j.get("log_index"), d)
            if isinstance(r.get("plots"), list): r["plots"] = [Path(p).name for p in r["plots"]]
    elif j["op"] == "cli":
        r = cli_dump.analyze(j["text"], j.get("version"))
        if "error" not in r: r = _front(r, ("file", "firmware", "declared_version", "validated_against", "findings"))
    else:
        head = open(j["path"], "rb").read(1024 * 1024)
        kind = sniff_kind(head)
        r = {"kind": kind, "logs": blackbox.list_logs(j["path"]) if kind == "blackbox" else None}
    out.append({"result": r, "s": time.perf_counter() - t})
print(json.dumps(clean(out), default=str))
`;
function native(jobs) {
  const p = spawnSync(PYTHON, ["-c", NATIVE_RUNNER], {
    input: JSON.stringify(jobs), maxBuffer: 1 << 30, cwd: REPO,
    env: { ...process.env, PROPWASH_DATA: DATA, PYTHONPATH: join(REPO, "src") },
  });
  if (p.status !== 0) throw new Error(`native runner failed:\n${p.stderr}`);
  return JSON.parse(p.stdout);
}

// ------------------------------------------------------------------ comparison
const NUM = /-?\d+(?:\.\d+)?(?:e[-+]?\d+)?/gi;
function diff(a, b, path = "", out = []) {
  if (typeof a === "number" && typeof b === "number") {
    if (Math.abs(a - b) > 2e-3 * Math.max(Math.abs(a), Math.abs(b)) + 1e-9) out.push({ path, a, b, kind: "number" });
  } else if (typeof a === "string" && typeof b === "string") {
    if (a !== b) out.push({ path, a, b, kind: a.replace(NUM, "#") === b.replace(NUM, "#") ? "number-in-text" : "text" });
  } else if (Array.isArray(a) && Array.isArray(b)) {
    if (a.length !== b.length) out.push({ path, a: `[${a.length}]`, b: `[${b.length}]`, kind: "shape" });
    for (let i = 0; i < Math.min(a.length, b.length); i++) diff(a[i], b[i], `${path}[${i}]`, out);
  } else if (a && b && typeof a === "object" && typeof b === "object") {
    for (const k of new Set([...Object.keys(a), ...Object.keys(b)])) {
      if (!(k in a) || !(k in b)) out.push({ path: `${path}.${k}`, a: k in a ? "present" : "absent", b: k in b ? "present" : "absent", kind: "shape" });
      else diff(a[k], b[k], `${path}.${k}`, out);
    }
  } else if (a !== b) {
    out.push({ path, a, b, kind: "type" });
  }
  return out;
}
const get = (o, path) => path.split(".").reduce((x, k) => x?.[k], o);
const KEY_NUMBERS = ["metadata.duration_s", "metadata.in_flight_s", "metadata.frames", "metadata.log_rate_hz",
  "metadata.pid_rate_hz", "logs_in_file", "log_index",
  ...["roll", "pitch", "yaw"].flatMap((ax) => [`gyro_noise.${ax}.filtered.rms_above_50hz`, `gyro_noise.${ax}.unfiltered.rms_above_50hz`,
    `gyro_noise.${ax}.filter_delay_ms`])];

// ------------------------------------------------------------------ 3a. analyze_blackbox
const bbJobs = (QUICK ? ["bf451_speedybeef405_LOG00001.BFL", "bf2025125_geprcf405_btfl_blackbox_log_20260831_023912_geprcf405.bbl",
  "bf431_kwadone_pd_06.bbl", "bf315_omnibusf4_good_tune.BBL"] : sampleFiles).map((f) => ({ f }));
bbJobs.push({ f: "bf2025125_geprcf405_btfl_blackbox_log_20260831_023912_geprcf405.bbl", log_index: 40 },
  { f: "bf4211_zeezf7_btfl_001.bbl", log_index: 2 }, { f: "bf429_mambaf722_btfl_001.bbl", log_index: 99 });
console.log(`\n3. analyze_blackbox, ${bbJobs.length} runs (native first, in one process)`);
const nat = native(bbJobs.map((j) => ({ op: "blackbox", path: join(SAMPLES, j.f), log_index: j.log_index ?? null })));
let softDiffs = 0, exactRuns = 0;
const noPaths = (o) => !JSON.stringify(o, (k, v) => (v instanceof Uint8Array ? null : v)).includes("/work/");
const timings = [];
for (const [k, j] of bbJobs.entries()) {
  const label = `${j.f}${j.log_index ? ` #${j.log_index}` : ""}`;
  const t = performance.now();
  const h = await call({ op: "analyze_blackbox", ...fileMsg(join(SAMPLES, j.f)), log_index: j.log_index ?? null });
  const ms = performance.now() - t;
  const n = nat[k].result;
  timings.push({ label, bytes: statSync(join(SAMPLES, j.f)).size, pyodide_s: ms / 1000, native_s: nat[k].s });
  if (n.error) {
    check(!h.ok && h.error === n.error && JSON.stringify(h.logs ?? null) === JSON.stringify(n.logs ?? null)
      && h.code === "analysis_failed", `${label}: same error and log list ("${n.error.slice(0, 60)}")`);
    continue;
  }
  if (!h.ok) {
    check(false, `${label}: ${h.error}`);
    continue;
  }
  const r = h.result;
  const plots = (r.plots ?? []).map((p) => p.name);
  const pngOk = (r.plots ?? []).every((p) => p.png instanceof Uint8Array && p.png[1] === 0x50 && p.png[2] === 0x4e)
    && (h.transfer ?? []).length === plots.length;
  const issues = (x) => (x.diagnosis?.issues ?? []).map((i) => i.id);
  const verdict = (x) => `${x.diagnosis?.verdict?.level}: ${x.diagnosis?.verdict?.title}`;
  const keyBad = KEY_NUMBERS.filter((p) => diff(get(n, p), get(r, p)).length);
  const rest = diff({ ...n, file: null, plots: null }, { ...r, file: null, plots: null });
  const exact = JSON.stringify({ ...n, file: null, plots: null }) === JSON.stringify({ ...r, file: null, plots: null });
  exactRuns += exact;
  const hard = rest.filter((d) => d.kind === "shape" || d.kind === "type" || d.kind === "text");
  softDiffs += rest.length;
  const ok = verdict(n) === verdict(r) && JSON.stringify(issues(n)) === JSON.stringify(issues(r))
    && JSON.stringify(n.findings.map((f) => [f.severity, f.area])) === JSON.stringify(r.findings.map((f) => [f.severity, f.area]))
    && JSON.stringify(n.logs ?? null) === JSON.stringify(r.logs ?? null)
    && JSON.stringify(n.plots) === JSON.stringify(plots) && pngOk && r.file === j.f && !keyBad.length && !hard.length
    && noPaths(r);
  check(ok, `${label}: ${verdict(r)} [${issues(r).join(", ")}]; ${exact ? "identical" : `${rest.length} leaf diffs`} (${secs(ms)} vs native ${nat[k].s.toFixed(2)} s)`);
  for (const d of [...keyBad.map((p) => ({ path: p, a: get(n, p), b: get(r, p), kind: "key" })), ...rest].slice(0, ok ? 3 : 12)) {
    console.log(`      ${d.kind} ${d.path}: native ${JSON.stringify(d.a)?.slice(0, 120)} | pyodide ${JSON.stringify(d.b)?.slice(0, 120)}`);
  }
}
console.log(`  (${exactRuns} results identical to native apart from file and plot bytes; ${softDiffs} leaf differences`
  + " in the rest, each a number within tolerance or a number inside text)");

// Not a log at all: the server's ToolInputError.
const junk = await call({ op: "analyze_blackbox", bytes: new TextEncoder().encode("hello").buffer, name: "x.bbl", log_index: null });
check(!junk.ok && junk.code === "unsupported_file" && noPaths(junk), `non-log: ${junk.code}: ${junk.error}`);

// ------------------------------------------------------------------ 3b. sniff
const sniffFiles = [join(SAMPLES, "bf429_mambaf722_btfl_001.bbl"), join(SAMPLES, "bf431_kwadone_pd_06.bbl"),
  join(DATA, "samples/ardupilot/copter_px4v2_nan_3.1.1.log"), join(DATA, "samples/ardupilot/pymavlink_test.BIN"),
  join(DATA, "samples/cli/air75_factory_4.5.txt"), join(SAMPLES, "SOURCES.md")].filter(existsSync);
console.log("\n4. sniff");
const natSniff = native(sniffFiles.map((path) => ({ op: "sniff", path })));
for (const [k, f] of sniffFiles.entries()) {
  const h = await call({ op: "sniff", ...fileMsg(f) });
  check(h.ok && JSON.stringify(h.result) === JSON.stringify(natSniff[k].result),
    `${basename(f)}: ${h.result?.kind}, ${h.result?.logs?.length ?? "no"} logs`);
}

// ------------------------------------------------------------------ 3c. analyze_cli
const H45 = "# version\n# Betaflight / STM32F7X2 (S7X2) 4.5.1 Oct 20 2024 / 12:00:00 (77d01ba) MSP API: 1.46\n";
const cliCases = [
  ["planted 4.5 diff", `${H45}aux 0 0 0 1700 2100 0 0\naux 1 13 1 1300 2100 0 0\nserial 20 1 115200 57600 0 115200\n`
    + "serial 0 64 115200 57600 0 115200\nserial 1 1 115200 57600 0 115200\nset dshot_bidir = OFF\nset rpm_filter_harmonics = 3\n"
    + "set dyn_notch_count = 0\nset osd_displayport_device = MSP\nset gyro_lpf1_static_hz = 5000\nprofile 1\nset p_roll = 50\n", null],
  ["typos (every 4.5 table + suggestions)", `${H45}aux 0 0 0 1700 2100 0 0\nset dyn_notch_widht = 5\nset gyro_lowpass_hz = 100\nset motor_pwm_protocl = DSHOT600\n`, null],
  ["version override", `${H45}set dshot_bidir = ON\nset motor_pwm_protocol = DSHOT300\n`, "4.4"],
  ["2025.12 diff", "# version\n# Betaflight / STM32H743 (SH74) 2025.12.2 Mar 2 2026 / 10:00:00 (abc1234) MSP API: 1.47\n"
    + "aux 0 0 0 1700 2100 0 0\nserial 51 64 115200 57600 0 115200\nset failsafe_procedure = GPS-RESCUE\n", null],
  ["iNav diff", "# version\n# INAV/MATEKF405 8.0.1 Dec 12 2024 / 10:00:00 (abc1234)\n# GCC-13.2.1\n"
    + "aux 0 0 0 1700 2100\nserial 2 2 115200 115200 0 115200\nset failsafe_procedure = RTH\nset platform_type = MULTIROTOR\n", null],
  ["unknown version", "# version\n# Betaflight / STM32F405 (S405) 4.2.11 Oct 20 2021 / 12:00:00 (abc) MSP API: 1.43\nset p_roll = 40\n", null],
  ["no version", "set p_roll = 40\n", null],
];
const air75 = join(DATA, "samples/cli/air75_factory_4.5.txt");
if (existsSync(air75)) cliCases.unshift(["air75_factory_4.5.txt", readFileSync(air75, "utf8"), null]);
console.log("\n5. analyze_cli");
const natCli = native(cliCases.map(([, text, version]) => ({ op: "cli", text, version })));
for (const [k, [label, text, version]] of cliCases.entries()) {
  const before = requests.length;
  const h = await call({ op: "analyze_cli", text, version });
  const n = natCli[k].result;
  const fetched = requests.slice(before).length;
  if (n.error) {
    check(!h.ok && h.error === n.error, `${label}: same error (${n.error.slice(0, 70)})`);
  } else {
    const d = diff(n, h.result ?? {});
    check(h.ok && !d.length, `${label}: ${h.result?.findings?.length ?? h.error} findings, identical (${fetched} fetches)`);
    for (const x of d.slice(0, 8)) console.log(`      ${x.kind} ${x.path}: native ${JSON.stringify(x.a)?.slice(0, 100)} | pyodide ${JSON.stringify(x.b)?.slice(0, 100)}`);
  }
}
const bad = await call({ op: "analyze_cli", text: `${H45}set p_roll = 40\n`, version: "../4.5" });
check(!bad.ok && bad.code === "invalid_request", `bad version argument: ${bad.code}: ${bad.error}`);
const unknownOp = await call({ op: "frobnicate" });
check(!unknownOp.ok && unknownOp.code === "invalid_request", `unknown op: ${unknownOp.error}`);

// The stub's jsDelivr answers are the native checkout's files; check one against the real mirror.
try {
  const live = await fetch("https://cdn.jsdelivr.net/gh/betaflight/betaflight@4.5.5/src/main/msp/msp_box.c");
  const local = readFileSync(join(DATA, "sources/betaflight-4.5.5/src/main/msp/msp_box.c"));
  check(live.ok && Buffer.from(await live.arrayBuffer()).equals(local), "jsDelivr's betaflight@4.5.5 msp_box.c is the native source file");
} catch (e) {
  console.log(`  skip jsDelivr check (${e.message})`);
}

// ------------------------------------------------------------------ summary
console.log("\nTimings (analyze_blackbox incl. plots and diagnosis; Pyodide after init):");
for (const t of timings.sort((a, b) => b.bytes - a.bytes).slice(0, QUICK ? 4 : 6)) {
  console.log(`  ${(t.bytes / 1e6).toFixed(1).padStart(5)} MB  pyodide ${t.pyodide_s.toFixed(2).padStart(6)} s  native ${t.native_s.toFixed(2).padStart(6)} s  ${t.label}`);
}
const pkgDir = join(CACHE, "pyodide-packages");
const lock = JSON.parse(readFileSync(join(HERE, "node_modules/pyodide/pyodide-lock.json"), "utf8"));
const loaded = Object.keys(analyzer.py.loadedPackages);
const byName = new Map(Object.entries(lock.packages).flatMap(([k, v]) => [[k, v], [v.name, v]]));
const unknown = loaded.filter((p) => !byName.has(p));
if (unknown.length) console.log(`  (not in the lock file: ${unknown.join(", ")})`);
const wheelBytes = loaded.filter((p) => byName.has(p))
  .reduce((s, p) => s + statSync(join(pkgDir, byName.get(p).file_name)).size, 0);
const coreFiles = ["pyodide.mjs", "pyodide.asm.mjs", "pyodide.asm.wasm", "python_stdlib.zip", "pyodide-lock.json"];
const coreBytes = coreFiles.reduce((s, f) => s + statSync(join(HERE, "node_modules/pyodide", f)).size, 0);
const siteBytes = (function walk(d) {
  return readdirSync(d, { withFileTypes: true }).reduce((s, e) => s + (e.isDirectory() ? walk(join(d, e.name)) : statSync(join(d, e.name)).size), 0);
})(join(STAGE, "analyzer"));
console.log(`First load: Pyodide core ${(coreBytes / 1e6).toFixed(1)} MB + ${loaded.length} packages ${(wheelBytes / 1e6).toFixed(1)} MB`
  + ` (${loaded.sort().join(", ")}) + analyzer files ${(siteBytes / 1e6).toFixed(2)} MB, before HTTP compression`);
console.log(`API/CDN requests made: ${requests.length}`);
index.close();
rmSync(scratch, { recursive: true, force: true });
console.log(failures ? `\n${failures} FAILED` : "\nall passed");
process.exit(failures ? 1 : 0);
