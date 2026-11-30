/**
 * Conversations, preferences and secrets, kept in localStorage.
 *
 * Each conversation has two records: `display` (what the UI renders: turns, tool chips,
 * findings cards) and `history` (the API-format messages from `history` events, sent back
 * verbatim next turn). They are separate because history must never be edited (the API
 * can reject altered thinking blocks) while display state can be trimmed freely.
 *
 * Other tabs share this localStorage, so nothing read from it is cached: every read goes to
 * storage and every read-modify-write (the index, history, prefs) starts from a fresh read,
 * so a tab never writes back a stale copy over another tab's changes. Writes to a
 * conversation that is no longer in the index (deleted in another tab) are dropped instead
 * of leaving orphaned keys. app.js follows `storage` events (changeFromEvent) to refresh
 * what it shows, and holds a per-conversation Web Lock (conversationLocks) while it streams
 * or analyzes into one, so two tabs never write the same conversation at once.
 *
 * localStorage may be missing, throw on access (blocked site data, some private modes) or
 * be full. Every access is wrapped; a value whose write failed is kept in memory and read
 * from there, so the session keeps working, and writes return {ok, error} so the UI can
 * tell the user nothing is saved.
 */

const PREFIX = "propwash:v1:";
const GONE = Symbol("removed");  // a removal that storage refused

export function memoryStorage() {
  const m = new Map();
  return {
    getItem: (k) => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => void m.set(k, String(v)),
    removeItem: (k) => void m.delete(k),
    key: (i) => [...m.keys()][i] ?? null,
    get length() { return m.size; },
  };
}

/** The browser's localStorage if it can be read, else an in-memory stand-in. */
export function browserStorage() {
  try {
    const s = globalThis.localStorage;
    s.getItem(PREFIX + "index");  // throws where site data is blocked
    return { storage: s, persistent: true };
  } catch {
    return { storage: memoryStorage(), persistent: false };
  }
}

function isQuota(e) {
  return e && (e.name === "QuotaExceededError" || e.name === "NS_ERROR_DOM_QUOTA_REACHED" || e.code === 22 || e.code === 1014);
}

export function newId() {
  const c = globalThis.crypto;
  if (c?.randomUUID) return c.randomUUID();
  const b = new Uint8Array(16);
  if (c?.getRandomValues) c.getRandomValues(b);
  else for (let i = 0; i < b.length; i++) b[i] = Math.floor(Math.random() * 256);
  return [...b].map((x) => x.toString(16).padStart(2, "0")).join("");
}

