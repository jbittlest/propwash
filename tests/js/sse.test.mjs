// SSE parsing and the /api client (src/propwash/web/static/api.js). Run: node --test "tests/js/*.test.mjs"
import { test } from "node:test";
import assert from "node:assert/strict";
import { ApiError, SSEParser, createApi } from "../../src/propwash/web/static/api.js";

const enc = (s) => new TextEncoder().encode(s);

function parse(chunks) {
  const out = [];
  const p = new SSEParser((type, data) => out.push([type, data]));
  for (const c of chunks) p.push(c);
  p.end();
  return out;
}

// Two-, three- and four-byte UTF-8 sequences (°, ±, µ are 2 bytes; → is 3; 𝄞 is 4).
const STREAM = 'event: text\ndata: {"text":"212 Hz ±3 dB, 90°, 100 µs → 𝄞"}\n\nevent: done\ndata: {}\n\n';
const EXPECTED = [["text", '{"text":"212 Hz ±3 dB, 90°, 100 µs → 𝄞"}'], ["done", "{}"]];

test("an event split at every possible byte boundary parses the same", () => {
  const bytes = enc(STREAM);
  for (let i = 1; i < bytes.length; i++) {
    assert.deepEqual(parse([bytes.slice(0, i), bytes.slice(i)]), EXPECTED, `split at byte ${i}`);
  }
});

test("one byte per chunk, so every multi-byte character arrives in pieces", () => {
  const bytes = enc(STREAM);
  assert.deepEqual(parse([...bytes].map((b) => Uint8Array.of(b))), EXPECTED);
});

test("random chunking over many events", () => {
  const events = Array.from({ length: 200 }, (_, i) => ["text", JSON.stringify({ text: `chunk ${i} ° µ → 𝄞` })]);
  const bytes = enc(events.map(([t, d]) => `event: ${t}\ndata: ${d}\n\n`).join(""));
  let seed = 42;
  const rnd = () => ((seed = (seed * 1103515245 + 12345) % 2 ** 31) / 2 ** 31);
  const chunks = [];
  for (let i = 0; i < bytes.length;) {
    const n = 1 + Math.floor(rnd() * 17);
    chunks.push(bytes.slice(i, i + n));
    i += n;
  }
  assert.deepEqual(parse(chunks), events);
});

test("CRLF and bare CR line endings, including a CR that ends a chunk", () => {
  assert.deepEqual(parse([enc("event: a\r\ndata: 1\r\n\r\n")]), [["a", "1"]]);
  assert.deepEqual(parse([enc("event: a\rdata: 1\r\r")]), [["a", "1"]]);
  // "\r" at the end of a chunk must not be treated as a finished line before we know
  // whether "\n" follows, or the "\r\n" would count as two line breaks (an empty line).
  assert.deepEqual(parse([enc("event: a\r"), enc("\ndata: 1\r"), enc("\n\r"), enc("\n")]), [["a", "1"]]);
});

test("comments are ignored, data lines join with newlines, missing space and default type", () => {
  const out = parse([enc(": keepalive\n\nevent:notice\ndata:line one\ndata: line two\n\ndata: plain\n\n")]);
  assert.deepEqual(out, [["notice", "line one\nline two"], ["message", "plain"]]);
});

test("an event with no data is not dispatched, and its type doesn't leak into the next", () => {
  assert.deepEqual(parse([enc("event: ghost\n\ndata: x\n\n")]), [["message", "x"]]);
});

test("an unterminated event at end of stream is dropped", () => {
  assert.deepEqual(parse([enc('event: text\ndata: {"text":"a"}\n\nevent: text\ndata: {"text":"b"}')]), [["text", '{"text":"a"}']]);
});

test("a byte-order mark at the start is not part of the first field name", () => {
  assert.deepEqual(parse([Uint8Array.of(0xef, 0xbb, 0xbf), enc("event: start\ndata: {}\n\n")]), [["start", "{}"]]);
});

// ------------------------------------------------------------------ createApi().chat

function sseResponse(chunks, { status = 200, type = "text/event-stream" } = {}) {
  const body = new ReadableStream({
    start(c) {
      for (const x of chunks) c.enqueue(typeof x === "string" ? enc(x) : x);
      c.close();
    },
  });
  return new Response(body, { status, headers: { "Content-Type": type } });
}

function fakeFetch(respond) {
  const calls = [];
  const fn = async (url, init = {}) => {
    calls.push({ url, init });
    return respond(url, init);
  };
  fn.calls = calls;
  return fn;
}

