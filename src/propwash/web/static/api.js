/**
 * HTTP client for the propwash API (docs/web-design.md, "HTTP API" and "SSE events").
 *
 * /api/chat streams text/event-stream from a POST, which EventSource can't send, so the
 * body is read from fetch() and parsed here. The parser keeps partial lines and split
 * UTF-8 sequences between network chunks: a multi-byte character or an event can land
 * across two reads.
 */

/** `details` is the whole `error` object, which can carry extras (e.g. `logs` on analysis_failed). */
export class ApiError extends Error {
  constructor(code, message, { status = 0, retryAfter = null, details = null } = {}) {
    super(message);
    this.name = "ApiError";
    this.code = code;
    this.status = status;
    this.retryAfter = retryAfter;
    this.details = details;
  }
}

/**
 * Incremental text/event-stream parser (WHATWG HTML "event stream interpretation").
 * push() takes bytes; onEvent(type, dataString) fires for each complete event. An event
 * without its terminating blank line when the stream ends is dropped, as the spec says.
 */
export class SSEParser {
  constructor(onEvent) {
    this.onEvent = onEvent;
    this.decoder = new TextDecoder("utf-8");
    this.buf = "";
    this.type = "";
    this.data = [];
  }

  push(chunk) {
    this.buf += typeof chunk === "string" ? chunk : this.decoder.decode(chunk, { stream: true });
    this.#drain(false);
  }

  end() {
    this.buf += this.decoder.decode();
    this.#drain(true);
    this.type = "";
    this.data = [];
  }

  #drain(final) {
    const re = /\r\n|\r|\n/g;
    let start = 0;
    let m;
    while ((m = re.exec(this.buf)) !== null) {
      // A trailing "\r" may be the first half of "\r\n": wait for the next chunk.
      if (m[0] === "\r" && m.index === this.buf.length - 1 && !final) break;
      this.#line(this.buf.slice(start, m.index));
      start = m.index + m[0].length;
    }
    this.buf = this.buf.slice(start);
  }

  #line(line) {
    if (line === "") {
      if (this.data.length) this.onEvent(this.type || "message", this.data.join("\n"));
      this.type = "";
      this.data = [];
      return;
    }
    if (line.startsWith(":")) return;
    const i = line.indexOf(":");
    const field = i === -1 ? line : line.slice(0, i);
    let value = i === -1 ? "" : line.slice(i + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "event") this.type = value;
    else if (field === "data") this.data.push(value);
    // "id" and "retry" are irrelevant for a one-shot POST stream.
  }
}

async function errorFromResponse(res) {
  let body = null;
  try {
    body = await res.json();
  } catch { /* not JSON */ }
  return errorFrom(res.status, body, res.headers.get("Retry-After"));
}

function errorFrom(status, body, retryAfter) {
  const e = body && typeof body === "object" ? body.error : null;
  const code = (e && typeof e.code === "string" && e.code) || (status === 401 ? "unauthorized" : `http_${status}`);
  const message = (e && typeof e.message === "string" && e.message) ||
    (status === 413 ? "The file is larger than this server accepts." :
      status >= 500 ? `The server had a problem (HTTP ${status}).` : `Request failed (HTTP ${status}).`);
  const ra = retryAfter != null && retryAfter !== "" ? Number(retryAfter) : null;
  return new ApiError(code, message, { status, retryAfter: Number.isFinite(ra) ? ra : null, details: e && typeof e === "object" ? e : null });
}

function networkError(e) {
  if (e?.name === "AbortError") return e;
  return new ApiError("network", "Couldn't reach the propwash server. Check that it is running and try again.");
}

// ---------------------------------------------------------------------------- chat credentials

/** Carries the host's password (PROPWASH_SERVER_KEY_PASSWORD) on /api/chat. */
export const PASSWORD_HEADER = "X-Propwash-Password";

/**
 * Whether a password can travel in a header: fetch() throws on characters outside Latin-1,
 * and the server only accepts printable ASCII passwords (web/config.py), so anything else
 * can't be the host's password.
 */
export function sendablePassword(password) {
  return typeof password === "string" && /^[\x20-\x7e]+$/.test(password);
}

/**
 * The credential header for POST /api/chat, mirroring pick_key in web/app.py: the user's own
 * key, or the host's password when the host's key is what would pay, never both. Server mode
 * ignores user keys and byok has no host key to unlock, so neither gets the other secret.
 * `config` is /api/config; while it hasn't loaded, a saved key goes, else a saved password,
 * and the server decides.
 */
export function chatAuthHeaders(config, { apiKey = "", password = "" } = {}) {
  const mode = config?.key_mode ?? null;
  if (apiKey && mode !== "server") return { "X-Anthropic-Key": apiKey };
  if (mode === "byok" || !sendablePassword(password)) return {};
  return !config || config.server_key_password_required ? { [PASSWORD_HEADER]: password } : {};
}

