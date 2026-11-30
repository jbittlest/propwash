// The in-browser analyzer: propwash's blackbox analyzer, blackbox doctor and CLI-dump
// analyzer running in Pyodide, with Betaflight's blackbox_decode compiled to WebAssembly.
//
// worker.js wires this into a Web Worker; test-node.mjs runs the same code in Node against
// the native analyzer. Nothing here is browser- or Node-specific: Pyodide, the site's own
// files (py/, blackbox_decode.wasm) and the network are all passed in.
//
// Protocol (serve): requests {id, op, ...}; replies {id, ok: true, result} or
// {id, ok: false, error, code?, logs?}, with {id, progress: "text"} while a request runs.
// Requests run one at a time, in the order they arrive.
//   init             {apiBase}                       -> {pyodide, python, packages, load_s}
//   sniff            {bytes: ArrayBuffer, name}      -> {kind, logs}
//   analyze_blackbox {bytes, name, log_index?}       -> analyze_blackbox()'s dict
//   analyze_cli      {text, version?}                -> the server's analyze_cli_dump result
// The results are what the web server's /api/upload and /api/analyze return, except that a
// blackbox result's plots are [{name, png: Uint8Array}] (the buffers are transferred) and its
// file is the name the visitor picked. A failed analysis (bad log_index, no header, an
// unsupported dump) is ok: false with the analyzer's message; code mirrors the server's error
// code (analysis_failed, unsupported_file, too_many_logs, too_large, invalid_request) and logs,
// when present, lists the file's logs so another can be picked, as the server's 422 does.
// "init" may be skipped: the first request starts loading.

import { Fd, File, Inode, OpenFile, PreopenDirectory, WASI, wasi as W } from "./vendor/browser_wasi_shim/index.js";

export const PYODIDE_VERSION = "314.0.8"; // Python 3.14.2, numpy 2.4.6, scipy 1.18.0, matplotlib 3.10.8
export const PYODIDE_URL = `https://cdn.jsdelivr.net/pyodide/v${PYODIDE_VERSION}/full/`;
export const PACKAGES = ["numpy", "scipy", "matplotlib"];
const PY_DIR = "/home/pyodide/py"; // the site's py/ tree, on sys.path

export class AnalyzerError extends Error {
  constructor(message, { code, logs } = {}) {
    super(message);
    this.code = code;
    this.logs = logs;
  }
}

class DecoderTimeout extends Error {}

// stdout/stderr for the decoder: collects what it writes. A regular file to wasi-libc, so stdout
// is fully buffered (a tty would be line-buffered: a call into JS per CSV line). The shim's own
// OpenFile grows by copying on every write, which is quadratic over a 60 MB CSV.
class Sink extends Fd {
  constructor(keep, deadline) {
    super();
    this.ino = Inode.issue_ino();
    this.keep = keep;
    this.deadline = deadline;
    this.chunks = [];
    this.size = 0;
  }

  fd_write(data) {
    // The reference decoder can spin forever on some corrupt files (hence the server's timeout).
    // Checked on output only: a loop that prints nothing needs the page to terminate the worker.
    if (performance.now() > this.deadline) throw new DecoderTimeout();
    if (this.keep) this.append(data); // the shim hands over a copy
    return { ret: 0, nwritten: data.byteLength };
  }

  fd_fdstat_get() {
    return { ret: 0, fdstat: new W.Fdstat(W.FILETYPE_REGULAR_FILE, 0) };
  }

  fd_filestat_get() {
    return { ret: 0, filestat: new W.Filestat(this.ino, W.FILETYPE_REGULAR_FILE, BigInt(this.size)) };
  }

  append(data) {
    this.chunks.push(data);
    this.size += data.byteLength;
  }

  bytes() {
    const out = new Uint8Array(this.size);
    let at = 0;
    for (const c of this.chunks) {
      out.set(c, at);
      at += c.byteLength;
    }
    this.chunks = [];
    return out;
  }
}

const utf8 = new TextDecoder();

