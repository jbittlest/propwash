// Conversation storage (src/propwash/web/static/store.js) against fake localStorages.
// Run: node --test "tests/js/*.test.mjs"
import { test } from "node:test";
import assert from "node:assert/strict";
import { browserStorage, conversationLocks, createStore, memoryStorage } from "../../src/propwash/web/static/store.js";

/** A localStorage stand-in with the real API shape and an optional byte quota. */
class FakeLocalStorage {
  constructor(quotaChars = Infinity) {
    this.map = new Map();
    this.quota = quotaChars;
  }
  get length() { return this.map.size; }
  key(i) { return [...this.map.keys()][i] ?? null; }
  getItem(k) { return this.map.has(k) ? this.map.get(k) : null; }
  setItem(k, v) {
    const used = [...this.map].reduce((n, [kk, vv]) => n + (kk === k ? 0 : kk.length + vv.length), 0);
    if (used + k.length + String(v).length > this.quota) throw new DOMException("quota", "QuotaExceededError");
    this.map.set(k, String(v));
  }
  removeItem(k) { this.map.delete(k); }
}

// History exactly as the API returns it: thinking blocks with signatures, server tool
// blocks and tool results must come back byte-for-byte.
const HISTORY = [
  { role: "user", content: [{ type: "text", text: "why hot motors? 90° ±3" }] },
  { role: "assistant", content: [
    { type: "thinking", thinking: "Check motor_pwm_protocol first.", signature: "EqQBCkYIBxgCKkA..." },
    { type: "server_tool_use", id: "srvtoolu_1", name: "web_search", input: { query: "hot motors" } },
    { type: "tool_use", id: "toolu_1", name: "setting", input: { name: "motor_pwm_protocol", firmware: "betaflight" } },
  ] },
  { role: "user", content: [{ type: "tool_result", tool_use_id: "toolu_1", content: "{\"default\":\"DSHOT600\"}", is_error: false }] },
];

test("round trip: create, save display, append history, reload in a new store", () => {
  const ls = new FakeLocalStorage();
  let t = 1000;
  const s1 = createStore(ls, { now: () => t });
  const { meta, result } = s1.createConversation({ title: "Hot motors", context: { firmware: "betaflight", version: "4.5" } });
  assert.deepEqual(result, { ok: true });
  const display = { context: { firmware: "betaflight", version: "4.5" }, turns: [{ id: "u1", role: "user", text: "why hot motors?" }] };
  assert.deepEqual(s1.saveDisplay(meta.id, display), { ok: true });
  assert.deepEqual(s1.appendHistory(meta.id, HISTORY.slice(0, 2)), { ok: true });
  assert.deepEqual(s1.appendHistory(meta.id, HISTORY.slice(2)), { ok: true });
  assert.deepEqual(s1.appendHistory(meta.id, []), { ok: true });

  const s2 = createStore(ls);  // fresh cache: reads what was persisted
  assert.deepEqual(s2.loadDisplay(meta.id), display);
  assert.deepEqual(s2.loadHistory(meta.id), HISTORY);
  assert.equal(JSON.stringify(s2.loadHistory(meta.id)), JSON.stringify(HISTORY));
  assert.deepEqual(s2.listConversations().map((c) => c.title), ["Hot motors"]);
  assert.deepEqual(s2.getConversation(meta.id), { id: meta.id, title: "Hot motors", created: 1000, updated: 1000 });
});

test("returned objects are copies: mutating them doesn't change what's stored", () => {
  const s = createStore(new FakeLocalStorage());
  const { meta } = s.createConversation();
  s.appendHistory(meta.id, HISTORY);
  const h = s.loadHistory(meta.id);
  h[0].content[0].text = "edited";
  h.push({ role: "user", content: "x" });
  assert.deepEqual(s.loadHistory(meta.id), HISTORY);
});

