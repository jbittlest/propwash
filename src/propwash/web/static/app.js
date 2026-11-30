/**
 * propwash web UI: boot, state, and the three flows (chat over SSE, analyze without AI,
 * read a quad over USB). The contract is docs/web-design.md ("HTTP API", "SSE events",
 * "Frontend").
 *
 * Each conversation has display state (turns as rendered) and API history (the opaque
 * messages from `history` events, sent back verbatim). A stream keeps writing into its
 * conversation's in-memory display object even after the user switches to another one;
 * views exist only for the conversation on screen and are rebuilt from that object.
 *
 * Other tabs may have the same conversations open. A tab holds a conversation's lock
 * (store.js conversationLocks) for as long as it streams or analyzes into it, so only one
 * tab writes a conversation at a time; the rest reload it from `storage` events.
 */

import { createApi, missingCredential } from "./api.js";
import { createHostedApi } from "./hosted.js";
import { browserStorage, conversationLocks, createStore, newId } from "./store.js";
import { copyText, downloadText, focus, h, icon, replace, spinner } from "./dom.js";
import * as fmt from "./format.js";
import { AssistantView, analysisTurnView, attachmentChip, conversationItem, userTurnView } from "./views.js";
import { DEFAULT_COMMANDS, parseVersion, readFlightController, serialSupport } from "./serial.js";

const THINKING_MAX = 20_000;      // per thinking block kept in display state
const RAW_MAX = 200_000;          // analyzer JSON kept in memory for the "Raw JSON" view

const { storage, persistent } = browserStorage();
const store = createStore(storage);
const locks = conversationLocks();

const state = {
  config: null,
  health: undefined,     // undefined: not asked yet; null: unreachable
  tokenRequired: false,
  convId: null,          // null: a new chat that isn't saved until the first message
  display: { turns: [], context: {} },
  displays: new Map(),   // convId -> live display object
  pending: [],           // composer attachments
  stream: null,          // {convId, turn, controller}
  starting: false,       // a send or retry is waiting for its conversation's lock
  analyses: new Map(),   // turn id -> {controller, convId}
  views: new Map(),      // turn id -> AssistantView, current conversation only
  stick: true,           // keep the thread pinned to the bottom while answers stream
  threadStale: false,    // another tab changed the conversation on screen while this tab was hidden
  saveTimers: new Map(),
  usbRead: null,
};

// Which of the key and the host's password goes with a chat is api.js's chatAuthHeaders.
// The static (GitHub Pages) build sets PROPWASH_HOSTED in config.js: files stay in the browser,
// the analyzers run in a Web Worker, and chat goes through the hosted API (hosted.js).
const HOSTED = globalThis.PROPWASH_HOSTED;
const api = HOSTED?.apiBase
  ? createHostedApi({ apiBase: HOSTED.apiBase, getPassword: () => store.getSecret("hostPassword") })
  : createApi({
    getToken: () => store.getSecret("token"),
    getApiKey: () => store.getSecret("apiKey"),
    getPassword: () => store.getSecret("hostPassword"),
    getConfig: () => state.config,
  });

const byId = (id) => document.getElementById(id);
let els = {};

// ---------------------------------------------------------------------------- small utilities

function keyMode() {
  return state.config?.key_mode ?? null;
}

/** The credential chat still lacks, as the code the server would refuse it with, or null. */
function missingForChat() {
  return missingCredential(state.config, { apiKey: store.getSecret("apiKey"), password: store.getSecret("hostPassword") });
}

function credentialPromptFor(code, retryAfter = null) {
  return fmt.credentialPrompt(code, { keyMode: keyMode(), retryAfter });
}

let announceTimer;
function announce(msg) {
  clearTimeout(announceTimer);
  els.live.textContent = "";
  announceTimer = setTimeout(() => { els.live.textContent = msg; }, 50);
}

function banner(id, message, { tone = "info", action } = {}) {
  let el = els.banners.querySelector(`[data-banner="${id}"]`);
  if (!el) {
    el = h("div", { dataset: { banner: id } });
    els.banners.append(el);
  }
  el.className = `banner banner-${tone}`;
  el.setAttribute("role", tone === "info" ? "status" : "alert");
  replace(el,
    h("span", { class: "banner-text", text: message }),
    action ? h("button", { type: "button", class: "btn small", text: action.label, onclick: action.run }) : null,
    h("button", { type: "button", class: "icon-btn", "aria-label": "Dismiss notice", onclick: () => el.remove() }, icon("x")));
}

function clearBanner(id) {
  els.banners.querySelector(`[data-banner="${id}"]`)?.remove();
}

function checkWrite(result) {
  // "missing": the conversation was deleted (maybe in another tab), so there's nothing to save
  if (!result || result.ok || !persistent || result.error === "missing") return;
  banner("storage", result.error === "quota"
    ? "Browser storage is full, so recent changes aren't saved. Export and delete old conversations to free space."
    : "Couldn't write to browser storage; recent changes aren't saved.", { tone: "warn" });
}

function isTokenError(e) {
  return fmt.credentialAction(e?.status, e?.code) === "token";
}

/** Request errors that fail the same way every time, so Retry would only repeat them. */
function isPermanent(e) {
  return [400, 413, 415, 422].includes(e?.status) && !fmt.isCredentialError(e.code);
}

/**
 * Take a conversation's lock for a stream or analysis. Resolves to a release function, or
 * null (with a hint) when another tab is answering or analyzing in it.
 */
async function claim(convId) {
  const release = await locks.acquire(convId);
  if (!release) {
    showHint("This conversation is busy in another propwash tab. Wait for it to finish there, or start a new chat here.");
    announce("This conversation is busy in another tab.");
  }
  return release;
}

// ---------------------------------------------------------------------------- dialogs

function openDialog(dialog, target) {
  if (dialog.open) {
    focus(target);
    return;
  }
  const opener = document.activeElement;
  dialog.showModal();
  focus(target ?? dialog.querySelector("input:not([type=hidden]), textarea, button"));
  dialog.addEventListener("close", () => {
    if (opener instanceof HTMLElement && opener.isConnected && !opener.closest("[inert]")) opener.focus();
    else focus(els.input);
  }, { once: true });
}

function wireDialog(dialog, { onCancel } = {}) {
  for (const b of dialog.querySelectorAll("[data-close]")) b.addEventListener("click", () => dialog.close());
  // A click on the backdrop lands on the <dialog> itself (its body fills the box). Require
  // the press to start there too, so a text selection dragged outside doesn't close it.
  let downOnBackdrop = false;
  dialog.addEventListener("pointerdown", (e) => { downOnBackdrop = e.target === dialog; });
  dialog.addEventListener("click", (e) => {
    if (e.target === dialog && downOnBackdrop && !(onCancel && onCancel() === false)) dialog.close();
  });
  dialog.addEventListener("cancel", (e) => {
    if (onCancel && onCancel() === false) e.preventDefault();
  });
  // Handle Esc ourselves too: Chrome's close-watcher rules can close a modal without a
  // `cancel` event (which would skip onCancel, e.g. aborting a USB read).
  dialog.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || e.isComposing) return;
    e.preventDefault();
    if (!(onCancel && onCancel() === false)) dialog.close();
  });
}

function confirmAction({ title, text, ok = "Delete" }) {
  return new Promise((resolve) => {
    const d = els.confirmDialog;
    byId("confirm-title").textContent = title;
    byId("confirm-text").textContent = text;
    els.confirmOk.textContent = ok;
    d.returnValue = "";
    d.addEventListener("close", () => resolve(d.returnValue === "ok"), { once: true });
    openDialog(d, d.querySelector("[data-close]"));  // destructive: Cancel has focus
  });
}

// ---------------------------------------------------------------------------- config, health

async function loadConfig() {
  try {
    state.config = await api.config();
    clearBanner("config");
  } catch (e) {
    if (e.status === 401) {
      promptToken(e.message);
    } else {
      banner("config", `Couldn't load the server configuration. ${e.message}`, { tone: "err", action: { label: "Retry", run: loadConfig } });
    }
  }
  applyConfig();
}

