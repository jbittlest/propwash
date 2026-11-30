// A stand-in for api.anthropic.com/v1/messages, so the Worker's relay can be tested without a
// real key: it records each request (GET /__last returns the latest) and answers with a slow
// SSE stream, or with an error when the request's metadata.user_id asks for one.
//
//   node test/stub-anthropic.mjs [port]      (default 18799)

import http from "node:http";

const port = Number(process.argv[2] || 18799);
let last = null;

const events = [
  ["message_start", { type: "message_start", message: { id: "msg_stub", type: "message", role: "assistant", content: [],
    model: "claude-opus-5-5", stop_reason: null, usage: { input_tokens: 10, output_tokens: 1 } } }],
  ["content_block_start", { type: "content_block_start", index: 0, content_block: { type: "text", text: "" } }],
  ["content_block_delta", { type: "content_block_delta", index: 0, delta: { type: "text_delta", text: "Hello" } }],
  ["content_block_delta", { type: "content_block_delta", index: 0, delta: { type: "text_delta", text: " from" } }],
  ["content_block_delta", { type: "content_block_delta", index: 0, delta: { type: "text_delta", text: " the stub." } }],
  ["content_block_stop", { type: "content_block_stop", index: 0 }],
  ["message_delta", { type: "message_delta", delta: { stop_reason: "end_turn" }, usage: { output_tokens: 5 } }],
  ["message_stop", { type: "message_stop" }],
];

const server = http.createServer((req, res) => {
  if (req.method === "GET" && req.url === "/__last") {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify(last));
    return;
  }
  if (req.method !== "POST" || req.url !== "/v1/messages") {
    res.writeHead(404, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ type: "error", error: { type: "not_found_error", message: "stub: not found" } }));
    return;
  }
  const chunks = [];
  req.on("data", (c) => chunks.push(c));
  req.on("end", async () => {
    const raw = Buffer.concat(chunks).toString("utf8");
    let body = null;
    try {
      body = JSON.parse(raw);
    } catch { /* recorded as raw */ }
    last = { headers: req.headers, body, bytes: Buffer.byteLength(raw) };
    const ask = body?.metadata?.user_id || "";
    if (ask === "stub-429") {
      res.writeHead(429, { "Content-Type": "application/json", "retry-after": "17", "request-id": "req_stub429" });
      res.end(JSON.stringify({ type: "error", error: { type: "rate_limit_error", message: "stub: slow down" } }));
      return;
    }
    res.writeHead(200, { "Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-cache",
      "request-id": "req_stub200" });
    for (const [type, data] of events) {
      res.write(`event: ${type}\ndata: ${JSON.stringify(data)}\n\n`);
      await new Promise((r) => setTimeout(r, 250));  // slow enough to tell streaming from buffering
    }
    res.end();
  });
});

server.listen(port, "127.0.0.1", () => console.log(`stub anthropic on http://127.0.0.1:${port}`));