export class Analyzer {
  /**
   * @param {object} o
   * @param {(options: object) => Promise<any>} o.loadPyodide  Pyodide's loadPyodide
   * @param {object} [o.pyodideOptions]  passed to loadPyodide (indexURL, packageCacheDir, ...)
   * @param {(rel: string) => Promise<Uint8Array>} o.asset  a file of the site's analyzer/ dir
   * @param {typeof fetch} [o.fetch]  for the settings API and the firmware source files
   */
  constructor({ loadPyodide, pyodideOptions = {}, asset, fetch = globalThis.fetch.bind(globalThis) }) {
    this.loadPyodide = loadPyodide;
    this.pyodideOptions = pyodideOptions;
    this.asset = asset;
    this.fetch = fetch;
    this.apiBase = null;
    this.ready = null;
    this.queue = Promise.resolve();
    this.progress = () => {};
    this.tables = new Set(); // "firmware@version" fetched from the API
    this.versions = null;
  }

  // ------------------------------------------------------------------ loading

  setApiBase(apiBase) {
    if (apiBase) this.apiBase = String(apiBase).replace(/\/+$/, "");
  }

  load() {
    // A failed load (the CDN unreachable, say) is retried by the next request.
    this.ready ??= this._load().catch((e) => {
      this.ready = null;
      throw e;
    });
    return this.ready;
  }

  async _load() {
    const t0 = performance.now();
    this.progress(`Loading Python (Pyodide ${PYODIDE_VERSION})…`);
    const [py, index, decoder] = await Promise.all([
      this.loadPyodide({ ...this.pyodideOptions }),
      this.asset("py/index.json").then((b) => JSON.parse(utf8.decode(b))),
      this.asset("blackbox_decode.wasm").then((b) => WebAssembly.compile(b)),
    ]);
    this.py = py;
    this.decoder = decoder;
    this.progress(`Loading ${PACKAGES.join(", ")}…`);
    await py.loadPackage(PACKAGES, { messageCallback: () => {}, errorCallback: (m) => console.warn(m) });
    this.progress("Loading the analyzer…");
    const bodies = await Promise.all(index.files.map((f) => this.asset(`py/${f}`)));
    index.files.forEach((f, i) => {
      const path = `${PY_DIR}/${f}`;
      py.FS.mkdirTree(path.slice(0, path.lastIndexOf("/")));
      py.FS.writeFile(path, bodies[i]);
    });
    py.registerJsModule("_propwash_js", { decode: (args, timeout, keep) => this._decode(args, timeout, keep) });
    py.runPython(`import sys; sys.path.insert(0, ${JSON.stringify(PY_DIR)})`);
    this.glue = py.pyimport("hosted_analyzer");
    // The analyzer imports pyplot only when it draws; doing it now keeps that off the first analysis.
    py.runPython("import matplotlib; matplotlib.use('Agg'); import matplotlib.pyplot");
    return {
      pyodide: py.version,
      python: py.runPython("import sys; sys.version.split()[0]"),
      packages: PACKAGES,
      load_s: Math.round(performance.now() - t0) / 1000,
    };
  }

  // Requests run one at a time: Python is single-threaded, and one decoded log is plenty of memory.
  run(progress, fn) {
    const job = this.queue.then(async () => {
      this.progress = progress;
      try {
        await this.load();
        return await fn();
      } finally {
        this.progress = () => {};
      }
    });
    this.queue = job.catch(() => {});
    return job;
  }

  // ------------------------------------------------------------------ the decoder