async function loadHealth() {
  try {
    state.health = await api.health();
    if (state.health && state.health.index_ready === false) {
      banner("index", "This server's knowledge index isn't built yet, so chat is unavailable. Analyze still works for " +
        "logs; whoever runs the server needs to build the index (see the README).", { tone: "warn" });
    }
  } catch {
    state.health = null;
  }
  renderReadout();
}

function applyConfig() {
  const cfg = state.config;
  replace(els.fw, h("option", { value: "", text: "Auto" }),
    Object.keys(cfg?.firmwares ?? {}).map((fw) => h("option", { value: fw, text: fmt.firmwareLabel(fw) })));
  const models = Array.isArray(cfg?.models) ? cfg.models : [];
  els.model.replaceChildren(...models.map((m) => h("option", { value: m, text: fmt.modelLabel(m), title: m })));
  const pref = store.getPrefs().model;
  els.model.value = models.includes(pref) ? pref : (cfg?.default_model ?? models[0] ?? "");
  els.model.disabled = models.length < 2;
  els.model.closest(".select").hidden = models.length < 2;  // one model: nothing to choose
  syncContextSelectors();
  updateHint();
  renderReadout();
}

function renderReadout() {
  const hl = state.health;
  const row = (label, value, cls = "") => h("div", { class: "readout-row" },
    h("span", { class: "label", text: label }), h("span", { class: `readout-value ${cls}`, text: value }));
  if (hl === undefined) {
    els.readout.replaceChildren(row("Server", "connecting"));
    return;
  }
  if (!hl) {
    els.readout.replaceChildren(row("Server", "unreachable", "err"));
    return;
  }
  replace(els.readout,
    row("Index", hl.index_ready ? "ready" : "not built", hl.index_ready ? "ok" : "warn"),
    Number.isFinite(hl.settings) ? row("Settings", fmt.formatCount(hl.settings)) : null,
    Number.isFinite(hl.boards) ? row("Boards", fmt.formatCount(hl.boards)) : null,
    Number.isFinite(hl.chunks) ? row("Doc chunks", fmt.formatCount(hl.chunks)) : null,
    hl.version ? row("Version", String(hl.version)) : null);
}

// ---------------------------------------------------------------------------- context selectors

function populateVersions(fw) {
  const versions = fmt.sortVersionsDesc(state.config?.firmwares?.[fw] ?? []);
  replace(els.ver, h("option", { value: "", text: "Any" }), versions.map((v) => h("option", { value: v, text: v })));
  els.ver.disabled = !fw || !versions.length;
}

function syncContextSelectors() {
  const ctx = state.display?.context ?? {};
  const fws = state.config?.firmwares ?? {};
  const fw = ctx.firmware && fws[ctx.firmware] ? ctx.firmware : "";
  els.fw.value = fw;
  populateVersions(fw);
  els.ver.value = fw && (fws[fw] || []).map(String).includes(String(ctx.version)) ? String(ctx.version) : "";
}

function currentContext() {
  const c = {};
  if (els.fw.value) c.firmware = els.fw.value;
  if (els.fw.value && els.ver.value) c.version = els.ver.value;
  return c;
}

function onContextChange() {
  const ctx = currentContext();
  state.display.context = ctx;
  checkWrite(store.setPrefs({ context: ctx }));
  if (state.convId) saveNow(state.convId);
}

/** Set the firmware selectors from a CLI dump's header if the pilot left them on Auto. */
function adoptContext(text) {
  const v = parseVersion(text);
  if (!v.firmware || els.fw.value) return;
  const fw = v.firmware === "INAV" ? "inav" : v.firmware.toLowerCase();
  const versions = state.config?.firmwares?.[fw];
  if (!versions) return;
  els.fw.value = fw;
  populateVersions(fw);
  els.ver.value = fmt.matchVersion(v.version, versions.map(String));
  onContextChange();
  announce(`Firmware set to ${fmt.firmwareLabel(fw)} ${els.ver.value}`.trim());
}

// ---------------------------------------------------------------------------- conversations

function getDisplay(id) {
  if (!id) return state.display;
  let d = state.displays.get(id);
  if (!d) {
    d = store.loadDisplay(id);
    state.displays.set(id, d);
  }
  return d;
}

/** Display state as stored: no half-finished analyses, no raw analyzer JSON (size). */
function persistable(d) {
  return {
    context: d.context,
    turns: d.turns
      .filter((t) => !(t.role === "analysis" && t.status === "running"))
      .map((t) => (t._raw === undefined ? t : { ...t, _raw: undefined })),  // JSON drops undefined
  };
}

function saveNow(id) {
  clearTimeout(state.saveTimers.get(id));
  state.saveTimers.delete(id);
  const d = state.displays.get(id);
  if (d) checkWrite(store.saveDisplay(id, persistable(d)));
}

function saveSoon(id) {
  if (!id || state.saveTimers.has(id)) return;
  state.saveTimers.set(id, setTimeout(() => saveNow(id), 1500));
}

/**
 * Mark turns left "streaming" by a tab that closed or reloaded mid-answer: they can't
 * resume, so they offer Retry instead. Only call it while no other tab can be streaming
 * into the conversation (this tab holds its lock, or nobody does).
 */
function markOrphans(display) {
  const lastAssistant = display.turns.findLast((t) => t.role === "assistant");
  const orphans = display.turns.filter((t) => t.role === "assistant" && t.status === "streaming" && t !== state.stream?.turn);
  for (const t of orphans) {
    t.status = "interrupted";
    t.retryable = t === lastAssistant && !!t.request;
    if (display === state.display) state.views.get(t.id)?.render();
  }
  return orphans.length;
}

/** markOrphans unless another tab is still streaming that answer (its saves update it here). */
async function settleOrphans(id) {
  const display = getDisplay(id);
  if (!display.turns.some((t) => t.status === "streaming" && t !== state.stream?.turn)) return;
  if (!(await locks.heldElsewhere(id))) markOrphans(display);
}

/** `id` is given when the caller already holds the new conversation's lock. */
function ensureConversation(title, id = newId()) {
  if (state.convId) return state.convId;
  const { meta, result } = store.createConversation({ id, title, context: state.display.context });
  checkWrite(result);
  state.convId = meta.id;
  state.displays.set(meta.id, state.display);
  checkWrite(store.setPrefs({ lastConv: meta.id }));
  renderConversationList();
  renderTitle();
  return meta.id;
}

function openConversation(id) {
  if (id && !store.getConversation(id)) id = null;
  state.convId = id;
  state.display = id ? getDisplay(id) : { turns: [], context: { ...(store.getPrefs().context || {}) } };
  checkWrite(store.setPrefs({ lastConv: id }));
  renderThread();
  renderConversationList();
  syncContextSelectors();
  closeDrawer(false);
  if (id) settleOrphans(id);
}

function newChat() {
  openConversation(null);
  focus(els.input);
}

/** Stop writing a conversation that no longer exists: deleted here or in another tab. */
function forgetConversation(id) {
  if (state.stream?.convId === id) state.stream.controller.abort();
  for (const a of state.analyses.values()) if (a.convId === id) a.controller.abort();
  clearTimeout(state.saveTimers.get(id));
  state.saveTimers.delete(id);
  state.displays.delete(id);
}

async function deleteConversation(meta) {
  const ok = await confirmAction({ title: "Delete conversation?", text: `“${meta.title}” will be removed from this browser.` });
  if (!ok) return;
  forgetConversation(meta.id);
  checkWrite(store.deleteConversation(meta.id));
  if (state.convId === meta.id) openConversation(null);
  else renderConversationList();
  announce("Conversation deleted.");
  focus(els.newChat);
}

// ---------------------------------------------------------------------------- other tabs