test("chat() posts the body with both auth headers and dispatches parsed JSON events", async () => {
  const bytes = enc('event: start\ndata: {"model":"claude-opus-5"}\n\nevent: text\ndata: {"text":"90°"}\n\nevent: done\ndata: {}\n\n');
  // split inside the multi-byte "°"
  const cut = bytes.indexOf(0xc2) + 1;
  const fetchImpl = fakeFetch(() => sseResponse([bytes.slice(0, cut), bytes.slice(cut)]));
  const api = createApi({ fetchImpl, getToken: () => "tok", getApiKey: () => "sk-ant-test" });
  const events = [];
  const body = { history: [{ role: "user", content: "hi" }], message: "m", attachments: [], context: {}, model: "claude-opus-5" };
  const result = await api.chat(body, { onEvent: (t, d) => events.push([t, d]) });
  assert.deepEqual(events, [["start", { model: "claude-opus-5" }], ["text", { text: "90°" }], ["done", {}]]);
  assert.deepEqual(result, { done: true, error: null });
  const { url, init } = fetchImpl.calls[0];
  assert.equal(url, "api/chat");
  assert.equal(init.method, "POST");
  assert.equal(init.headers.Authorization, "Bearer tok");
  assert.equal(init.headers["X-Anthropic-Key"], "sk-ant-test");
  assert.deepEqual(JSON.parse(init.body), body);
});

test("chat() reports a stream that closes without `done`", async () => {
  const api = createApi({ fetchImpl: fakeFetch(() => sseResponse(['event: text\ndata: {"text":"par'])) });
  const events = [];
  const result = await api.chat({}, { onEvent: (t, d) => events.push([t, d]) });
  assert.equal(result.done, false);
  assert.deepEqual(events, []);
});

test("chat() surfaces an error event and keeps reading to `done`", async () => {
  const api = createApi({ fetchImpl: fakeFetch(() => sseResponse(['event: error\ndata: {"code":"overloaded_error","message":"busy"}\n\n', "event: done\ndata: {}\n\n"])) });
  const result = await api.chat({}, { onEvent: () => {} });
  assert.deepEqual(result, { done: true, error: { code: "overloaded_error", message: "busy" } });
});

test("chat() skips a malformed JSON event instead of failing the turn", async () => {
  const api = createApi({ fetchImpl: fakeFetch(() => sseResponse(["event: text\ndata: {oops\n\n", 'event: text\ndata: {"text":"ok"}\n\nevent: done\ndata: {}\n\n'])) });
  const events = [];
  await api.chat({}, { onEvent: (t, d) => events.push([t, d]) });
  assert.deepEqual(events, [["text", { text: "ok" }], ["done", {}]]);
});

test("HTTP errors become ApiError with the contract's code/message and Retry-After", async () => {
  const api = createApi({
    fetchImpl: fakeFetch(() => new Response(JSON.stringify({ error: { code: "rate_limited", message: "Slow down." } }),
      { status: 429, headers: { "Content-Type": "application/json", "Retry-After": "120" } })),
  });
  await assert.rejects(api.chat({}, {}), (e) => e instanceof ApiError && e.code === "rate_limited" &&
    e.message === "Slow down." && e.status === 429 && e.retryAfter === 120);
});

test("a non-JSON error body still yields a useful ApiError", async () => {
  const api = createApi({ fetchImpl: fakeFetch(() => new Response("<html>bad gateway</html>", { status: 502 })) });
  await assert.rejects(api.config(), (e) => e.code === "http_502" && /HTTP 502/.test(e.message));
  const api401 = createApi({ fetchImpl: fakeFetch(() => new Response("", { status: 401 })) });
  await assert.rejects(api401.config(), (e) => e.code === "unauthorized" && e.status === 401);
});

test("a 200 that isn't an event stream is rejected", async () => {
  const api = createApi({ fetchImpl: fakeFetch(() => new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } })) });
  await assert.rejects(api.chat({}, {}), (e) => e.code === "bad_response");
});

test("network failures become ApiError('network'); aborts stay AbortError", async () => {
  const down = createApi({ fetchImpl: async () => { throw new TypeError("fetch failed"); } });
  await assert.rejects(down.chat({}, {}), (e) => e instanceof ApiError && e.code === "network");
  const aborted = createApi({ fetchImpl: async () => { throw new DOMException("aborted", "AbortError"); } });
  await assert.rejects(aborted.chat({}, {}), (e) => e.name === "AbortError");
});

test("the user's API key goes only to /api/chat; the access token goes everywhere", async () => {
  const fetchImpl = fakeFetch(() => new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } }));
  const api = createApi({ fetchImpl, getToken: () => "tok", getApiKey: () => "sk-ant-secret" });
  await api.config();
  await api.health();
  await api.analyze({ text: "# version" });
  for (const { init } of fetchImpl.calls) {
    assert.equal(init.headers.Authorization, "Bearer tok");
    assert.equal(init.headers["X-Anthropic-Key"], undefined);
  }
  assert.deepEqual(fetchImpl.calls.map((c) => c.url), ["api/config", "api/health", "api/analyze"]);
  assert.deepEqual(JSON.parse(fetchImpl.calls[2].init.body), { text: "# version" });
});
