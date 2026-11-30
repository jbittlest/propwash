// End-to-end over real HTTP: the static client (api.js) against tests/js/stub_server.mjs,
// whose SSE writer slices events at random byte offsets. Checks the stub covers every
// event type in docs/web-design.md and that history round-trips.
// Run: node --test "tests/js/*.test.mjs"
import { after, before, test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import { createApi } from "../../src/propwash/web/static/api.js";
import * as fmt from "../../src/propwash/web/static/format.js";

let proc;
let base;

before(async () => {
  proc = spawn(process.execPath, [fileURLToPath(new URL("./stub_server.mjs", import.meta.url)), "--port", "0", "--fast"],
    { stdio: ["ignore", "pipe", "inherit"] });
  base = await new Promise((resolve, reject) => {
    let out = "";
    proc.stdout.on("data", (d) => {
      out += d;
      const m = /http:\/\/[^\s]+\//.exec(out);
      if (m) resolve(m[0]);
    });
    proc.on("exit", (code) => reject(new Error(`stub exited with ${code}`)));
    setTimeout(() => reject(new Error("stub didn't start")), 5000);
  });
});

after(() => proc?.kill());

async function collect(api, body) {
  const events = [];
  const result = await api.chat(body, { onEvent: (type, data) => events.push({ type, data }) });
  return { result, events, text: events.filter((e) => e.type === "text").map((e) => e.data.text).join("") };
}

test("the page and its modules are served with the right types and a strict CSP", async () => {
  const index = await fetch(base);
  assert.equal(index.status, 200);
  assert.match(index.headers.get("content-type"), /text\/html/);
  assert.match(index.headers.get("content-security-policy"), /script-src 'self'/);
  for (const f of ["app.js", "api.js", "views.js", "vendor/marked.esm.js", "vendor/purify.es.js"]) {
    const r = await fetch(`${base}static/${f}`);
    assert.equal(r.status, 200, f);
    assert.match(r.headers.get("content-type"), /text\/javascript/, f);
  }
  assert.equal((await fetch(`${base}static/../../../pyproject.toml`)).status, 404);
});

test("a full canned answer: every event type, split UTF-8 intact, history round-trips", async () => {
  const api = createApi({ base });
  const first = await collect(api, { history: [], message: "why propwash?", attachments: [], context: { firmware: "betaflight", version: "4.5" }, model: "claude-opus-5" });
  assert.equal(first.result.done, true);
  const types = new Set(first.events.map((e) => e.type));
  for (const t of ["start", "thinking", "text", "tool_start", "tool_end", "source", "notice", "usage", "history", "done"]) assert.ok(types.has(t), t);
  assert.match(first.text, /212 Hz ±3 Hz/);
  assert.match(first.text, /90° out of phase/);
  assert.match(first.text, /100 µs/);
  assert.match(first.text, /context betaflight 4\.5/);
  const ends = first.events.filter((e) => e.type === "tool_end");
  assert.ok(ends.some((e) => e.data.ok === false), "a failed tool");
  assert.ok(ends.some((e) => e.data.plots.length > 0), "a tool with plots");
  assert.ok(first.events.some((e) => e.type === "tool_start" && e.data.server === true), "a server tool");
  const history = first.events.find((e) => e.type === "history").data.messages;
  assert.equal(history.length, 2);

  const second = await collect(api, { history, message: "and the Q?", attachments: [], context: {}, model: "claude-opus-5" });
  assert.match(second.text, /received 2 history message\(s\)/);
});

test("error, rate limit and dropped-connection scenarios", async () => {
  const api = createApi({ base });
  const err = await collect(api, { history: [], message: "error please", attachments: [], context: {} });
  assert.equal(err.result.done, true);
  assert.equal(err.result.error.code, "overloaded");
  await assert.rejects(api.chat({ history: [], message: "ratelimit", attachments: [], context: {} }, {}),
    (e) => e.status === 429 && e.retryAfter === 120 && e.code === "rate_limited");
  const dropped = await collect(api, { history: [], message: "drop", attachments: [], context: {} }).catch((e) => ({ error: e }));
  assert.ok(dropped.error?.code === "stream_interrupted" || dropped.result?.done === false, "drop is reported, not treated as done");
});

test("upload a multi-log blackbox file, then analyze a chosen log without AI", async () => {
  const form = new FormData();
  form.append("file", new Blob(["H Product:Blackbox flight data recorder\nH Firmware revision:Betaflight 4.5.1\n"]), "btfl_001.bbl");
  const up = await (await fetch(`${base}api/upload`, { method: "POST", body: form })).json();
  assert.match(up.file_id, /^[0-9a-f]{32}$/);
  assert.equal(up.kind, "blackbox");
  assert.ok(up.logs.length > 1);
  const api = createApi({ base });
  const res = await api.analyze({ file_id: up.file_id, log_index: 2 });
  assert.equal(res.log_index, 2);
  assert.ok(res.findings.length > 0);
  const png = await fetch(`${base}${res.plots[0].slice(1)}`);
  assert.equal(png.headers.get("content-type"), "image/png");
  assert.deepEqual([...new Uint8Array(await png.arrayBuffer()).slice(0, 4)], [0x89, 0x50, 0x4e, 0x47]);
  // A failed analysis keeps the error object's extras, so the card can list the file's logs.
  await assert.rejects(api.analyze({ file_id: up.file_id, log_index: 99 }),
    (e) => e.status === 422 && e.code === "analysis_failed" && e.details.logs.length === up.logs.length);

  // In chat, the picked log travels with the attachment (fmt.wireAttachment) and reaches the context.
  const chat = await collect(api, { history: [], message: "noise?", context: {},
    attachments: [fmt.wireAttachment({ kind: "blackbox", name: up.name, file_id: up.file_id, log_index: 2 })] });
  assert.match(chat.text, /attachments: btfl_001\.bbl \(log 2\)/);
  await assert.rejects(api.chat({ history: [], message: "x", context: {}, attachments: [{ kind: "blackbox", name: up.name, file_id: up.file_id, log_index: 9 }] }, {}),
    (e) => e.status === 400 && e.code === "invalid_log_index");
});

test("like the backend, the stub refuses more attachments than a message can carry", async () => {
  const api = createApi({ base });
  const att = (i) => ({ kind: "cli_text", name: `diff ${i}`, text: "# version\n" });
  const ok = await collect(api, { history: [], message: "x", context: {}, attachments: Array.from({ length: fmt.MAX_ATTACHMENTS }, (_, i) => att(i)) });
  assert.equal(ok.result.done, true);
  await assert.rejects(api.chat({ history: [], message: "x", context: {}, attachments: Array.from({ length: fmt.MAX_ATTACHMENTS + 1 }, (_, i) => att(i)) }, {}),
    (e) => e.status === 400 && e.code === "invalid_request");
});