/**
 * Another tab wrote to localStorage. The store always reads fresh, so this only refreshes
 * what's on screen, stops work on conversations deleted there, and reloads displays this
 * tab isn't writing itself (while it holds a conversation's lock its own copy is the
 * newest; the other tabs reload from its saves).
 */
function onStorage(e) {
  if (!persistent || (e.storageArea && e.storageArea !== storage)) return;
  const change = store.changeFromEvent(e);
  if (!change) return;
  const all = change.kind === "all";
  if (all || change.kind === "index") syncIndex();
  if (all || change.kind === "display") for (const id of all ? [...state.displays.keys()] : [change.id]) reloadDisplay(id);
  if (all || change.kind === "secret") updateHint();
}

function syncIndex() {
  const ids = new Set(store.listConversations().map((c) => c.id));
  for (const id of [...state.displays.keys()]) if (!ids.has(id)) forgetConversation(id);
  if (state.convId && !ids.has(state.convId)) {
    openConversation(null);
    showHint("The conversation you had open was deleted in another tab.");
    announce("This conversation was deleted in another tab.");
  } else {
    renderConversationList();
    renderTitle();
  }
}

function reloadDisplay(id) {
  if (!state.displays.has(id) || locks.heldHere(id)) return;
  state.displays.delete(id);
  if (id !== state.convId) return;
  state.display = getDisplay(id);
  syncContextSelectors();
  if (document.hidden) state.threadStale = true;  // render when the tab is looked at again
  else renderThread({ keepScroll: true });
  settleOrphans(id);
}

function onVisible() {
  if (document.hidden) return;
  if (state.threadStale) {
    state.threadStale = false;
    renderThread({ keepScroll: true });
  }
  // A tab that was streaming into this conversation may have closed since.
  if (state.convId) settleOrphans(state.convId);
}

const convHandlers = {
  onOpen: (id) => {
    openConversation(id);
    focus(els.input);
  },
  onRename: (id, title) => {
    if (title) checkWrite(store.renameConversation(id, title));
    renderConversationList();
    renderTitle();
    focus(els.convList.querySelector(`[data-id="${CSS.escape(id)}"] .conv-open`));
  },
  onDelete: (meta) => deleteConversation(meta),
};

function renderConversationList() {
  const list = store.listConversations();
  els.convList.replaceChildren(...list.map((m) => conversationItem(m, m.id === state.convId, convHandlers)));
  els.convEmpty.hidden = list.length > 0;
}

function renderTitle() {
  const meta = state.convId ? store.getConversation(state.convId) : null;
  const title = meta?.title || "New chat";
  els.title.textContent = title;
  document.title = meta ? `${title} · propwash` : "propwash";
  els.exportBtn.disabled = !state.display.turns.length;
}

// ---------------------------------------------------------------------------- thread

const assistantHandlers = {
  onRetry: (t) => retry(t),
  // `settings` is the field to focus ("key" or "password"; true in conversations saved before)
  onSettings: (b) => openSettings({ focus: typeof b?.settings === "string" ? b.settings : "key" }),
  fileNames: () => fileNameMap(),
  onScroll: () => maybeScroll(),
};

const analysisHandlers = {
  onAsk: (t) => askAboutAnalysis(t),
  onCancel: (t) => state.analyses.get(t.id)?.controller.abort(),
  // another log of a multi-log blackbox file: a fresh report for that log
  onPickLog: (t, index) => {
    const a = t.attachment || {};
    if (a.file_id) analyze({ file_id: a.file_id, name: a.name, kind: a.kind, size: a.size, source: a.source, log_index: index });
  },
};

function fileNameMap() {
  const m = {};
  for (const t of state.display.turns) for (const a of t.attachments || []) if (a.file_id) m[a.file_id] = a.name;
  for (const a of state.pending) if (a.file_id) m[a.file_id] = a.name;
  return m;
}

function turnElement(t) {
  if (t.role === "user") return userTurnView(t);
  if (t.role === "assistant") {
    const v = new AssistantView(t, assistantHandlers);
    state.views.set(t.id, v);
    return v.el;
  }
  return analysisTurnView(t, analysisHandlers);
}

function renderThread({ keepScroll = false } = {}) {
  const top = els.thread.scrollTop;
  state.views.clear();
  state.threadStale = false;
  const turns = state.display.turns;
  els.empty.hidden = turns.length > 0;
  els.turns.replaceChildren(...turns.map(turnElement));
  renderTitle();
  if (keepScroll && !state.stick) els.thread.scrollTop = top;  // the pilot is reading further up
  else if (turns.length) scrollToBottom(true);
  else els.thread.scrollTop = 0;  // the empty state reads from the top
}

function turnEl(id) {
  return els.turns.querySelector(`[data-turn-id="${CSS.escape(id)}"]`);
}

/** Insert or replace a turn's view if its conversation is on screen. */
function showTurn(convId, t, { replace = null } = {}) {
  if (convId !== state.convId) return;
  els.empty.hidden = true;
  const el = turnElement(t);
  const old = replace ? turnEl(replace) : turnEl(t.id);
  if (old) old.replaceWith(el);
  else {
    const turns = state.display.turns;
    const next = turns[turns.indexOf(t) + 1];
    const nextEl = next ? turnEl(next.id) : null;
    if (nextEl) nextEl.before(el);
    else els.turns.append(el);
  }
  renderTitle();
}

function atBottom() {
  const t = els.thread;
  return t.scrollHeight - t.scrollTop - t.clientHeight < 80;
}

function scrollToBottom(force = false) {
  if (force) state.stick = true;
  els.thread.scrollTop = els.thread.scrollHeight;
  els.jump.hidden = true;
}

function maybeScroll() {
  if (state.stick) scrollToBottom();
  else els.jump.hidden = false;
}

// ---------------------------------------------------------------------------- chat

function readyAttachments() {
  return state.pending.filter((a) => a.status === "ready");
}

function toDisplayAttachment(a) {
  const d = { name: a.name, kind: a.kind };
  if (a.size) d.size = a.size;
  if (a.file_id) d.file_id = a.file_id;
  if (a.log_index) d.log_index = a.log_index;
  if (a.source) d.source = a.source;
  return d;
}

function defaultMessage(atts) {
  const kinds = new Set(atts.map((a) => a.kind));
  if (kinds.has("blackbox")) return "Analyze this blackbox log and tell me what to fix.";
  if (kinds.has("ardupilot")) return "Analyze this ArduPilot log and tell me what to fix.";
  if (kinds.has("cli") || kinds.has("cli_text")) return "Review this configuration: is anything wrong, risky or out of date?";
  return "Take a look at the attached file.";
}

/** Open Settings instead of sending when chat still lacks a key or the host's password. */
function askFirst() {
  const missing = missingForChat();
  if (missing) openSettings(credentialPromptFor(missing));
  return !!missing;
}

/**
 * Send a message. With no arguments it takes the composer's text and ready attachments;
 * "Ask" buttons pass their own, and `clearComposer` when their text came from the composer.
 * The composer is only cleared once the turn has started. Resolves to whether it started.
 */
async function send({ text, attachments, clearComposer = false } = {}) {
  if (state.stream || state.starting) {  // one answer at a time
    showHint(state.stream && state.stream.convId !== state.convId
      ? "An answer is still coming in another conversation. Wait for it, or stop it with the stop button."
      : "Wait for the answer to finish, or stop it with the stop button.");
    return false;
  }
  const fromComposer = text === undefined;
  const atts = attachments ?? readyAttachments();
  let message = (text ?? els.input.value).trim();
  if (!message && !atts.length) {
    focus(els.input);
    return false;
  }
  if (fromComposer && state.pending.some((a) => a.status === "uploading")) {
    announce("Wait for the upload to finish, then send.");
    showHint("Wait for the upload to finish, then send.");
    return false;
  }
  if (askFirst()) return false;
  if (!message) message = defaultMessage(atts);
  const target = state.convId;
  const convId = target ?? newId();
  state.starting = true;
  let release;
  try {
    release = await claim(convId);
  } finally {
    state.starting = false;
  }
  if (!release) return false;
  if (state.convId !== target) {  // the pilot switched conversations while the lock was taken
    release();
    return false;
  }
  ensureConversation(fmt.titleFromMessage(message, atts), convId);
  const display = getDisplay(convId);
  markOrphans(display);  // with the lock held, any other "streaming" turn is dead
  const context = currentContext();
  const model = els.model.value || state.config?.default_model || "";
  const userTurn = { id: newId(), role: "user", text: message, attachments: atts.map(toDisplayAttachment), context, ts: Date.now() };
  display.turns.push(userTurn);
  showTurn(convId, userTurn);
  if (fromComposer || clearComposer) {
    els.input.value = "";
    autosize();
  }
  state.pending = state.pending.filter((a) => !atts.includes(a));
  renderAttachments();
  updateHint();
  startAssistantTurn(convId, { message, attachments: atts.map(fmt.wireAttachment), context, model }, { release });
  return true;
}

