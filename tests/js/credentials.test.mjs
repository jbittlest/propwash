// Chat credentials: which of the user's key and the host's password goes with a chat
// (api.js chatAuthHeaders), what the UI asks for before sending (missingCredential), what
// Settings says for each refusal (format.js credentialPrompt), what a refusal opens
// (credentialAction), which Settings sections show (settingsLayout) and what Save writes
// (settingsChanges). Run: node --test tests/js
import { after, before, test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { PASSWORD_HEADER, chatAuthHeaders, createApi, missingCredential, sendablePassword } from "../../src/propwash/web/static/api.js";
import * as fmt from "../../src/propwash/web/static/format.js";

const KEY = "sk-ant-api03-" + "u".repeat(48);
const PW = "open sesame 42";
const KEY_H = { "X-Anthropic-Key": KEY };
const PW_H = { [PASSWORD_HEADER]: PW };
const cfg = (key_mode, server_key_password_required) => ({ key_mode, server_key_password_required, server_key: key_mode !== "byok" });

// ------------------------------------------------------------------ header selection

test("chatAuthHeaders: the user's key, the host's password, or nothing, as the server resolves it", () => {
  const cases = [
    // config             key  password  -> headers
    [cfg("byok", false), KEY, "", KEY_H],
    [cfg("byok", false), "", PW, {}],  // byok has no host key to unlock
    [cfg("server", true), KEY, PW, PW_H],  // server mode ignores user keys
    [cfg("server", true), KEY, "", {}],
    [cfg("server", false), KEY, PW, {}],  // no password configured: nothing to send
    [cfg("both", true), KEY, PW, KEY_H],  // the user's key wins, and the password stays home
    [cfg("both", true), "", PW, PW_H],
    [cfg("both", true), "", "", {}],
    [cfg("both", false), "", PW, {}],
    [cfg("both", false), KEY, "", KEY_H],
    [null, KEY, PW, KEY_H],  // config not loaded yet: the server decides
    [null, "", PW, PW_H],
    [cfg("both", true), "", "pässwort", {}],  // fetch() would throw on it; it can't be the password anyway
  ];
  for (const [config, apiKey, password, want] of cases) {
    assert.deepEqual(chatAuthHeaders(config, { apiKey, password }), want, JSON.stringify({ config, apiKey, password }));
  }
  assert.deepEqual(chatAuthHeaders(cfg("both", true)), {});
});

test("chatAuthHeaders never sends both secrets, nor one the mode can't use (every combination)", () => {
  const configs = [null, ...["byok", "server", "both"].flatMap((m) => [cfg(m, true), cfg(m, false)])];
  for (const config of configs) {
    for (const apiKey of ["", KEY]) {
      for (const password of ["", PW, "émoji 🔑"]) {
        const h = chatAuthHeaders(config, { apiKey, password });
        const where = JSON.stringify({ config, apiKey, password });
        const mode = config?.key_mode ?? null;
        assert.ok(!(h["X-Anthropic-Key"] && h[PASSWORD_HEADER]), `both sent: ${where}`);
        assert.equal(h["X-Anthropic-Key"], apiKey && mode !== "server" ? apiKey : undefined, where);
        const wantPw = !h["X-Anthropic-Key"] && mode !== "byok" && password === PW && (!config || config.server_key_password_required);
        assert.equal(h[PASSWORD_HEADER], wantPw ? PW : undefined, where);
        for (const v of Object.values(h)) assert.match(v, /^[\x20-\x7e]+$/, `a header fetch() can send: ${where}`);
      }
    }
  }
});

test("missingCredential: what chat still needs, as the code the server would send", () => {
  const cases = [
    [cfg("byok", false), "", "", "api_key_required"],
    [cfg("byok", true), "", PW, "api_key_required"],
    [cfg("byok", false), KEY, "", null],
    [cfg("server", true), KEY, "", "password_required"],  // a key doesn't help in server mode
    [cfg("server", true), "", PW, null],
    [cfg("server", false), "", "", null],
    [cfg("both", true), "", "", "key_or_password_required"],
    [cfg("both", true), KEY, "", null],
    [cfg("both", true), "", PW, null],
    [cfg("both", true), "", "pässwort", "key_or_password_required"],
    [cfg("both", false), "", "", null],
    [null, "", "", null],  // unknown: let the server say
  ];
  for (const [config, apiKey, password, want] of cases) {
    assert.equal(missingCredential(config, { apiKey, password }), want, JSON.stringify({ config, apiKey, password }));
  }
});

test("createApi sends the password only to /api/chat, and never with the user's key", async () => {
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, headers: init.headers });
    return url === "api/chat"
      ? new Response("event: done\ndata: {}\n\n", { headers: { "Content-Type": "text/event-stream" } })
      : new Response("{}", { headers: { "Content-Type": "application/json" } });
  };
  const secrets = { apiKey: "", password: PW };
  let config = cfg("both", true);
  const api = createApi({ fetchImpl, getToken: () => "tok", getApiKey: () => secrets.apiKey, getPassword: () => secrets.password, getConfig: () => config });
  await api.config();
  await api.health();
  await api.analyze({ text: "# version" });
  await api.chat({});
  secrets.apiKey = KEY;  // read per request: saving a key in Settings applies to the next chat
  await api.chat({});
  config = cfg("server", true);
  await api.chat({});
  assert.deepEqual(calls.map((c) => [c.url, c.headers[PASSWORD_HEADER], c.headers["X-Anthropic-Key"]]), [
    ["api/config", undefined, undefined], ["api/health", undefined, undefined], ["api/analyze", undefined, undefined],
    ["api/chat", PW, undefined], ["api/chat", undefined, KEY], ["api/chat", PW, undefined],
  ]);
  for (const c of calls) assert.equal(c.headers.Authorization, "Bearer tok");
});