test("ordering, rename, touch, truncate and delete", () => {
  const ls = new FakeLocalStorage();
  let t = 1;
  const s = createStore(ls, { now: () => t });
  const a = s.createConversation({ title: "A" }).meta;
  t = 2;
  const b = s.createConversation({ title: "B" }).meta;
  assert.deepEqual(s.listConversations().map((c) => c.title), ["B", "A"]);
  t = 3;
  s.touch(a.id);
  assert.deepEqual(s.listConversations().map((c) => c.title), ["A", "B"]);
  t = 4;
  s.renameConversation(b.id, "  Bee  ");
  assert.equal(s.getConversation(b.id).title, "Bee");
  assert.deepEqual(s.listConversations().map((c) => c.title), ["A", "Bee"], "rename doesn't reorder");
  s.appendHistory(a.id, HISTORY);
  s.truncateHistory(a.id, 1);
  assert.deepEqual(s.loadHistory(a.id), HISTORY.slice(0, 1));
  s.deleteConversation(a.id);
  assert.deepEqual(s.listConversations().map((c) => c.id), [b.id]);
  assert.ok(![...ls.map.keys()].some((k) => k.includes(a.id)), "all of A's keys are gone");
  assert.deepEqual(s.loadHistory(a.id), []);
  s.clearConversations();
  assert.deepEqual(s.listConversations(), []);
  assert.ok(![...ls.map.keys()].some((k) => k.includes(b.id)));
});

test("prefs and secrets; an empty secret removes the key", () => {
  const ls = new FakeLocalStorage();
  const s = createStore(ls);
  s.setPrefs({ model: "claude-opus-5" });
  s.setPrefs({ context: { firmware: "inav" } });
  assert.deepEqual(createStore(ls).getPrefs(), { model: "claude-opus-5", context: { firmware: "inav" } });
  s.setSecret("apiKey", "sk-ant-xyz");
  assert.equal(createStore(ls).getSecret("apiKey"), "sk-ant-xyz");
  s.setSecret("apiKey", "");
  assert.equal(createStore(ls).getSecret("apiKey"), "");
  assert.ok(![...ls.map.keys()].some((k) => k.includes("apiKey")));
});

test("corrupted or wrong-shaped JSON reads as empty instead of throwing", () => {
  const ls = new FakeLocalStorage();
  ls.setItem("propwash:v1:index", "{not json");
  ls.setItem("propwash:v1:conv:x:display", JSON.stringify({ turns: "nope" }));
  ls.setItem("propwash:v1:conv:x:history", JSON.stringify({ not: "an array" }));
  ls.setItem("propwash:v1:prefs", "42");
  const s = createStore(ls);
  assert.deepEqual(s.listConversations(), []);
  assert.deepEqual(s.loadDisplay("x"), { turns: [], context: {} });
  assert.deepEqual(s.loadHistory("x"), []);
  assert.deepEqual(s.getPrefs(), {});
});

test("storage that throws on every call: nothing throws, writes report failure, the session keeps its data", () => {
  const boom = () => { throw new DOMException("denied", "SecurityError"); };
  const ls = { getItem: boom, setItem: boom, removeItem: boom, key: boom, get length() { return boom(); } };
  const s = createStore(ls);
  const { meta, result } = s.createConversation({ title: "Offline" });
  assert.deepEqual(result, { ok: false, error: "unavailable" });
  assert.deepEqual(s.appendHistory(meta.id, HISTORY), { ok: false, error: "unavailable" });
  assert.deepEqual(s.loadHistory(meta.id), HISTORY);
  assert.equal(s.listConversations()[0].title, "Offline");
  assert.equal(s.usage(), 0);
  s.deleteConversation(meta.id);
  assert.deepEqual(s.listConversations(), []);
});

test("a full quota is reported as 'quota' and the value stays readable this session", () => {
  const ls = new FakeLocalStorage(2000);
  const s = createStore(ls);
  const { meta } = s.createConversation({ title: "Big" });
  const big = [{ role: "user", content: "x".repeat(5000) }];
  assert.deepEqual(s.appendHistory(meta.id, big), { ok: false, error: "quota" });
  assert.deepEqual(s.loadHistory(meta.id), big);
  assert.deepEqual(createStore(ls).loadHistory(meta.id), [], "nothing half-written to disk");
});

test("usage() counts only propwash keys", () => {
  const ls = new FakeLocalStorage();
  ls.setItem("other-app", "y".repeat(1000));
  const s = createStore(ls);
  s.setPrefs({ a: 1 });
  const expected = ("propwash:v1:prefs".length + JSON.stringify({ a: 1 }).length) * 2;
  assert.equal(s.usage(), expected);
});

test("browserStorage falls back to memory when localStorage is missing or blocked", () => {
  const desc = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  try {
    Object.defineProperty(globalThis, "localStorage", { configurable: true, get() { throw new DOMException("blocked", "SecurityError"); } });
    const r = browserStorage();
    assert.equal(r.persistent, false);
    r.storage.setItem("k", "v");
    assert.equal(r.storage.getItem("k"), "v");
    const fake = new FakeLocalStorage();
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: fake });
    assert.deepEqual(browserStorage(), { storage: fake, persistent: true });
  } finally {
    if (desc) Object.defineProperty(globalThis, "localStorage", desc);
    else delete globalThis.localStorage;
  }
});