/** `release` gives the conversation's lock back when the stream ends. */
function startAssistantTurn(convId, request, { at = null, replaceId = null, release } = {}) {
  const display = getDisplay(convId);
  for (const t of display.turns) {
    if (t.retryable) {  // only the newest exchange can be retried
      t.retryable = false;
      delete t.request;
      state.views.get(t.id)?.render(-1);
    }
  }
  const history = store.loadHistory(convId);
  const turn = {
    id: newId(), role: "assistant", status: "streaming", model: request.model, blocks: [], sources: [],
    usage: null, request, historyLen: history.length, ts: Date.now(),
  };
  if (at === null) display.turns.push(turn);
  else display.turns.splice(at, 0, turn);
  showTurn(convId, turn, { replace: replaceId });
  scrollToBottom(true);
  checkWrite(store.touch(convId));
  renderConversationList();
  saveNow(convId);
  const controller = new AbortController();
  state.stream = { convId, turn, controller };
  setBusy(true);
  announce("Sent.");
  runStream(convId, turn, history, controller, release);
}

/** `settings`: the Settings field that can fix this ("key" or "password"), or false. */
function errorBlock(e) {
  const code = String(e.code || "error");
  let message = String(e.message || "Something went wrong.");
  const both = keyMode() === "both";
  const limited = e.status === 429 || /rate.?limit/i.test(code);
  if (limited) {
    if (e.retryAfter && !/try again|retry in/i.test(message)) message += ` Try again in ${fmt.formatWait(e.retryAfter)}.`;
    if (both && !store.getSecret("apiKey") && !/own API key/i.test(message)) message += " You can also add your own API key in Settings.";
  }
  const settings = credentialPromptFor(code, e.retryAfter)?.focus ??
    ((fmt.isKeyError(code) && keyMode() !== "server") || (limited && both) ? "key" : false);
  return { type: "error", code, message, settings, retryAfter: Number.isFinite(e.retryAfter) ? e.retryAfter : null };
}

/**
 * Open Settings for a chat the server refused over its credentials (a 429 only shows its
 * wait). The config is fetched again first: the host may have set a password or changed the
 * key mode since this page loaded, and Settings shows the fields the config asks for.
 */
async function askForCredentials(e) {
  await loadConfig();
  openSettings(credentialPromptFor(e.code, e.retryAfter) ?? { focus: "key", reason: e.message });
}

async function runStream(convId, turn, history, controller, release = () => {}) {
  const { message, attachments, context, model } = turn.request;
  const body = { history, message, attachments, context };
  if (model) body.model = model;
  const blocks = turn.blocks;
  const view = () => (convId === state.convId ? state.views.get(turn.id) : null);
  const touch = (index = null) => {
    view()?.render(index);
    saveSoon(convId);
  };
  let said = "";
  const say = (msg) => {
    if (msg !== said && convId === state.convId) {
      said = msg;
      announce(msg);
    }
  };

  const onEvent = (type, data) => {
    const last = blocks.at(-1);
    switch (type) {
      case "start":
        if (typeof data.model === "string") turn.model = data.model;
        touch(-1);
        break;
      case "thinking":
        if (last?.type === "thinking") {
          last.text = (last.text + (data.text ?? "")).slice(-THINKING_MAX);
          touch(blocks.length - 1);
        } else {
          blocks.push({ type: "thinking", text: String(data.text ?? "") });
          touch();
        }
        say("Thinking.");
        break;
      case "text":
        if (last?.type === "text") {
          last.text += data.text ?? "";
          touch(blocks.length - 1);
        } else {
          blocks.push({ type: "text", text: String(data.text ?? "") });
          touch();
        }
        say("Writing the answer.");
        break;
      case "tool_start":
        blocks.push({
          type: "tool", id: String(data.id ?? ""), name: String(data.name ?? "tool"), input: data.input ?? {},
          server: !!data.server, status: "running",
        });
        touch();
        say(`${fmt.toolVerb(data.name, true)}.`);
        break;
      case "tool_end": {
        let i = blocks.findLastIndex((b) => b.type === "tool" && b.id === String(data.id));
        if (i === -1) {
          blocks.push({ type: "tool", id: String(data.id ?? ""), name: String(data.name ?? "tool"), input: {}, server: false, status: "running" });
          i = blocks.length - 1;
        }
        const b = blocks[i];
        b.status = data.ok === false ? "failed" : "ok";
        b.summary = typeof data.summary === "string" ? data.summary : "";
        b.plots = fmt.plotUrls(data.plots, b.input?.file_id);
        touch(i);
        break;
      }
      case "source":
        if (typeof data.url === "string" && !turn.sources.some((s) => s.url === data.url)) {
          turn.sources.push({ title: String(data.title ?? ""), url: data.url, kind: String(data.kind ?? "") });
          touch(-1);
        }
        break;
      case "notice":
        blocks.push({ type: "notice", message: String(data.message ?? "") });
        touch();
        break;
      case "usage":
        turn.usage = data;
        break;
      case "history": {
        const msgs = Array.isArray(data.messages) ? data.messages : [];
        checkWrite(store.appendHistory(convId, msgs));
        turn.historyAppended = (turn.historyAppended ?? 0) + msgs.length;
        break;
      }
      case "error":
        // retry_after: Anthropic's own rate limit, reported inside the stream
        blocks.push(errorBlock({ code: data.code, message: data.message, retryAfter: Number(data.retry_after) || null }));
        turn.status = "error";
        touch();
        break;
      default:
        break;  // "done" is reported by api.chat's result; unknown types are ignored
    }
  };

  let permanent = false;
  try {
    const { done } = await api.chat(body, { onEvent, signal: controller.signal });
    if (turn.status === "streaming") {
      if (done) turn.status = "done";
      else {
        turn.status = "interrupted";
        blocks.push({ type: "error", code: "stream_interrupted", message: "The connection closed before the answer finished." });
      }
    }
  } catch (e) {
    if (e?.name === "AbortError") turn.status = "stopped";
    else {
      turn.status = "error";
      permanent = isPermanent(e);
      blocks.push(errorBlock(e));
      const action = fmt.credentialAction(e.status, e.code);
      if (action === "token") promptToken(e.message);
      else if (action === "settings") askForCredentials(e);
    }
  } finally {
    state.stream = null;
    if (turn.status === "done" || permanent) delete turn.request;
    turn.retryable = !!turn.request;
    const v = view();
    v?.flush();
    v?.render();
    setBusy(false);
    saveNow(convId);
    release();
    say(turn.status === "done" ? "Answer complete." : turn.status === "stopped" ? "Stopped."
      : turn.retryable ? "The answer failed. Retry is available." : "The answer failed.");
    maybeScroll();
  }
}