  // Called from Python (hosted_analyzer.run_decoder) with blackbox_decode's arguments, the
  // log's path in Pyodide's filesystem last. Runs the WebAssembly decoder synchronously.
  _decode(args, timeoutS, keepStdout) {
    const argv = Array.from(args);
    const path = argv[argv.length - 1];
    const slash = path.lastIndexOf("/");
    const dir = path.slice(0, slash) || "/";
    const at = argv.indexOf("--index");
    if (at >= 0) this.progress(`Decoding log ${argv[at + 1]}…`);
    const deadline = performance.now() + timeoutS * 1000;
    const out = new Sink(keepStdout, deadline);
    const err = new Sink(true, deadline);
    const log = new File(this.py.FS.readFile(path), { readonly: true });
    const fds = [new OpenFile(new File(new Uint8Array(0))), out, err,
      new PreopenDirectory(dir, new Map([[path.slice(slash + 1), log]]))];
    const wasi = new WASI(["blackbox_decode", ...argv], [], fds, { debug: false }); // its default logs every call
    let code = 0;
    let timedOut = false;
    try {
      code = wasi.start(new WebAssembly.Instance(this.decoder, { wasi_snapshot_preview1: wasi.wasiImport }));
    } catch (e) {
      if (e instanceof DecoderTimeout) {
        timedOut = true;
      } else { // a trap: abort(), an out-of-bounds read on a corrupt log. Like a crashed process.
        code = -1;
        err.append(new TextEncoder().encode(`\nblackbox_decode.wasm stopped: ${e}\n`));
      }
    }
    return { code, timedOut, stdout: out.bytes(), stderr: err.bytes() };
  }

  // ------------------------------------------------------------------ settings tables

  async _getJSON(path) {
    if (!this.apiBase) throw new Error("the settings API isn't configured (init without apiBase)");
    const r = await this.fetch(`${this.apiBase}${path}`);
    if (r.status === 404) return null;
    if (!r.ok) throw new Error(`the settings API answered ${r.status} for ${path}`);
    return await r.text();
  }

  async _loadTable(firmware, version) {
    const key = `${firmware}@${version}`;
    if (this.tables.has(key)) return;
    this.progress(`Loading the ${firmware} ${version} settings table…`);
    const q = new URLSearchParams({ firmware, version });
    const body = await this._getJSON(`/api/params?${q}`);
    this.glue.load_params(firmware, version, body ?? "");
    this.tables.add(key);
  }

  async _versions() {
    this.versions ??= this._getJSON("/api/params/versions").then((b) => JSON.parse(b ?? "{}"))
      .catch((e) => { this.versions = null; throw e; });
    return await this.versions;
  }

  // ------------------------------------------------------------------ requests

  _upload(bytes, name) {
    if (!(bytes instanceof ArrayBuffer || ArrayBuffer.isView(bytes))) {
      throw new AnalyzerError("bytes must be an ArrayBuffer", { code: "invalid_request" });
    }
    const path = this.glue.new_upload(String(name ?? ""));
    this.py.FS.writeFile(path, bytes instanceof ArrayBuffer ? new Uint8Array(bytes) : bytes);
    return path;
  }

  _reply(json) {
    const r = JSON.parse(json);
    if (r.error) throw new AnalyzerError(r.error, r);
    return r;
  }

  async sniff(bytes, name) {
    const path = this._upload(bytes, name);
    try {
      return { result: this._reply(this.glue.sniff(path)) };
    } finally {
      this.glue.discard(path);
    }
  }

  async analyzeBlackbox(bytes, name, logIndex) {
    if (logIndex != null && !(Number.isInteger(logIndex) && logIndex >= 1)) {
      throw new AnalyzerError("log_index must be a whole number from 1", { code: "invalid_request" });
    }
    const idx = logIndex ?? undefined; // undefined is Python's None (null would be jsnull)
    const path = this._upload(bytes, name);
    try {
      // The doctor checks its CLI against the log's release table. Without it the analysis
      // still runs, as on a server with no index, and says the CLI is unchecked.
      let tableError;
      for (const [fw, v] of JSON.parse(this.glue.blackbox_needs(path, idx)).params) {
        try {
          await this._loadTable(fw, v);
        } catch (e) {
          tableError = e.message;
        }
      }
      this.progress("Analyzing…");
      const r = this._reply(this.glue.analyze_blackbox(path, String(name ?? ""), idx, tableError));
      const plots = r.plots.map(([plot, p]) => ({ name: plot, png: this.py.FS.readFile(p) }));
      if (plots.length) r.result.plots = plots;
      return { result: r.result, transfer: plots.map((p) => p.png.buffer) };
    } finally {
      this.glue.discard(path);
    }
  }

