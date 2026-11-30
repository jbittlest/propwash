// The static build's API stand-in (src/propwash/web/static/hosted.js): the chat turn loop
// against a fake hosted API, and local file sniffing. Run: node --test tests/js/
import { test } from "node:test";
import assert from "node:assert/strict";
import { createHostedApi } from "../../src/propwash/web/static/hosted.js";

const AGENT = {
  system: "S", tools: [{ name: "setting", input_schema: { type: "object" } }], models: ["claude-opus-5"],
  default_model: "claude-opus-5", effort: "high", max_tokens: 1000, thinking: { type: "adaptive", display: "summarized" },
  fallback_models: ["claude-opus-5"], fallback_beta: "server-side-fallback-2026-07-01",
};

function sse(events) {
  const text = events.map((e) => `event: ${e.type}\ndata: ${JSON.stringify(e)}\n\n`).join("");
  const bytes = new TextEncoder().encode(text);
  return new Response(new ReadableStream({
    start(c) {
      for (let i = 0; i < bytes.length; i += 7) c.enqueue(bytes.slice(i, i + 7));  // split mid-event
      c.close();
    },
  }), { status: 200, headers: { "Content-Type": "text/event-stream" } });
}

const toolTurn = [
  { type: "message_start", message: { id: "m1", model: "claude-opus-5", usage: { input_tokens: 10, cache_read_input_tokens: 2 } } },
  { type: "content_block_start", index: 0, content_block: { type: "thinking", thinking: "", signature: "" } },
  { type: "content_block_delta", index: 0, delta: { type: "thinking_delta", thinking: "look it up" } },
  { type: "content_block_delta", index: 0, delta: { type: "signature_delta", signature: "sig" } },
  { type: "content_block_stop", index: 0 },
  { type: "content_block_start", index: 1, content_block: { type: "text", text: "" } },
  { type: "content_block_delta", index: 1, delta: { type: "text_delta", text: "Checking. " } },
  { type: "content_block_stop", index: 1 },
  { type: "content_block_start", index: 2, content_block: { type: "tool_use", id: "tu1", name: "setting", input: {} } },
  { type: "content_block_delta", index: 2, delta: { type: "input_json_delta", partial_json: '{"name":"dyn_' } },
  { type: "content_block_delta", index: 2, delta: { type: "input_json_delta", partial_json: 'idle_min_rpm"}' } },
  { type: "content_block_stop", index: 2 },
  { type: "message_delta", delta: { stop_reason: "tool_use" }, usage: { output_tokens: 20 } },
  { type: "message_stop" },
];
const answerTurn = [
  { type: "message_start", message: { id: "m2", model: "claude-opus-5", usage: { input_tokens: 30 } } },
  { type: "content_block_start", index: 0, content_block: { type: "text", text: "" } },
  { type: "content_block_delta", index: 0, delta: { type: "text_delta", text: "It defaults to 0." } },
  { type: "content_block_stop", index: 0 },
  { type: "message_delta", delta: { stop_reason: "end_turn" }, usage: { output_tokens: 5 } },
  { type: "message_stop" },
];

function fakeFetch({ turns, toolResult, firstStatus } = {}) {
  const calls = [];
  const queue = [...(turns || [])];
  const fetchImpl = async (input, init = {}) => {
    const url = String(input);
    calls.push({ url, init, body: init.body ? JSON.parse(init.body) : null });
    if (url.endsWith("/agent.json")) return Response.json(AGENT);
    if (url.endsWith("/api/tool")) return Response.json(toolResult ?? { content: '{"default":"0"}', summary: "dyn_idle_min_rpm: 0", is_error: false });
    if (url.endsWith("/api/messages")) {
      if (firstStatus) return Response.json(...firstStatus);
      return sse(queue.shift());
    }
    return new Response("nope", { status: 404 });
  };
  return { fetchImpl, calls };
}