async function retry(t) {
  if (state.stream || state.starting || !t.request || !state.convId || askFirst()) return;
  const convId = state.convId;
  state.starting = true;
  let release;
  try {
    release = await claim(convId);
  } finally {
    state.starting = false;
  }
  if (!release) return;
  const display = getDisplay(convId);
  const at = display.turns.indexOf(t);
  if (state.convId !== convId || at === -1 || !t.request) {
    release();
    return;
  }
  const { request } = t;
  // Drop whatever this failed exchange added to history, then ask again from the same point,
  // unless another tab has added to the conversation since: its exchange would go too.
  if (Number.isInteger(t.historyLen)) {
    const r = store.truncateHistory(convId, t.historyLen, t.historyLen + (t.historyAppended ?? 0));
    if (r.error === "conflict") {
      t.retryable = false;
      delete t.request;
      state.views.get(t.id)?.render();
      saveNow(convId);
      release();
      showHint("This conversation has moved on in another tab since that answer failed, so it can't be retried. Ask again instead.");
      return;
    }
    checkWrite(r);
  }
  markOrphans(display);
  display.turns.splice(at, 1);
  state.views.delete(t.id);
  startAssistantTurn(convId, request, { at, replaceId: t.id, release });
}

function stop() {
  state.stream?.controller.abort();
}

function setBusy(busy) {
  els.send.classList.toggle("stop", busy);
  els.send.setAttribute("aria-label", busy ? "Stop the answer" : "Send");
  els.send.title = busy ? "Stop" : "Send (Enter)";
  els.send.replaceChildren(icon(busy ? "stop" : "send"));
  els.composer.setAttribute("aria-busy", busy ? "true" : "false");
}

function copyAnswer(turnId) {
  const t = state.display.turns.find((x) => x.id === turnId);
  const text = (t?.blocks || []).filter((b) => b.type === "text").map((b) => b.text).join("\n\n").trim();
  return copyText(text);
}

// ---------------------------------------------------------------------------- analyze without AI

async function analyze(att) {
  const target = state.convId;
  const convId = target ?? newId();
  const release = await claim(convId);
  if (!release) return;
  if (state.convId !== target) {
    release();
    return;
  }
  ensureConversation(`Analysis: ${att.name}`, convId);
  const display = getDisplay(convId);
  const attachment = toDisplayAttachment(att);
  if (att.kind === "cli_text") attachment.text = att.text;
  const turn = { id: newId(), role: "analysis", status: "running", attachment, started: Date.now() };
  display.turns.push(turn);
  showTurn(convId, turn);
  scrollToBottom(true);
  const controller = new AbortController();
  state.analyses.set(turn.id, { controller, convId });
  announce(`Analyzing ${att.name}.`);
  const body = att.kind === "cli_text" ? { text: att.text } : { file_id: att.file_id };
  if (att.log_index) body.log_index = att.log_index;
  // The static build runs the analyzer in this browser; its first use downloads Python, so say so.
  const unwatch = api.analyzerProgress?.((msg) => {
    turn.progress = String(msg);
    const el = turnEl(turn.id)?.querySelector(".run-status");
    if (el) el.textContent = turn.progress;
  });
  try {
    const result = await api.analyze(body, { signal: controller.signal });
    turn.card = fmt.summarizeAnalysis(result, { kind: att.kind, name: att.name, fileId: att.file_id });
    turn.status = turn.card.error ? "error" : "done";
    try {
      if (JSON.stringify(result).length <= RAW_MAX) turn._raw = result;
    } catch { /* not serializable: skip the raw view */ }
    const dx = turn.card.diagnosis;
    announce(turn.card.error ? `Analysis failed: ${turn.card.error}`
      : dx ? `Diagnosis ready: ${dx.title}. ${dx.issues.length} issue${dx.issues.length === 1 ? "" : "s"}.`
        : `Analysis complete: ${turn.card.findings.length} findings.`);
  } catch (e) {
    if (e?.name === "AbortError") {
      display.turns.splice(display.turns.indexOf(turn), 1);
      if (convId === state.convId) turnEl(turn.id)?.remove();
      announce("Analysis cancelled.");
      return;
    }
    turn.status = "error";
    // analysis_failed carries the file's log list, so the pilot can pick another log.
    turn.card = fmt.summarizeAnalysis({ error: e.message, logs: e.details?.logs }, { kind: att.kind, name: att.name });
    if (isTokenError(e)) promptToken(e.message);
    announce(`Analysis failed: ${e.message}`);
  } finally {
    unwatch?.();
    delete turn.progress;
    state.analyses.delete(turn.id);
    saveNow(convId);
    release();
  }
  showTurn(convId, turn);
  // Land on the top of the finished card (headline, stats) rather than its last plot.
  if (convId === state.convId && state.stick) turnEl(turn.id)?.scrollIntoView({ block: "start" });
}

function askAboutAnalysis(t) {
  const a = t.attachment || {};
  // The log the card is about: the one picked, else the one the analyzer chose (the largest).
  const logIndex = a.log_index ?? t.card?.logIndex ?? null;
  const att = a.kind === "cli_text"
    ? { kind: "cli_text", name: a.name, text: a.text, size: a.size, source: a.source }
    : { file_id: a.file_id, name: a.name, kind: a.kind, size: a.size, log_index: logIndex };
  if (att.kind === "cli_text" && !att.text) return;
  const what = logIndex ? `log ${logIndex} of ${a.name}` : a.name;
  const ask = t.card?.diagnosis
    ? `The blackbox doctor diagnosed ${what}. Walk me through it: what's really wrong, how sure we can be, and what I should change first.`
    : `I ran the analyzer on ${what}. Explain the findings and what I should change, most important first.`;
  send({ text: ask, attachments: [att] });
}

// ---------------------------------------------------------------------------- attachments

const attHandlers = {
  onRemove: (a) => {
    a.abort?.abort();
    state.pending = state.pending.filter((x) => x !== a);
    renderAttachments();
    updateHint();
    focus(els.input);
  },
  onAnalyze: (a) => analyze(a),
  onAsk: (a) => {
    const text = els.input.value.trim();
    send({
      text: text || "Review this configuration from my flight controller: is anything wrong, risky or out of date?",
      attachments: [a], clearComposer: !!text,
    });
  },
  onLogChange: (a, index) => { a.log_index = index; },
};

function slotsLeft() {
  return fmt.MAX_ATTACHMENTS - state.pending.filter((a) => a.status !== "error").length;
}

const FULL = `A message can carry ${fmt.MAX_ATTACHMENTS} attachments. Remove one, or send these first.`;

function renderAttachments() {
  // Keep keyboard focus on the same chip control across re-renders.
  const active = document.activeElement;
  const chip = active?.closest?.(".att");
  const label = active?.getAttribute?.("aria-label");
  els.attachments.replaceChildren(...state.pending.map((a) => attachmentChip(a, attHandlers)));
  els.attachments.hidden = !state.pending.length;
  if (chip && label) {
    const again = els.attachments.querySelector(`.att[data-id="${CSS.escape(chip.dataset.id)}"] [aria-label="${CSS.escape(label)}"]`);
    if (again) again.focus();
    else if (!els.attachments.contains(document.activeElement)) focus(els.input);
  }
}