// ------------------------------------------------------------------ what Settings says

test("credentialPrompt: each refusal opens Settings on the field that fixes it, with its own words", () => {
  const want = {
    api_key_required: ["key", /bring-your-own-key mode/],
    key_or_password_required: ["key", /your own Anthropic API key, or the host's password/],
    password_required: ["password", /needs the host's password/],
    bad_password: ["password", /isn't the host's password/],
  };
  for (const [code, [focus, reason]] of Object.entries(want)) {
    const p = fmt.credentialPrompt(code, { keyMode: "both" });
    assert.equal(p.focus, focus, code);
    assert.match(p.reason, reason, code);
  }
  for (const code of ["rate_limited", "unauthorized", "auth_failed", "overloaded", "", undefined]) {
    assert.equal(fmt.credentialPrompt(code), null, String(code));
  }
});

test("credentialPrompt: too many wrong passwords shows the wait, and in both mode the other way in", () => {
  const both = fmt.credentialPrompt("too_many_attempts", { keyMode: "both", retryAfter: 3480 });
  assert.equal(both.focus, "key");
  assert.equal(both.reason, "Too many wrong passwords from your network. Try the password again in 58 minutes, or add your own API key.");
  const server = fmt.credentialPrompt("too_many_attempts", { keyMode: "server", retryAfter: 45 });
  assert.equal(server.focus, "password");
  assert.equal(server.reason, "Too many wrong passwords from your network. Try again in 45 seconds.");
  assert.match(fmt.credentialPrompt("too_many_attempts", { keyMode: "server" }).reason, /Try again later\.$/);
});

test("every credential the UI can foresee missing has a composer hint and a button", () => {
  for (const code of ["api_key_required", "key_or_password_required", "password_required"]) {
    const p = fmt.credentialPrompt(code);
    assert.ok(p.hint && p.action && !/undefined|null/.test(p.hint + p.reason), code);
  }
  assert.equal(fmt.formatWait(89), "89 seconds");
  assert.equal(fmt.formatWait(3600), "60 minutes");
});

// ------------------------------------------------------------------ what the UI does with a refusal

test("credentialAction: the token for other 401s, Settings for credential refusals, inline for 429s and the rest", () => {
  const cases = [
    [401, "unauthorized", "token"],
    [401, "http_401", "token"],
    [401, "api_key_required", "settings"],
    [401, "key_or_password_required", "settings"],
    [401, "password_required", "settings"],
    [401, "bad_password", "settings"],
    [400, "invalid_api_key", "settings"],
    [429, "too_many_attempts", "inline"],  // it needs a wait, not a different entry
    [429, "rate_limited", "inline"],
    [413, "history_too_long", "inline"],
    [503, "index_missing", "inline"],
    [0, "network", "inline"],
  ];
  for (const [status, code, want] of cases) assert.equal(fmt.credentialAction(status, code), want, `${status} ${code}`);
  assert.ok(fmt.isKeyError("auth_failed") && !fmt.isKeyError("bad_password") && fmt.isCredentialError("bad_password"));
});

test("settingsLayout: the sections each server offers, and a saved secret always keeps its own", () => {
  const cases = [
    // config                      options                                              key    password token
    [cfg("byok", false), {}, [true, false, false]],
    [cfg("server", false), {}, [false, false, false]],
    [cfg("server", true), {}, [false, true, false]],
    [cfg("both", false), {}, [true, false, false]],
    [cfg("both", true), {}, [true, true, false]],
    [null, {}, [false, false, false]],
    // saved, though the server doesn't (or no longer) ask for it: still there to see and remove
    [cfg("byok", false), { saved: { hostPassword: PW } }, [true, true, false]],
    [cfg("both", false), { saved: { hostPassword: PW } }, [true, true, false]],
    [cfg("server", true), { saved: { apiKey: KEY } }, [true, true, false]],
    [null, { saved: { apiKey: KEY, hostPassword: PW, token: "tok" } }, [true, true, true]],
    // a prompt shows its own field; the token shows while it's needed
    [cfg("server", false), { which: "password" }, [false, true, false]],
    [cfg("server", false), { which: "key" }, [true, false, false]],
    [cfg("byok", false), { tokenRequired: true }, [true, false, true]],
    [{ ...cfg("byok", false), access_token_required: true }, {}, [true, false, true]],
  ];
  for (const [config, opts, want] of cases) {
    const l = fmt.settingsLayout(config, opts);
    assert.deepEqual([l.key, l.password, l.token], want, JSON.stringify({ config, opts }));
  }
});

test("settingsLayout: both with a password offers two separate options, and every text is true", () => {
  const both = fmt.settingsLayout(cfg("both", true));
  assert.equal(both.keyLabel, "Use your own Anthropic key");
  assert.equal(both.passwordLabel, "Or use the host's key");
  assert.match(both.passwordText, /used only while no key of your own is saved/);
  assert.equal(fmt.settingsLayout(cfg("server", true)).passwordLabel, "Host's password");
  const stale = fmt.settingsLayout(cfg("both", false), { saved: { hostPassword: PW } });
  assert.equal(stale.passwordLabel, "Host's password");  // no choice to make: the host's key is open
  // A section that says its saved secret isn't sent is one chatAuthHeaders doesn't send.
  const configs = [null, ...["byok", "server", "both"].flatMap((m) => [cfg(m, true), cfg(m, false)])];
  for (const config of configs) {
    const l = fmt.settingsLayout(config, { saved: { apiKey: KEY, hostPassword: PW } });
    const where = JSON.stringify(config);
    assert.equal(/isn't sent/.test(l.keyText), !chatAuthHeaders(config, { apiKey: KEY })["X-Anthropic-Key"], where);
    assert.equal(/isn't sent/.test(l.passwordText), !chatAuthHeaders(config, { password: PW })[PASSWORD_HEADER], where);
    for (const text of [l.keyLabel, l.keyText, l.passwordLabel, l.passwordText]) assert.ok(text && !/undefined|null/.test(text), where);
  }
});

test("settingsChanges: Save writes the shown fields that changed, trimmed, and refuses a password that can't be the host's", () => {
  const shown = { apiKey: KEY, hostPassword: "", token: "tok" };
  const all = { key: true, password: true, token: true };
  assert.deepEqual(fmt.settingsChanges(shown, { apiKey: ` ${KEY} `, hostPassword: `  ${PW} `, token: "tok" }, all),
    { changes: { hostPassword: PW } });
  assert.deepEqual(fmt.settingsChanges(shown, { apiKey: "  ", hostPassword: "", token: "tok" }, all), { changes: { apiKey: "" } });
  // a hidden field is never written, so it can't bring back a secret another tab removed
  assert.deepEqual(fmt.settingsChanges(shown, { apiKey: "", hostPassword: PW, token: "" }, { key: false, password: true, token: false }),
    { changes: { hostPassword: PW } });
  const bad = fmt.settingsChanges(shown, { apiKey: "new", hostPassword: " pässwort ", token: "new" }, all);
  assert.deepEqual(Object.keys(bad), ["error"]);  // nothing is written, not even the other fields
  assert.equal(bad.error.field, "password");
  assert.match(bad.error.message, /no accents or emoji/);
  assert.deepEqual(fmt.settingsChanges(shown, { apiKey: KEY, hostPassword: "pässwort", token: "tok" }, { key: true, password: false, token: true }),
    { changes: {} });  // a hidden password field isn't read at all
});

test("app.js takes these decisions from the tested helpers, not from copies of its own", () => {
  const app = readFileSync(new URL("../../src/propwash/web/static/app.js", import.meta.url), "utf8");
  for (const call of ["fmt.credentialAction(", "fmt.settingsLayout(", "fmt.settingsChanges(", "missingCredential(", "fmt.credentialPrompt("]) {
    assert.ok(app.includes(call), call);
  }
  assert.ok(!/function isKeyError|function isCredentialError|sendablePassword|Section\.hidden = !\(/.test(app), "app.js decides for itself");
});

// ------------------------------------------------------------------ the same contract as the backend

const py = (f) => readFileSync(new URL(`../../src/propwash/web/${f}`, import.meta.url), "utf8");

test("header name, error codes and config field match web/app.py", () => {
  const app = py("app.py");
  assert.ok(app.includes(`request.headers.get("${PASSWORD_HEADER.toLowerCase()}"`), "app.py reads the password header");
  for (const code of ["api_key_required", "key_or_password_required", "password_required", "bad_password", "too_many_attempts"]) {
    assert.ok(app.includes(`"${code}"`), `${code} is sent by app.py`);
    assert.ok(fmt.credentialPrompt(code), `${code} has a Settings message`);
  }
  assert.ok(app.includes('"server_key_password_required":'), "/api/config field");
});

test("sendablePassword accepts exactly what web/config.py lets the host set", () => {
  const m = /^_PASSWORD_RE = re\.compile\(r"([^"]+)"\)/m.exec(py("config.py"));
  assert.ok(m, "_PASSWORD_RE not found in config.py");
  const server = new RegExp(`^(?:${m[1]})$`);
  for (const p of ["open sesame", "~!@#$%^&*()_+{}|:<>?", "a", "tab\there", "pässwort", "key 🔑", "line\nbreak", ""]) {
    assert.equal(sendablePassword(p), server.test(p), JSON.stringify(p));
  }
});

// ------------------------------------------------------------------ over HTTP, against the stub

let proc;
let base;

before(async () => {
  proc = spawn(process.execPath, [fileURLToPath(new URL("./stub_server.mjs", import.meta.url)), "--port", "0", "--fast",
    "--key-mode", "both", "--password", PW], { stdio: ["ignore", "pipe", "inherit"] });
  base = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("stub didn't start")), 5000);
    let out = "";
    proc.stdout.on("data", (d) => {
      out += d;
      const m = /http:\/\/[^\s]+\//.exec(out);
      if (m) {
        clearTimeout(timer);
        resolve(m[0]);
      }
    });
    proc.on("exit", (code) => reject(new Error(`stub exited with ${code}`)));
  });
});

after(() => proc?.kill());

test("both mode with a password, end to end: no credential, wrong, right, and the user's own key", async () => {
  const secrets = { apiKey: "", password: "" };
  let config = null;
  const api = createApi({ base, getApiKey: () => secrets.apiKey, getPassword: () => secrets.password, getConfig: () => config });
  config = await api.config();
  assert.equal(config.server_key_password_required, true);
  assert.equal(missingCredential(config, secrets), "key_or_password_required");
  const body = { history: [], message: "hi", attachments: [], context: {} };
  await assert.rejects(api.chat(body, {}), (e) => e.status === 401 && e.code === "key_or_password_required");
  secrets.password = "not it";
  await assert.rejects(api.chat(body, {}), (e) => e.status === 401 && e.code === "bad_password" && !e.message.includes("not it"));
  secrets.password = PW;
  assert.equal((await api.chat(body, {})).done, true);
  secrets.apiKey = KEY;  // with a wrong password saved too: only the key goes
  secrets.password = "not it";
  assert.equal((await api.chat(body, {})).done, true);
});