test("a chat turn streams text, runs a knowledge tool on the hosted API and returns the history", async () => {
  const { fetchImpl, calls } = fakeFetch({ turns: [toolTurn, answerTurn] });
  const api = createHostedApi({ apiBase: "https://api.example/", getPassword: () => "test-password", fetchImpl });
  const events = [];
  const r = await api.chat({ message: "dyn idle?", history: [], attachments: [], context: { firmware: "betaflight", version: "4.5.5" } },
    { onEvent: (t, d) => events.push([t, d]) });
  assert.deepEqual(r, { done: true, error: null });
  const types = events.map(([t]) => t);
  // tool_start as soon as the call has streamed, usage when the response ends (like web/agent.py)
  assert.deepEqual(types.filter((t) => t !== "text" && t !== "thinking"),
    ["start", "tool_start", "usage", "tool_end", "usage", "history", "done"]);
  assert.equal(events.filter(([t]) => t === "text").map(([, d]) => d.text).join(""), "Checking. It defaults to 0.");
  const start = events.find(([t]) => t === "tool_start")[1];
  assert.deepEqual(start, { id: "tu1", name: "setting", input: { name: "dyn_idle_min_rpm" }, server: false });
  assert.equal(events.find(([t]) => t === "tool_end")[1].summary, "dyn_idle_min_rpm: 0");

  const msgCalls = calls.filter((c) => c.url.endsWith("/api/messages"));
  assert.equal(msgCalls.length, 2);
  assert.equal(msgCalls[0].url, "https://api.example/api/messages");
  assert.equal(msgCalls[0].init.headers["X-Propwash-Password"], "test-password");
  assert.equal(msgCalls[0].init.headers["anthropic-beta"], "server-side-fallback-2026-07-01");
  const first = msgCalls[0].body;
  assert.equal(first.stream, true);
  assert.equal(first.fallbacks, "default");
  assert.equal(first.system[0].text, "S");
  assert.match(first.messages[0].content.at(-1).text, /Selected firmware: betaflight 4\.5\.5/);
  // The second request echoes the assistant turn exactly as streamed, then the tool result.
  const second = msgCalls[1].body.messages;
  assert.deepEqual(second[1], { role: "assistant", content: [
    { type: "thinking", thinking: "look it up", signature: "sig" },
    { type: "text", text: "Checking. " },
    { type: "tool_use", id: "tu1", name: "setting", input: { name: "dyn_idle_min_rpm" } },
  ] });
  assert.deepEqual(second[2], { role: "user", content: [{ type: "tool_result", tool_use_id: "tu1", content: '{"default":"0"}' }] });
  const toolCall = calls.find((c) => c.url.endsWith("/api/tool"));
  assert.deepEqual(toolCall.body, { name: "setting", input: { name: "dyn_idle_min_rpm" } });

  const history = events.find(([t]) => t === "history")[1].messages;
  assert.equal(history.length, 4);
  assert.equal(history[3].content[0].text, "It defaults to 0.");
  const usage = events.filter(([t]) => t === "usage").at(-1)[1];
  assert.deepEqual(usage, { input_tokens: 40, output_tokens: 25, cache_read_input_tokens: 2, cache_creation_input_tokens: 0 });
});

test("a missing or wrong password is refused before anything streams, like the server", async () => {
  const { fetchImpl } = fakeFetch({ firstStatus: [{ error: { code: "password_required", message: "needs the password" } }, { status: 401 }] });
  const api = createHostedApi({ apiBase: "https://api.example", fetchImpl });
  await assert.rejects(api.chat({ message: "hi", history: [], attachments: [] }, { onEvent: () => {} }),
    (e) => e.name === "ApiError" && e.code === "password_required" && e.status === 401);
});

test("Anthropic errors end the turn with an error event and no history", async () => {
  const { fetchImpl } = fakeFetch({ firstStatus: [{ type: "error", error: { type: "overloaded_error", message: "busy" } }, { status: 529 }] });
  const api = createHostedApi({ apiBase: "https://api.example", getPassword: () => "test-password", fetchImpl });
  const events = [];
  const r = await api.chat({ message: "hi", history: [], attachments: [] }, { onEvent: (t, d) => events.push([t, d]) });
  assert.equal(r.error.code, "overloaded");
  assert.ok(!events.some(([t]) => t === "history"));
  assert.equal(events.at(-1)[0], "done");
});

test("uploads stay in the browser: blackbox logs are listed from their headers, CLI text is recognised", async () => {
  const api = createHostedApi({ apiBase: "https://api.example", fetchImpl: async () => new Response("", { status: 404 }) });
  const head = "H Product:Blackbox flight data recorder by Nicholas Sherlock\nH Firmware revision:Betaflight 4.5.1 (77d01ba3b) STM32F405\nH Craft name:Quad\n";
  const bb = await api.upload(new File([head + "x".repeat(100) + head], "LOG00001.BFL"));
  assert.equal(bb.kind, "blackbox");
  assert.match(bb.file_id, /^[0-9a-f]{32}$/);
  assert.deepEqual(bb.logs.map((l) => [l.index, l.firmware, l.craft]),
    [[1, "Betaflight 4.5.1 (77d01ba3b) STM32F405", "Quad"], [2, "Betaflight 4.5.1 (77d01ba3b) STM32F405", "Quad"]]);
  const cli = await api.upload(new File(["# version\n# Betaflight / STM32F405 4.5.1\n\nset gyro_lpf1_static_hz = 250\n"], "diff.txt"));
  assert.equal(cli.kind, "cli");
  const ap = await api.upload(new File([new Uint8Array([0xa3, 0x95, 0x80, 0x80])], "00000001.BIN"));
  assert.equal(ap.kind, "ardupilot");
  await assert.rejects(api.analyze({ file_id: ap.file_id }), (e) => e.code === "unsupported_file");
});