function addFiles(files) {
  const maxMb = state.config?.max_upload_mb;
  const room = Math.max(0, slotsLeft());
  if (files.length > room) {
    const left = files.length - room;
    const msg = `A message can carry ${fmt.MAX_ATTACHMENTS} attachments, so ${left === 1 ? "1 file wasn't" : `${left} files weren't`} added. ` +
      "Remove one, or send these first.";
    showHint(msg);
    announce(msg);
    files = files.slice(0, room);
  }
  for (const file of files) {
    const a = { localId: newId(), status: "uploading", progress: 0, name: file.name, size: file.size, kind: null, source: "file" };
    state.pending.push(a);
    if (maxMb && file.size > maxMb * 1024 * 1024) {
      a.status = "error";
      a.error = `Larger than this server's ${maxMb} MB limit.`;
      continue;
    }
    a.abort = new AbortController();
    api.upload(file, {
      signal: a.abort.signal,
      onProgress: (p) => {
        a.progress = p;
        const bar = els.attachments.querySelector(`.att[data-id="${CSS.escape(a.localId)}"] progress`);
        if (bar) bar.value = p;
      },
    }).then((r) => {
      Object.assign(a, {
        status: "ready", file_id: r.file_id, name: r.name || a.name, size: r.size ?? a.size,
        kind: r.kind || "unknown", logs: Array.isArray(r.logs) ? r.logs : null,
      });
      announce(`${a.name} uploaded: ${fmt.kindLabel(a.kind)}.`);
      // A blackbox log on its own goes straight to the doctor (no key needed); with a question
      // typed, it stays attached for the chat and Analyze is one click away.
      if (a.kind === "blackbox" && !els.input.value.trim() && state.pending.includes(a)) {
        state.pending = state.pending.filter((x) => x !== a);
        renderAttachments();
        updateHint();
        analyze(a);
      }
    }).catch((e) => {
      if (e?.name === "AbortError") return;
      a.status = "error";
      a.error = e.message;
      if (isTokenError(e)) promptToken(e.message);
      announce(`Upload failed: ${e.message}`);
    }).finally(() => {
      delete a.abort;
      if (state.pending.includes(a)) renderAttachments();
    });
  }
  renderAttachments();
}

function addCliText(text, name, source) {
  if (slotsLeft() <= 0) return { ok: false, error: FULL };
  const bytes = new TextEncoder().encode(text).length;
  if (bytes > fmt.CLI_TEXT_MAX_BYTES) {
    return {
      ok: false,
      error: `That's ${fmt.formatBytes(bytes)}; inline CLI text is limited to ${fmt.formatBytes(fmt.CLI_TEXT_MAX_BYTES)}. ` +
        "Save it as a .txt file and attach it instead.",
    };
  }
  const a = { localId: newId(), status: "ready", kind: "cli_text", name, text, size: bytes, source };
  state.pending.push(a);
  renderAttachments();
  adoptContext(text);
  updateHint();
  return { ok: true, attachment: a };
}

function cliName(prefix, text) {
  const v = parseVersion(text);
  if (!v.firmware) return `${prefix}: CLI text`;
  return `${prefix}: ${v.firmware} ${v.version}${v.board || v.target ? ` · ${v.board || v.target}` : ""}`;
}

// ---------------------------------------------------------------------------- paste dialog

function openPaste() {
  els.pasteText.value = "";
  els.pasteError.hidden = true;
  updatePasteCount();
  openDialog(els.pasteDialog, els.pasteText);
}

function updatePasteCount() {
  const bytes = new TextEncoder().encode(els.pasteText.value).length;
  els.pasteCount.textContent = `${fmt.formatBytes(bytes) || "0 B"} of ${fmt.formatBytes(fmt.CLI_TEXT_MAX_BYTES)}`;
  els.pasteCount.classList.toggle("over", bytes > fmt.CLI_TEXT_MAX_BYTES);
}

function submitPaste(e) {
  e.preventDefault();
  const text = els.pasteText.value.trim();
  if (!text) {
    els.pasteError.textContent = "Paste the output of diff all first.";
    els.pasteError.hidden = false;
    focus(els.pasteText);
    return;
  }
  const r = addCliText(`${text}\n`, cliName("Pasted CLI", text), "paste");
  if (!r.ok) {
    els.pasteError.textContent = r.error;
    els.pasteError.hidden = false;
    return;
  }
  els.pasteDialog.close();
  announce(`Attached ${r.attachment.name}.`);
  focus(els.input);
}

// ---------------------------------------------------------------------------- USB (Web Serial)

const USB_STEPS = { open: "Opening the port", enter: "Entering the CLI", exit: "Sending exit: the flight controller reboots without saving" };

function openUsb() {
  const s = serialSupport();
  byId("usb-unsupported").hidden = s.ok;
  byId("usb-intro").hidden = !s.ok;
  byId("usb-progress").hidden = true;
  els.usbError.hidden = true;
  els.usbSteps.replaceChildren();
  if (!s.ok) byId("usb-unsupported-text").textContent = s.message;
  els.usbConnect.hidden = !s.ok;
  els.usbConnect.disabled = false;
  els.usbPasteInstead.hidden = s.ok;
  els.usbCancel.textContent = s.ok ? "Cancel" : "Close";
  openDialog(els.usbDialog, s.ok ? els.usbConnect : els.usbPasteInstead);
}

function usbStatus(s) {
  byId("usb-intro").hidden = true;
  byId("usb-progress").hidden = false;
  for (const li of els.usbSteps.querySelectorAll("li.active")) {
    li.classList.replace("active", "done");
    li.querySelector(".step-mark").replaceChildren(icon("check", "icon tiny"));
  }
  const label = s.step === "command" ? `Running ${s.command}` : USB_STEPS[s.step] || s.step;
  els.usbSteps.append(h("li", { class: "active" }, h("span", { class: "step-mark" }, spinner()), h("span", { text: label })));
  els.usbCancel.textContent = "Cancel read";
}

/** `exitSent`: the step still running is the `exit` that went out, so it finished. */
function usbFail(message, { exitSent = false } = {}) {
  els.usbError.textContent = message;
  els.usbError.hidden = false;
  for (const li of els.usbSteps.querySelectorAll("li.active")) {
    li.classList.replace("active", exitSent ? "done" : "failed");
    li.querySelector(".step-mark").replaceChildren(icon(exitSent ? "check" : "x", "icon tiny"));
  }
}

async function connectUsb() {
  if (state.usbRead) return;
  if (slotsLeft() <= 0) {  // before the read, so its result isn't thrown away
    els.usbSteps.replaceChildren();
    usbFail(FULL);
    return;
  }
  const controller = new AbortController();
  state.usbRead = controller;
  els.usbError.hidden = true;
  els.usbSteps.replaceChildren();
  // readFlightController calls requestPort synchronously, inside this click's user activation.
  const reading = readFlightController({ commands: DEFAULT_COMMANDS, showAll: els.usbShowAll.checked, signal: controller.signal, onStatus: usbStatus });
  els.usbConnect.disabled = true;
  try {
    const result = await reading;
    if (!result) {  // chooser closed without a port
      els.usbConnect.disabled = false;
      return;
    }
    const r = addCliText(result.text, `FC read via USB: ${result.description}`, "usb");
    if (!r.ok) {
      usbFail(r.error);
      return;
    }
    els.usbDialog.close();
    if (result.incomplete.length) {
      banner("usb", `The flight controller's prompt didn't come back after "${result.incomplete.join('", "')}", ` +
        "so that output may be incomplete.", { tone: "warn" });
    }
    announce(`Read ${result.description}. Attached; use Analyze or Ask.`);
    focus(els.attachments.querySelector(`.att[data-id="${CSS.escape(r.attachment.localId)}"] .btn`) ?? els.input);
  } catch (e) {
    // Whether the FC was left in CLI mode depends on how far the read got (serial.js runSession).
    const stuck = e?.enteredCli && !e.exitSent
      ? " The flight controller may still be in CLI mode: unplug it and plug it back in. Nothing was saved." : "";
    const exitSent = !!e?.exitSent;
    if (e?.name === "AbortError") {
      usbFail(exitSent ? "Cancelled. propwash sent exit, so the flight controller rebooted without saving."
        : e.enteredCli ? `Cancelled.${stuck}` : "Cancelled before anything was sent to the flight controller.", { exitSent });
    } else {
      usbFail(`${e?.message || String(e)}${stuck}`, { exitSent });
    }
    els.usbConnect.disabled = false;
    els.usbConnect.textContent = "Try again";
  } finally {
    state.usbRead = null;
    els.usbCancel.textContent = "Close";
  }
}

// ---------------------------------------------------------------------------- settings