  async analyzeCli(text, version) {
    if (typeof text !== "string") throw new AnalyzerError("text must be a string", { code: "invalid_request" });
    const v = version ?? undefined;
    // Ask what's missing, fetch it, ask again: the release's table and its source files, then
    // (only for a setting that table lacks) every other release of the firmware.
    for (let round = 0; round < 3; round++) {
      const needs = JSON.parse(this.glue.cli_needs(text, v));
      if (!needs.params?.length && !needs.all_versions && !needs.sources?.length) break;
      try {
        const todo = [...(needs.params ?? [])];
        if (needs.all_versions) {
          for (const ver of (await this._versions())[needs.all_versions] ?? []) todo.push([needs.all_versions, ver]);
        }
        for (const [fw, ver] of todo) await this._loadTable(fw, ver);
      } catch (e) {
        throw new AnalyzerError(`Couldn't load the settings table: ${e.message}`, { code: "index_missing" });
      }
      if (needs.all_versions) this.glue.loaded_all(needs.all_versions);
      await Promise.all((needs.sources ?? []).map((s) => this._source(s)));
    }
    this.progress("Analyzing…");
    return { result: this._reply(this.glue.analyze_cli(text, v)).result };
  }

  // A firmware source file cli_dump reads (mode names, serial functions), from jsDelivr's
  // mirror of the release tag. Without it modes would show as "box 0" and the ARM check would
  // misfire, so a failure fails the analysis rather than giving a wrong answer.
  async _source({ path, url }) {
    this.progress(`Loading ${url.split("/gh/")[1] ?? url}…`);
    let r;
    try {
      r = await this.fetch(url);
    } catch (e) {
      r = { ok: false, status: e.message };
    }
    if (!r.ok) {
      throw new AnalyzerError(`Couldn't load the firmware source file ${url} (${r.status}), which names the `
        + "modes and serial functions in a dump.", { code: "index_missing" });
    }
    const body = new Uint8Array(await r.arrayBuffer());
    this.py.FS.mkdirTree(path.slice(0, path.lastIndexOf("/")));
    this.py.FS.writeFile(path, body);
  }
}

function errorMessage(e) {
  if (e instanceof AnalyzerError) return e.message;
  if (e?.constructor?.name === "PythonError" || e?.type) { // a Python exception: its last line, as the server reports it
    const lines = String(e.message).trim().split("\n");
    return lines[lines.length - 1];
  }
  return String(e?.message ?? e);
}

/** Handle one protocol message; post(message, transfer?) sends replies. */
export async function serve(analyzer, msg, post) {
  const { id, op } = msg ?? {};
  const progress = (text) => post({ id, progress: text });
  try {
    let out;
    if (op === "init") {
      analyzer.setApiBase(msg.apiBase);
      out = { result: await analyzer.run(progress, () => analyzer.load()) };
    } else if (op === "sniff") {
      out = await analyzer.run(progress, () => analyzer.sniff(msg.bytes, msg.name));
    } else if (op === "analyze_blackbox") {
      out = await analyzer.run(progress, () => analyzer.analyzeBlackbox(msg.bytes, msg.name, msg.log_index));
    } else if (op === "analyze_cli") {
      out = await analyzer.run(progress, () => analyzer.analyzeCli(msg.text, msg.version));
    } else {
      throw new AnalyzerError(`unknown op ${JSON.stringify(op)}`, { code: "invalid_request" });
    }
    post({ id, ok: true, result: out.result }, out.transfer ?? []);
  } catch (e) {
    if (!(e instanceof AnalyzerError)) console.error(e);
    const reply = { id, ok: false, error: errorMessage(e) };
    if (e?.code && typeof e.code === "string") reply.code = e.code;
    if (Array.isArray(e?.logs)) reply.logs = e.logs;
    post(reply);
  }
}