export function createStore(storage = browserStorage().storage, { now = () => Date.now() } = {}) {
  const unsaved = new Map();  // key -> value (or GONE) that storage refused; shadows storage

  function read(key, fallback) {
    if (unsaved.has(key)) {
      const v = unsaved.get(key);
      return v === GONE ? fallback : structuredClone(v);
    }
    try {
      const raw = storage.getItem(PREFIX + key);
      return raw == null ? fallback : JSON.parse(raw);
    } catch {
      return fallback;  // unreadable or corrupted: behave as if absent
    }
  }

  function write(key, value) {
    try {
      storage.setItem(PREFIX + key, JSON.stringify(value));
      unsaved.delete(key);
      return { ok: true };
    } catch (e) {
      unsaved.set(key, structuredClone(value));
      return { ok: false, error: isQuota(e) ? "quota" : "unavailable" };
    }
  }

  function remove(key) {
    try {
      storage.removeItem(PREFIX + key);
      unsaved.delete(key);
    } catch {
      unsaved.set(key, GONE);
    }
  }

  function index() {
    const list = read("index", []);
    return Array.isArray(list) ? list.filter((c) => c && typeof c.id === "string") : [];
  }

  const exists = (id) => index().some((c) => c.id === id);
  const missing = () => ({ ok: false, error: "missing" });

  function worst(...results) {
    return results.find((r) => !r.ok) ?? { ok: true };
  }

  return {
    listConversations() {
      return index().sort((a, b) => (b.updated ?? 0) - (a.updated ?? 0));
    },

    getConversation(id) {
      return index().find((c) => c.id === id) ?? null;
    },

    /** `id` lets the caller lock a conversation before it exists (see conversationLocks). */
    createConversation({ id = newId(), title = "New chat", context = {} } = {}) {
      const t = now();
      const meta = { id, title, created: t, updated: t };
      const result = worst(
        write("index", [meta, ...index().filter((c) => c.id !== id)]),
        write(`conv:${id}:display`, { turns: [], context }),
        write(`conv:${id}:history`, []),
      );
      return { meta, result };
    },

    /** Update title and/or bump `updated` (moves the conversation to the top). */
    touch(id, patch = {}) {
      const list = index();
      const c = list.find((x) => x.id === id);
      if (!c) return { ok: false, error: "missing" };
      if (typeof patch.title === "string" && patch.title.trim()) c.title = patch.title.trim().slice(0, 120);
      if (patch.bump !== false) c.updated = now();
      return write("index", list);
    },

    renameConversation(id, title) {
      return this.touch(id, { title, bump: false });
    },

    deleteConversation(id) {
      remove(`conv:${id}:display`);
      remove(`conv:${id}:history`);
      return write("index", index().filter((c) => c.id !== id));
    },

    loadDisplay(id) {
      const d = read(`conv:${id}:display`, null);
      return d && Array.isArray(d.turns) ? { turns: d.turns, context: d.context ?? {} } : { turns: [], context: {} };
    },

    saveDisplay(id, display) {
      return exists(id) ? write(`conv:${id}:display`, display) : missing();
    },

    loadHistory(id) {
      const h = read(`conv:${id}:history`, []);
      return Array.isArray(h) ? h : [];
    },

    /** Append-only by design; truncate only to drop a failed exchange being retried. */
    appendHistory(id, messages) {
      if (!Array.isArray(messages) || !messages.length) return { ok: true };
      if (!exists(id)) return missing();
      return write(`conv:${id}:history`, [...this.loadHistory(id), ...messages]);
    },

    /**
     * Cut history back to `length`, but only if it is still `expected` long: anything else
     * means another tab added an exchange since, and cutting would delete it.
     */
    truncateHistory(id, length, expected = null) {
      const h = this.loadHistory(id);
      if (expected !== null && h.length !== expected) return { ok: false, error: "conflict" };
      return h.length > length ? write(`conv:${id}:history`, h.slice(0, length)) : { ok: true };
    },

    getPrefs() {
      const p = read("prefs", {});
      return p && typeof p === "object" ? p : {};
    },

    setPrefs(patch) {
      return write("prefs", { ...this.getPrefs(), ...patch });
    },

    getSecret(name) {
      const v = read(`secret:${name}`, "");
      return typeof v === "string" ? v : "";
    },

    setSecret(name, value) {
      if (!value) {
        remove(`secret:${name}`);
        return { ok: true };
      }
      return write(`secret:${name}`, String(value));
    },

    /** Approximate bytes used by propwash keys (localStorage counts UTF-16 code units). */
    usage() {
      let n = 0;
      try {
        for (let i = 0; i < storage.length; i++) {
          const k = storage.key(i);
          if (k && k.startsWith(PREFIX)) n += (k.length + (storage.getItem(k) || "").length) * 2;
        }
      } catch { /* unknown */ }
      return n;
    },

    /** Delete every conversation; keeps preferences and secrets. */
    clearConversations() {
      for (const c of index()) {
        remove(`conv:${c.id}:display`);
        remove(`conv:${c.id}:history`);
      }
      return write("index", []);
    },

    /**
     * What a `storage` event from another tab changed, or null if it isn't ours. Another
     * tab's successful write supersedes any value this tab failed to save under that key.
     */
    changeFromEvent(e) {
      if (e.key === null) {  // storage.clear()
        unsaved.clear();
        return { kind: "all" };
      }
      if (typeof e.key !== "string" || !e.key.startsWith(PREFIX)) return null;
      const key = e.key.slice(PREFIX.length);
      unsaved.delete(key);
      if (key === "index" || key === "prefs") return { kind: key };
      let m = /^secret:(.+)$/.exec(key);
      if (m) return { kind: "secret", name: m[1] };
      m = /^conv:(.+):(display|history)$/.exec(key);
      if (m) return { kind: m[2], id: m[1] };
      return { kind: "other" };
    },
  };
}

/**
 * Cross-tab exclusive locks, one per conversation (Web Locks API), held while a tab streams
 * an answer or runs an analysis into it. Re-entrant within a tab, since a stream and an
 * analysis may share a conversation. Where the API is missing or refuses (old browsers,
 * sandboxed frames) every acquire succeeds: there is nothing to coordinate with.
 */
export function conversationLocks(locks = globalThis.navigator?.locks) {
  const held = new Map();  // id -> {count, ready: Promise<boolean>, release()}
  const name = (id) => `propwash:conv:${id}`;

  function request(entry, id) {
    return new Promise((resolve) => {
      try {
        locks.request(name(id), { ifAvailable: true }, (lock) => {
          if (!lock) return resolve(false);
          resolve(true);
          return new Promise((release) => { entry.release = release; });  // held until released
        }).catch(() => resolve(true));
      } catch {
        resolve(true);
      }
    });
  }

  return {
    /** Resolves to a release function, or null when another tab holds the conversation. */
    async acquire(id) {
      let entry = held.get(id);
      if (!entry) {
        entry = { count: 0, release: () => {} };
        entry.ready = locks?.request ? request(entry, id) : Promise.resolve(true);
        held.set(id, entry);
      }
      entry.count++;
      const ok = await entry.ready;
      const drop = () => {
        if (--entry.count === 0 && held.get(id) === entry) {
          held.delete(id);
          entry.release();
        }
      };
      if (!ok) {
        drop();
        return null;
      }
      let released = false;
      return () => {
        if (!released) {
          released = true;
          drop();
        }
      };
    },

    /** Whether this tab holds (or is acquiring) the conversation. */
    heldHere(id) {
      return held.has(id);
    },

    /** Whether another tab holds the conversation (false when that can't be known). */
    async heldElsewhere(id) {
      if (held.has(id) || !locks?.query) return false;
      try {
        const { held: all = [] } = await locks.query();
        return all.some((l) => l.name === name(id));
      } catch {
        return false;
      }
    },
  };
}