function renderServerInfo() {
  const cfg = state.config;
  const hl = state.health;
  const rows = [];
  if (cfg) {
    const modes = cfg.server_key_password_required
      ? { server: "the host's key, with their password", both: "your key, or the host's with their password" }
      : { server: "the server's key pays", byok: "bring your own key", both: "your key if set, else the server's" };
    rows.push(["Model access", modes[cfg.key_mode] ?? String(cfg.key_mode)]);
    rows.push(["Models", (cfg.models || []).map(fmt.modelLabel).join(", ")]);
    rows.push(["Web search", cfg.web_search ? "on" : "off"]);
    rows.push(["Max upload", `${cfg.max_upload_mb} MB`]);
  }
  if (hl) {
    rows.push(["Index", hl.index_ready ? `ready, ${fmt.formatCount(hl.settings)} settings, ${fmt.formatCount(hl.boards)} boards` : "not built"]);
    if (hl.version) rows.push(["Version", String(hl.version)]);
  }
  if (!rows.length) rows.push(["Status", "not connected"]);
  els.serverInfo.replaceChildren(...rows.flatMap(([k, v]) => [h("dt", { text: k }), h("dd", { text: v })]));
}

// The secrets as the settings dialog showed them. Save writes only the fields the pilot
// changed, so an untouched field can't restore a key another tab has since removed.
let shownSecrets = { apiKey: "", hostPassword: "", token: "" };

/**
 * Settings shows the ways in that the server offers, and any secret this browser has saved
 * (fmt.settingsLayout): byok, the user's key; server with a password, the host's password;
 * both, the two as separate options (the key wins when both are saved, as on the server).
 */
function openSettings({ focus: which, reason } = {}) {
  shownSecrets = { apiKey: store.getSecret("apiKey"), hostPassword: store.getSecret("hostPassword"), token: store.getSecret("token") };
  const layout = fmt.settingsLayout(state.config, { which, saved: shownSecrets, tokenRequired: state.tokenRequired });
  els.keySection.hidden = !layout.key;
  els.passwordSection.hidden = !layout.password;
  els.tokenSection.hidden = !layout.token;
  byId("key-label").textContent = layout.keyLabel;
  byId("key-mode-text").textContent = layout.keyText;
  byId("password-label").textContent = layout.passwordLabel;
  byId("password-mode-text").textContent = layout.passwordText;
  els.apiKey.value = shownSecrets.apiKey;
  els.password.value = shownSecrets.hostPassword;
  for (const [input, toggle] of [[els.apiKey, els.toggleKey], [els.password, els.togglePassword]]) {
    input.type = "password";
    toggle.textContent = "Show";
    toggle.setAttribute("aria-pressed", "false");
  }
  els.passwordError.hidden = true;
  els.accessToken.value = shownSecrets.token;
  els.settingsReason.textContent = reason || "";
  els.settingsReason.hidden = !reason;
  const used = store.usage();
  const count = store.listConversations().length;
  byId("storage-usage").textContent = persistent
    ? `${count} conversation${count === 1 ? "" : "s"} saved in this browser (${fmt.formatBytes(used) || "0 B"} of roughly 5 MB).`
    : "This browser is blocking site storage: nothing is saved after the tab closes.";
  renderServerInfo();
  const fields = { key: els.apiKey, password: els.password, token: els.accessToken };
  const shown = (input) => !input.closest("section").hidden;
  const target = (fields[which] && shown(fields[which]) ? fields[which] : Object.values(fields).find(shown)) ??
    els.settingsForm.querySelector("[type=submit]");
  openDialog(els.settingsDialog, target);
}

function saveSettings(e) {
  e.preventDefault();
  const visible = { key: !els.keySection.hidden, password: !els.passwordSection.hidden, token: !els.tokenSection.hidden };
  const entered = { apiKey: els.apiKey.value, hostPassword: els.password.value, token: els.accessToken.value };
  const { error, changes } = fmt.settingsChanges(shownSecrets, entered, visible);
  if (error) {
    els.passwordError.textContent = error.message;
    els.passwordError.hidden = false;
    focus(els.password);
    return;
  }
  for (const [name, value] of Object.entries(changes)) checkWrite(store.setSecret(name, value));
  // a new token, or one entered while the config couldn't load (it needed the token)
  const reload = "token" in changes || (visible.token && !state.config);
  els.settingsDialog.close();
  updateHint();
  if (reload) {
    loadConfig();
    loadHealth();
  }
  announce("Settings saved.");
}

function promptToken(message) {
  state.tokenRequired = true;
  const reason = message && !/^Request failed/.test(message)
    ? `${message}${/token/i.test(message) ? "" : " This server needs an access token."}`
    : "This server needs an access token.";
  openSettings({ focus: "token", reason });
}

// ---------------------------------------------------------------------------- composer

function autosize() {
  const t = els.input;
  t.style.height = "auto";
  t.style.height = `${Math.min(t.scrollHeight, Math.round(window.innerHeight * 0.4))}px`;
}

function showHint(text, action) {
  replace(els.hint, h("span", { text }), action ? h("button", { type: "button", class: "btn small ghost", text: action.label, onclick: action.run }) : null);
  els.hint.hidden = false;
}

function updateHint() {
  const missing = missingForChat();
  const prompt = missing ? credentialPromptFor(missing) : null;
  if (prompt) showHint(prompt.hint, { label: prompt.action, run: () => openSettings(prompt) });
  else els.hint.hidden = true;
}

function onComposerPaste(e) {
  const text = e.clipboardData?.getData("text/plain") ?? "";
  if (text.length < 600 || !fmt.looksLikeCli(text)) return;
  e.preventDefault();
  const r = addCliText(`${text.trim()}\n`, cliName("Pasted CLI", text), "paste");
  if (r.ok) {
    announce(`That looked like CLI output, so it was attached as ${r.attachment.name}.`);
    showHint("That looked like CLI output, so it was attached instead of pasted. Add your question and send, or press Analyze.");
  } else {
    showHint(r.error);
  }
}

// ---------------------------------------------------------------------------- drawer (narrow screens)

const narrow = window.matchMedia("(max-width: 820px)");

function openDrawer() {
  els.app.classList.add("drawer-open");
  els.scrim.hidden = false;
  els.main.inert = true;
  els.openDrawer.setAttribute("aria-expanded", "true");
  focus(els.newChat);
}

function closeDrawer(restoreFocus = true) {
  if (!els.app.classList.contains("drawer-open")) return;
  els.app.classList.remove("drawer-open");
  els.scrim.hidden = true;
  els.main.inert = false;
  els.openDrawer.setAttribute("aria-expanded", "false");
  if (restoreFocus) focus(els.openDrawer);
}

// ---------------------------------------------------------------------------- export

function exportConversation() {
  if (!state.display.turns.length) return;
  const meta = state.convId ? store.getConversation(state.convId) : null;
  const title = meta?.title || "propwash conversation";
  const slug = title.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 60) || "conversation";
  downloadText(`propwash-${slug}.md`, fmt.conversationToMarkdown(title, state.display.turns));
}

// ---------------------------------------------------------------------------- wiring

