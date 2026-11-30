// Dedicated module Web Worker for the hosted site: propwash's log and CLI analyzers in the
// visitor's browser. The page creates it with
//   new Worker(new URL("../analyzer/worker.js", import.meta.url), {type: "module"})
// and talks to it with the protocol described at the top of core.js.
//
// Loaded from this worker's own directory (the site's analyzer/): core.js, the WASI shim in
// vendor/, the Python sources in py/ and blackbox_decode.wasm. From cdn.jsdelivr.net: Pyodide
// and its numpy/scipy/matplotlib wheels, and two firmware source files per release for CLI
// dumps. From the API origin given to "init": the settings tables (/api/params).
//
// A decode or analysis can't be interrupted from inside (Python runs synchronously here), so
// a page that wants a hard time limit terminates the worker and starts a new one.
//
// CSP: the page's <meta> policy doesn't reach a worker loaded from a URL; the worker's own
// response headers would set its policy, and GitHub Pages sends none. Should a host send one,
// this worker needs script-src 'self' https://cdn.jsdelivr.net 'wasm-unsafe-eval' and
// connect-src 'self' https://cdn.jsdelivr.net <API origin> (no 'unsafe-eval'; checked in Chromium).

import { Analyzer, PYODIDE_URL, serve } from "./core.js";

const analyzer = new Analyzer({
  // Imported on first use, not at the top: a message that arrives while this module is still
  // loading must find onmessage set.
  loadPyodide: async (options) => (await import(`${PYODIDE_URL}pyodide.mjs`)).loadPyodide(options),
  pyodideOptions: { indexURL: PYODIDE_URL },
  asset: async (rel) => {
    const url = new URL(rel, import.meta.url);
    const r = await fetch(url);
    if (!r.ok) throw new Error(`${url.pathname}: HTTP ${r.status}`);
    return new Uint8Array(await r.arrayBuffer());
  },
});

self.onmessage = (e) => {
  serve(analyzer, e.data, (msg, transfer) => self.postMessage(msg, transfer ?? []));
};