test("memoryStorage behaves like localStorage", () => {
  const m = memoryStorage();
  m.setItem("a", 1);
  assert.equal(m.getItem("a"), "1");
  assert.equal(m.length, 1);
  assert.equal(m.key(0), "a");
  m.removeItem("a");
  assert.equal(m.getItem("a"), null);
});

// ------------------------------------------------------------------ several tabs, one localStorage

const exchange = (q) => [{ role: "user", content: q }, { role: "assistant", content: `answer to ${q}` }];

test("two tabs keep each other's conversations and history (no stale read-modify-write)", () => {
  const ls = new FakeLocalStorage();
  const tabA = createStore(ls);
  const tabB = createStore(ls);
  const x = tabA.createConversation({ title: "X" }).meta;
  tabA.appendHistory(x.id, exchange("q1"));
  assert.deepEqual(tabB.listConversations().map((c) => c.title), ["X"]);  // B has now read the index
  tabB.appendHistory(x.id, exchange("q2 (tab B)"));
  tabB.createConversation({ title: "Y (tab B)" });
  tabA.appendHistory(x.id, exchange("q3 (tab A)"));
  tabA.createConversation({ title: "Z (tab A)" });
  tabA.renameConversation(x.id, "X renamed in A");

  const reload = createStore(ls);
  assert.deepEqual(reload.listConversations().map((c) => c.title).sort(), ["X renamed in A", "Y (tab B)", "Z (tab A)"]);
  assert.deepEqual(reload.loadHistory(x.id).filter((m) => m.role === "user").map((m) => m.content), ["q1", "q2 (tab B)", "q3 (tab A)"]);
  assert.deepEqual(tabB.listConversations().map((c) => c.title).sort(), ["X renamed in A", "Y (tab B)", "Z (tab A)"], "B sees A's changes");
});

test("a key removed in one tab is gone in the other, and 'delete all' isn't undone by it", () => {
  const ls = new FakeLocalStorage();
  const tabA = createStore(ls);
  tabA.setSecret("apiKey", "sk-ant-api03-EXAMPLE");
  const kept = tabA.createConversation({ title: "my build" }).meta;
  const tabB = createStore(ls);
  assert.equal(tabB.getSecret("apiKey"), "sk-ant-api03-EXAMPLE");
  assert.equal(tabB.listConversations().length, 1);

  tabA.setSecret("apiKey", "");
  tabA.clearConversations();
  assert.equal(tabB.getSecret("apiKey"), "", "tab B no longer sends the removed key");
  tabB.createConversation({ title: "new in B" });
  tabB.setPrefs({ model: "claude-opus-5" });

  const reload = createStore(ls);
  assert.equal(reload.getSecret("apiKey"), "");
  assert.deepEqual(reload.listConversations().map((c) => c.title), ["new in B"]);
  assert.ok(![...ls.map.keys()].some((k) => k.includes(kept.id)), "no keys left for the deleted conversation");
});

test("writes to a conversation another tab deleted are dropped instead of orphaning keys", () => {
  const ls = new FakeLocalStorage();
  const tabA = createStore(ls);
  const tabB = createStore(ls);
  const x = tabA.createConversation({ title: "X" }).meta;
  assert.equal(tabB.getConversation(x.id).title, "X");
  tabA.deleteConversation(x.id);
  assert.deepEqual(tabB.saveDisplay(x.id, { turns: [{ id: "t" }], context: {} }), { ok: false, error: "missing" });
  assert.deepEqual(tabB.appendHistory(x.id, exchange("late")), { ok: false, error: "missing" });
  assert.deepEqual(tabB.touch(x.id), { ok: false, error: "missing" });
  assert.deepEqual([...ls.map.keys()].filter((k) => k.includes(x.id)), []);
});