function wire() {
  els = {
    app: byId("app"), sidebar: byId("sidebar"), scrim: byId("scrim"), main: byId("main"),
    openDrawer: byId("open-drawer"), closeDrawer: byId("close-drawer"), newChat: byId("new-chat"),
    convList: byId("conv-list"), convEmpty: byId("conv-empty"), readout: byId("readout"), openSettings: byId("open-settings"),
    title: byId("conv-title"), exportBtn: byId("export-md"), banners: byId("banners"),
    thread: byId("thread"), empty: byId("empty-state"), turns: byId("turns"), jump: byId("jump-latest"),
    composer: byId("composer"), attachments: byId("attachments"), input: byId("composer-input"),
    attach: byId("attach-btn"), fileInput: byId("file-input"), paste: byId("paste-btn"), usb: byId("usb-btn"),
    fw: byId("fw-select"), ver: byId("ver-select"), model: byId("model-select"), send: byId("send-btn"),
    hint: byId("composer-hint"), live: byId("live"),
    settingsDialog: byId("settings-dialog"), settingsForm: byId("settings-form"), settingsReason: byId("settings-reason"),
    keySection: byId("key-section"), apiKey: byId("api-key"), toggleKey: byId("toggle-key"),
    passwordSection: byId("password-section"), password: byId("host-password"), togglePassword: byId("toggle-password"),
    passwordError: byId("password-error"), tokenSection: byId("token-section"),
    accessToken: byId("access-token"), serverInfo: byId("server-info"),
    pasteDialog: byId("paste-dialog"), pasteForm: byId("paste-form"), pasteText: byId("paste-text"),
    pasteError: byId("paste-error"), pasteCount: byId("paste-count"),
    usbDialog: byId("usb-dialog"), usbConnect: byId("usb-connect"), usbCancel: byId("usb-cancel"),
    usbPasteInstead: byId("usb-paste-instead"), usbShowAll: byId("usb-show-all"), usbSteps: byId("usb-steps"), usbError: byId("usb-error"),
    confirmDialog: byId("confirm-dialog"), confirmOk: byId("confirm-ok"),
  };

  // sidebar
  els.newChat.addEventListener("click", newChat);
  els.openSettings.addEventListener("click", () => openSettings());
  els.openDrawer.addEventListener("click", openDrawer);
  els.closeDrawer.addEventListener("click", () => closeDrawer());
  els.scrim.addEventListener("click", () => closeDrawer());
  narrow.addEventListener("change", () => closeDrawer(false));
  els.exportBtn.addEventListener("click", exportConversation);

  // composer
  els.composer.addEventListener("submit", (e) => {
    e.preventDefault();
    if (state.stream) stop();
    else send();
  });
  els.input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      if (!state.stream) send();
    }
  });
  els.input.addEventListener("input", autosize);
  els.input.addEventListener("paste", onComposerPaste);
  els.attach.addEventListener("click", () => els.fileInput.click());
  els.fileInput.addEventListener("change", () => {
    if (els.fileInput.files?.length) addFiles([...els.fileInput.files]);
    els.fileInput.value = "";
  });
  els.paste.addEventListener("click", openPaste);
  els.usb.addEventListener("click", openUsb);
  els.fw.addEventListener("change", () => {
    populateVersions(els.fw.value);
    onContextChange();
  });
  els.ver.addEventListener("change", onContextChange);
  els.model.addEventListener("change", () => checkWrite(store.setPrefs({ model: els.model.value })));

  // drag and drop files anywhere in the chat pane
  let dragDepth = 0;
  const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
  els.main.addEventListener("dragenter", (e) => {
    if (!hasFiles(e)) return;
    dragDepth++;
    els.composer.classList.add("dragging");
  });
  els.main.addEventListener("dragover", (e) => {
    if (hasFiles(e)) e.preventDefault();
  });
  els.main.addEventListener("dragleave", () => {
    if (--dragDepth <= 0) {
      dragDepth = 0;
      els.composer.classList.remove("dragging");
    }
  });
  els.main.addEventListener("drop", (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    dragDepth = 0;
    els.composer.classList.remove("dragging");
    addFiles([...e.dataTransfer.files]);
  });

  // thread
  els.thread.addEventListener("scroll", () => {
    state.stick = atBottom();
    if (state.stick) els.jump.hidden = true;
  }, { passive: true });
  els.jump.addEventListener("click", () => {
    scrollToBottom(true);
    focus(els.input);
  });
  els.turns.addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-action]");
    if (!btn) return;
    let ok = false;
    if (btn.dataset.action === "copy-code") {
      ok = await copyText(btn.closest(".codeblock")?.querySelector("pre")?.textContent ?? "");
    } else if (btn.dataset.action === "copy-answer") {
      ok = await copyAnswer(btn.closest("[data-turn-id]")?.dataset.turnId);
    } else return;
    const label = btn.lastChild;
    const before = label?.textContent;
    if (label) label.textContent = ok ? "Copied" : "Copy failed";
    announce(ok ? "Copied to the clipboard." : "Couldn't copy.");
    setTimeout(() => { if (label) label.textContent = before; }, 1600);
  });
  els.empty.addEventListener("click", (e) => {
    if (e.target.closest("#doctor-drop")) {
      els.fileInput.click();
      return;
    }
    const ex = e.target.closest(".example");
    if (!ex) return;
    els.input.value = ex.dataset.prompt || "";
    autosize();
    if (ex.dataset.action === "paste") openPaste();
    else if (ex.dataset.action === "attach") {
      focus(els.input);
      els.fileInput.click();
    } else focus(els.input);
  });

  // dialogs
  wireDialog(els.settingsDialog);
  wireDialog(els.pasteDialog);
  wireDialog(els.confirmDialog);
  wireDialog(els.usbDialog, {
    onCancel: () => {
      if (!state.usbRead) return true;
      state.usbRead.abort();  // Esc during a read cancels it; the dialog stays to show the outcome
      return false;
    },
  });
  els.settingsForm.addEventListener("submit", saveSettings);
  for (const [input, toggle] of [[els.apiKey, els.toggleKey], [els.password, els.togglePassword]]) {
    toggle.addEventListener("click", () => {
      const show = input.type === "password";
      input.type = show ? "text" : "password";
      toggle.textContent = show ? "Hide" : "Show";
      toggle.setAttribute("aria-pressed", String(show));
    });
  }
  byId("clear-key").addEventListener("click", () => {
    els.apiKey.value = "";
    shownSecrets.apiKey = "";
    checkWrite(store.setSecret("apiKey", ""));
    updateHint();
    announce("Saved API key removed.");
    focus(els.apiKey);
  });
  byId("clear-password").addEventListener("click", () => {
    els.password.value = "";
    shownSecrets.hostPassword = "";
    els.passwordError.hidden = true;
    checkWrite(store.setSecret("hostPassword", ""));
    updateHint();
    announce("Saved password removed.");
    focus(els.password);
  });
  els.password.addEventListener("input", () => { els.passwordError.hidden = true; });
  byId("clear-convs").addEventListener("click", async () => {
    els.settingsDialog.close();
    const n = store.listConversations().length;
    if (!n) return;
    const ok = await confirmAction({
      title: "Delete all conversations?", ok: "Delete all",
      text: `All ${n} conversations will be removed from this browser. Export any you want to keep first.`,
    });
    if (!ok) return;
    stop();
    for (const id of [...state.displays.keys()]) forgetConversation(id);
    checkWrite(store.clearConversations());
    openConversation(null);
    announce("All conversations deleted.");
  });
  els.confirmOk.addEventListener("click", () => els.confirmDialog.close("ok"));
  els.pasteForm.addEventListener("submit", submitPaste);
  els.pasteText.addEventListener("input", updatePasteCount);
  els.usbConnect.addEventListener("click", connectUsb);
  els.usbCancel.addEventListener("click", () => {
    if (state.usbRead) state.usbRead.abort();
    else els.usbDialog.close();
  });
  byId("usb-close").addEventListener("click", () => {
    if (state.usbRead) state.usbRead.abort();
    else els.usbDialog.close();
  });
  els.usbPasteInstead.addEventListener("click", () => {
    els.usbDialog.close();
    openPaste();
  });
  els.usbDialog.addEventListener("close", () => { els.usbConnect.textContent = "Props are off, connect"; });

  // global keys
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && els.app.classList.contains("drawer-open")) {
      e.preventDefault();
      closeDrawer();
    }
  });
  window.addEventListener("beforeunload", (e) => {
    if (state.stream) e.preventDefault();  // the answer (and its history) would be lost
  });
  window.addEventListener("storage", onStorage);
  document.addEventListener("visibilitychange", onVisible);
  window.addEventListener("focus", onVisible);  // side-by-side windows never change visibility
}

function boot() {
  wire();
  setBusy(false);
  if (!persistent) {
    banner("storage", "This browser is blocking site storage, so conversations won't be kept after this tab closes.", { tone: "warn" });
  }
  const last = store.getPrefs().lastConv;
  openConversation(last && store.getConversation(last) ? last : null);
  autosize();
  renderReadout();
  loadConfig();
  loadHealth();
}

if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
else boot();