/**
 * The error code the server would refuse a chat with for want of a credential
 * (api_key_required, key_or_password_required or password_required), or null: lets the UI
 * ask in Settings before sending anything.
 */
export function missingCredential(config, { apiKey = "", password = "" } = {}) {
  const mode = config?.key_mode;
  if (mode === "byok") return apiKey ? null : "api_key_required";
  if (!config?.server_key_password_required || sendablePassword(password)) return null;
  if (mode === "both") return apiKey ? null : "key_or_password_required";
  return mode === "server" ? "password_required" : null;
}

/**
 * The getters are read per request so settings changes apply immediately. The user's API
 * key and the host's password are only attached to /api/chat, the one route that needs them.
 */
export function createApi({
  fetchImpl = (...a) => globalThis.fetch(...a), base = "", getToken = () => "", getApiKey = () => "",
  getPassword = () => "", getConfig = () => null,
} = {}) {
  const url = (path) => base + path;

  function headers(extra = {}, { chat = false } = {}) {
    const h = { ...extra };
    const token = getToken();
    if (token) h.Authorization = `Bearer ${token}`;
    if (chat) Object.assign(h, chatAuthHeaders(getConfig(), { apiKey: getApiKey(), password: getPassword() }));
    return h;
  }

  async function request(path, { method = "GET", json, signal } = {}) {
    let res;
    try {
      res = await fetchImpl(url(path), {
        method,
        headers: headers(json !== undefined ? { "Content-Type": "application/json", Accept: "application/json" } : { Accept: "application/json" }),
        body: json !== undefined ? JSON.stringify(json) : undefined,
        signal,
      });
    } catch (e) {
      throw networkError(e);
    }
    if (!res.ok) throw await errorFromResponse(res);
    try {
      return await res.json();
    } catch {
      throw new ApiError("bad_response", "The server sent a response propwash couldn't read.", { status: res.status });
    }
  }

  /**
   * POST /api/chat and dispatch each SSE event as onEvent(type, data). Resolves with
   * {done, error} once the stream closes: done is true only if a `done` event arrived,
   * so a dropped connection is distinguishable from a finished answer.
   */
  async function chat(body, { onEvent, signal } = {}) {
    let res;
    try {
      res = await fetchImpl(url("api/chat"), {
        method: "POST",
        headers: headers({ "Content-Type": "application/json", Accept: "text/event-stream" }, { chat: true }),
        body: JSON.stringify(body),
        signal,
      });
    } catch (e) {
      throw networkError(e);
    }
    if (!res.ok) throw await errorFromResponse(res);
    const type = res.headers.get("Content-Type") || "";
    if (!type.includes("text/event-stream") || !res.body) {
      throw new ApiError("bad_response", "The server didn't answer with an event stream.", { status: res.status });
    }
    let done = false;
    let error = null;
    const parser = new SSEParser((event, raw) => {
      let data;
      try {
        data = raw === "" ? {} : JSON.parse(raw);
      } catch {
        return;  // a malformed event is skipped rather than ending the turn
      }
      if (event === "done") done = true;
      if (event === "error") error = data;
      onEvent?.(event, data);
    });
    const reader = res.body.getReader();
    try {
      for (;;) {
        const { value, done: eof } = await reader.read();
        if (eof) break;
        parser.push(value);
      }
      parser.end();
    } catch (e) {
      if (e?.name === "AbortError") throw e;
      if (!done) throw new ApiError("stream_interrupted", "The connection dropped before the answer finished.");
    } finally {
      try { reader.releaseLock(); } catch { /* older engines throw while a read is pending */ }
    }
    return { done, error };
  }

  /**
   * Multipart upload with progress. XMLHttpRequest because fetch() still can't report
   * upload progress, and logs can be tens of megabytes.
   */
  function upload(file, { onProgress, signal } = {}) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", url("api/upload"));
      for (const [k, v] of Object.entries(headers({ Accept: "application/json" }))) xhr.setRequestHeader(k, v);
      xhr.upload.onprogress = (e) => {
        if (e.lengthComputable) onProgress?.(e.loaded / e.total);
      };
      xhr.onload = () => {
        let data = null;
        try {
          data = JSON.parse(xhr.responseText);
        } catch { /* handled below */ }
        if (xhr.status >= 200 && xhr.status < 300 && data) resolve(data);
        else reject(errorFrom(xhr.status, data, xhr.getResponseHeader("Retry-After")));
      };
      xhr.onerror = () => reject(new ApiError("network", "The upload failed: couldn't reach the server."));
      xhr.onabort = () => reject(new DOMException("Upload cancelled.", "AbortError"));
      signal?.addEventListener("abort", () => xhr.abort(), { once: true });
      const form = new FormData();
      form.append("file", file, file.name);
      xhr.send(form);
    });
  }

  return {
    config: (opts) => request("api/config", opts),
    health: (opts) => request("api/health", opts),
    analyze: (body, opts) => request("api/analyze", { ...opts, method: "POST", json: body }),
    chat,
    upload,
  };
}