test("truncateHistory won't cut an exchange another tab added after the failed one", () => {
  const ls = new FakeLocalStorage();
  const tabA = createStore(ls);
  const tabB = createStore(ls);
  const x = tabA.createConversation({ title: "X" }).meta;
  tabA.appendHistory(x.id, exchange("q1"));
  // Tab A's turn started at length 2 and appended 2 before failing; tab B then added its own.
  tabA.appendHistory(x.id, exchange("failed in A"));
  tabB.appendHistory(x.id, exchange("q from B"));
  assert.deepEqual(tabA.truncateHistory(x.id, 2, 4), { ok: false, error: "conflict" });
  assert.equal(tabA.loadHistory(x.id).length, 6);
  assert.deepEqual(tabA.truncateHistory(x.id, 2, 6), { ok: true }, "expected length matches: cut");
  assert.equal(createStore(ls).loadHistory(x.id).length, 2);
});

test("changeFromEvent names what changed; another tab's write replaces a value this tab failed to save", () => {
  const ls = new FakeLocalStorage(1500);
  const s = createStore(ls);
  const other = createStore(ls);
  const { meta } = s.createConversation({ title: "Big" });
  const big = [{ role: "user", content: "x".repeat(3000) }];
  assert.deepEqual(s.appendHistory(meta.id, big), { ok: false, error: "quota" });
  assert.deepEqual(s.loadHistory(meta.id), big, "kept in memory while unsaved");
  other.appendHistory(meta.id, exchange("small"));
  const key = `propwash:v1:conv:${meta.id}:history`;
  assert.deepEqual(s.changeFromEvent({ key }), { kind: "history", id: meta.id });
  assert.deepEqual(s.loadHistory(meta.id), exchange("small"), "the saved value wins");

  assert.deepEqual(s.changeFromEvent({ key: "propwash:v1:index" }), { kind: "index" });
  assert.deepEqual(s.changeFromEvent({ key: "propwash:v1:prefs" }), { kind: "prefs" });
  assert.deepEqual(s.changeFromEvent({ key: "propwash:v1:secret:apiKey" }), { kind: "secret", name: "apiKey" });
  assert.deepEqual(s.changeFromEvent({ key: "propwash:v1:conv:abc:display" }), { kind: "display", id: "abc" });
  assert.deepEqual(s.changeFromEvent({ key: null }), { kind: "all" });
  assert.equal(s.changeFromEvent({ key: "other-app:thing" }), null);
});

/** Web Locks as several tabs see them: exclusive, `ifAvailable`, query(). */
class FakeLockManager {
  constructor() { this.held = new Set(); }
  tab() {
    return {
      request: async (name, opts, cb) => {
        if (this.held.has(name)) return cb(null);  // every caller here passes ifAvailable
        this.held.add(name);
        try {
          return await cb({ name, mode: "exclusive" });
        } finally {
          this.held.delete(name);
        }
      },
      query: async () => ({ held: [...this.held].map((name) => ({ name, mode: "exclusive" })), pending: [] }),
    };
  }
}

test("conversationLocks: one tab at a time per conversation, re-entrant within a tab", async () => {
  const mgr = new FakeLockManager();
  const a = conversationLocks(mgr.tab());
  const b = conversationLocks(mgr.tab());
  const streamA = await a.acquire("x");
  assert.equal(typeof streamA, "function");
  const analysisA = await a.acquire("x");
  assert.equal(typeof analysisA, "function", "a stream and an analysis in the same tab share it");
  assert.equal(await b.acquire("x"), null, "another tab can't take it");
  assert.equal(typeof (await b.acquire("y")), "function", "other conversations are free");
  assert.ok(a.heldHere("x"));
  assert.equal(await b.heldElsewhere("x"), true);
  assert.equal(await a.heldElsewhere("x"), false, "held here is not elsewhere");
  streamA();
  streamA();  // releasing twice is harmless
  assert.equal(await b.acquire("x"), null, "still held for the analysis");
  analysisA();
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(a.heldHere("x"), false);
  assert.equal(await b.heldElsewhere("x"), false);
  const releaseB = await b.acquire("x");
  assert.equal(typeof releaseB, "function", "free once every holder in tab A let go");
  assert.equal(await a.acquire("x"), null);
});

test("conversationLocks without a usable Web Locks API lets everything through", async () => {
  const none = conversationLocks(undefined);
  assert.equal(typeof (await none.acquire("x")), "function");
  assert.equal(typeof (await none.acquire("x")), "function");
  assert.equal(await none.heldElsewhere("x"), false);
  const throwing = conversationLocks({ request() { throw new DOMException("sandboxed", "SecurityError"); } });
  assert.equal(typeof (await throwing.acquire("x")), "function");
  const rejecting = conversationLocks({ request: () => Promise.reject(new DOMException("no", "InvalidStateError")) });
  assert.equal(typeof (await rejecting.acquire("x")), "function");
});
