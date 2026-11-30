# propwash web app: design and contracts

The web app puts the propwash tools behind a chat UI that anyone can run
(locally, in GitHub Codespaces, in Docker, or on a host like Render). The
MCP server (`propwash.server`) stays for Claude Desktop / Claude Code users;
the web app reuses the same knowledge layer and analyzers.

```
browser (static/)  ──SSE──>  FastAPI (web/app.py)  ──>  agent loop (web/agent.py)
   │  Web Serial FC reader                               │  Anthropic Messages API (streaming)
   │  uploads, settings                                  │  + client tools (web/tools.py)
   └── /api/analyze (no LLM needed)                      │  + server tools: web_search, web_fetch
                                                         └─> propwash.knowledge / tools.*
```

## Package layout

| Path | Area | Purpose |
|---|---|---|
| `src/propwash/web/__init__.py` | backend | empty |
| `src/propwash/web/config.py` | backend | `Settings` from env (below) |
| `src/propwash/web/tools.py` | backend | tool registry: Anthropic tool definitions + safe executors |
| `src/propwash/web/agent.py` | backend | async agent loop yielding UI events |
| `src/propwash/web/app.py` | backend | FastAPI app, routes, SSE, uploads, rate limiting, security headers |
| `src/propwash/web/prompt.py` | backend | frozen web system prompt |
| `src/propwash/web/fake.py` | backend | scripted stand-in for `AsyncAnthropic` (`PROPWASH_FAKE_LLM=1`): real tool calls, canned wording, streamed through the SDK's own accumulator |
| `src/propwash/web/static/` | frontend | `index.html`, `app.css`, `app.js` (boot, state, flows), `api.js` (HTTP + SSE parser), `store.js` (localStorage, per-conversation Web Locks), `views.js`, `format.js` (pure, Node-tested), `dom.js`, `serial.js`, `markdown.js`, `favicon.svg`, `vendor/` |
| `src/propwash/cli.py` | CLI | `propwash` command: `fetch [--only KEY…] [--force]`, `build [--steps …] [--if-missing]`, `setup [--if-missing] [--blackbox-decoder] [--status-port P] [--status-host H]`, `serve [--host] [--port] [--reload]`, `mcp`, `status [--json]` (exit 1 when the index is incomplete); `--env-file PATH` before or after any subcommand |
| `tests/test_web_*.py`, `tests/js/*.test.mjs` | tests | `pytest`; `node --test tests/js` (or the glob `"tests/js/**/*.test.{js,mjs,cjs}"`, as CI runs it) |
| `Dockerfile`, `docker-compose.yml`, `.devcontainer/`, `.github/workflows/`, `render.yaml`, `.env.example` | deployment | |
| `src/propwash/fixtures/betaflight-sitl/*.json` | index build | committed SITL harvests |

## Configuration (environment variables)

An empty value means the default. A bad value (unknown key mode, a model outside the
allowlist, `server`/`both` without a key, an unparsable limit, a password a browser can't
send or shorter than 8 characters) stops startup with the variable's name in the message
rather than falling back to a default that changes who pays. Messages and logs name secret
variables, never their values.

| Variable | Default | Meaning |
|---|---|---|
| `ANTHROPIC_API_KEY` | unset | Server key. When set, `PROPWASH_KEY_MODE` defaults to `server`. |
| `PROPWASH_KEY_MODE` | `server` if a key is set, else `byok` | `server`: the server's key pays (an `X-Anthropic-Key` header is ignored). `byok`: each user supplies their own key in the UI (header `X-Anthropic-Key`); the server never stores or logs it. `both`: user key if sent, else server key. With `PROPWASH_SERVER_KEY_PASSWORD` the server key needs the password in both `server` and `both` (see "Key resolution"). |
| `PROPWASH_MODEL` | `claude-opus-5-5` | Default model; must be in `PROPWASH_MODELS`. |
| `PROPWASH_MODELS` | `claude-opus-5-5` | Allowlist offered in the UI (the picker is hidden when there's only one); requests for other models are rejected. |
| `PROPWASH_EFFORT` | `high` | `output_config.effort`: `low`, `medium`, `high`, `xhigh` or `max`. |
| `PROPWASH_WEB_SEARCH` | `1` | Enable Anthropic server-side `web_search_20260209` + `web_fetch_20260209`. |
| `PROPWASH_ACCESS_TOKEN` | unset | If set, every `/api/*` call except `/api/health` and `GET /api/files/{file_id}/plots/{name}` must send `Authorization: Bearer <token>` (UI prompts once, stores in localStorage). Plots are exempt because an `<img>` can't send the header; their URLs carry the upload's 128-bit random `file_id`. `/` and `/static/*` never need it (the page must load to ask for it). |
| `PROPWASH_SERVER_KEY_PASSWORD` | unset | If set, a chat on the server's key (mode `server`, or `both` without a user key) must send it in `X-Propwash-Password`; the UI asks for it in Settings and stores it in localStorage. Wrong ones are limited to 10 per client address and 200 from everyone together per hour. At least 8 characters, printable ASCII only (browsers can't send other characters in a header); surrounding spaces are trimmed. Ignored in `byok`, with a startup warning, and not checked there. Independent of `PROPWASH_ACCESS_TOKEN`: the token gates the whole API, the password only the server key, and both can be set. |
| `PROPWASH_RATE_LIMIT` | `20/hour` | Per-client limit on `/api/chat` messages when the server key pays, password holders included (not applied to BYOK requests). `N/unit` or `N/Mh` (`5/min`, `100/day`, `30/2h`); `off` or `0` disables. Every per-client limit counts an IPv4 address, or an IPv6 /64 (one host usually has a whole /64), as one client. |
| `PROPWASH_UPLOAD_RATE_LIMIT` | `60/hour` | Per-client-IP limit on uploads, `/api/analyze` and chats carrying inline CLI text, in every key mode (they cost disk and CPU whoever pays for the model). Same syntax. |
| `PROPWASH_MAX_UPLOAD_MB` | `64` | Upload size cap (1 to 10240). |
| `PROPWASH_UPLOAD_QUOTA_MB` | `2048` | Cap on the whole upload store (also at most 5000 uploads); the oldest are deleted first. The TTL alone doesn't bound the disk. |
| `PROPWASH_UPLOAD_TTL_HOURS` | `24` | Uploads (and their plots) are deleted after this. |
| `PROPWASH_ENABLE_TRANSCRIPTS` | `0` | Private and opt-in; public deployments leave it off. `1` (or `true`, `yes`, `on`) lets `propwash build` index transcript files this machine already has under `DATA/youtube/<channel>/` and exposes `search_bardwell`: in the web app only if transcripts were indexed when it started, in the MCP server whenever the flag is on (it folds in new files when searched, at most every 10 minutes). Any other value means off everywhere (`transcripts_enabled` in `ingest/transcripts.py` is the one check), and the web app refuses to start on a value that isn't a boolean. propwash ships no transcripts and no way to get them. |
| `PROPWASH_DATA` | `<repo>/data` in a source checkout, else `./data` | Data dir (sources, index, uploads). `~` is expanded and the path made absolute. |
| `PROPWASH_TRUST_PROXY` | `0` | Use `X-Forwarded-For` for the client IP (rate limits, wrong-password counts) behind a reverse proxy: `1` (or `true`) trusts one proxy hop, `N` trusts N hops (the Nth entry from the right, counting every `X-Forwarded-For` line in order, since some proxies add a line rather than extend one). With `0` the header is ignored: `propwash serve` runs uvicorn with `proxy_headers=False`, whose default would otherwise take the address from the header for any connection from 127.0.0.1 before the app sees it (running uvicorn directly needs `--no-proxy-headers`). |
| `PROPWASH_FAKE_LLM` | `0` | Scripted model (`web/fake.py`) instead of the API, for demos, UI work and tests: real tool calls, canned wording labelled "demo mode". Counts as a server key. |
| `PORT` | `8000` | Default port for `propwash serve` (hosts like Render set it). |
| `GITHUB_TOKEN` | unset | Optional, for `propwash fetch`: release notes come from the GitHub REST API, and a token raises its rate limit. Sent only to api.github.com. |

## Agent loop (web/agent.py)

- `AsyncAnthropic(api_key=...)` created per request when a BYOK key is supplied; one shared client for the server key. Keys never reach logs, errors returned to the browser, or disk.
- Manual loop over `client.beta.messages.stream(...)`: needed because we forward per-token text, thinking summaries and tool activity to SSE, run two server tools (which can return `pause_turn`, which the Python tool runner doesn't resume), and swap the client per request.
- Request shape: `model`, `max_tokens=64000`, `thinking={"type": "adaptive", "display": "summarized"}`, `output_config={"effort": PROPWASH_EFFORT}`, `system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}]`, `tools=[...client tools in fixed order..., web_search, web_fetch]`, `messages=history + new turn`, top-level `cache_control={"type": "ephemeral"}` so the growing history is cached too. For `claude-opus-5` only: `betas=["server-side-fallback-2026-07-01"]` and `fallbacks="default"`; other models get neither (pairing the header with a form a model doesn't take is a 400). A fallback is detected from a `fallback_message` entry in `usage.iterations` and reported as a `notice`.
- Stable prefix: tools list and system prompt are byte-identical on every request (sorted, no timestamps). Per-request context (firmware/version selector, attachment list) goes into the **user message**, never the system prompt.
- Loop: stream → forward deltas → on `stop_reason`:
  - `tool_use`: run every client `tool_use` block concurrently (`asyncio.to_thread`, or a child process for the log analyzers; per-tool timeout), send **all** results in one user message (`is_error: true` on failure), continue.
  - `pause_turn`: append the assistant content and re-request (no extra user text), max 5 continuations.
  - `end_turn` / `stop_sequence`: done.
  - `max_tokens`: done, emit a `notice` that the answer was cut off (tool calls cut off mid-way get an `is_error` tool result so the history stays valid). `model_context_window_exceeded`: done, `notice` to start a new chat.
  - `refusal`: emit `error` (`refusal`) with a plain explanation; done.
- Max 16 model calls per user turn; beyond that emit `notice` and stop. If the last response was a `pause_turn` (a server tool still running), emit `error` (`incomplete`) instead, since that history couldn't be resent.
- Every `tool_start` gets exactly one `tool_end`, also for a call that never ran (cut off, dropped at a fallback boundary, or in a turn that failed: `ok: false` with the reason), so no chip is left spinning.
- History is **append-only**: the full assistant `content` (including thinking blocks, server-tool blocks, fallback blocks) and the exact tool results are returned to the browser, which sends them back unchanged next turn. SDK blocks are dumped as the SDK echoes them (`by_alias`, `exclude_unset`: the API's explicit nulls survive). Never edit or truncate earlier turns (edited thinking history can be rejected). Tool results are capped at creation time instead (`MAX_TOOL_RESULT_CHARS = 40_000`, truncated with an explicit note). A turn that ends in `error` emits no `history`, so a retry resends the same message against the same history. On the server's key a history over 2,000,000 bytes is refused (`413 history_too_long`: every model call of a turn resends it); user keys aren't capped.
- Errors: catch most-specific first and never echo a key. `error` codes: `auth_failed` (the key was rejected; the message says whose), `permission_denied`, `model_not_found`, `rate_limited` (with `retry_after` when Anthropic sent `retry-after`), `bad_request` (surface the API's message), `overloaded`, `api_error`, `connection_error` (also a connection dropped mid-stream), `internal`. An `error` event inside a 200 stream is mapped by the error type in its body.

## Client tools (web/tools.py)

Knowledge tools reuse `propwash.knowledge` / analyzers and the MCP tool descriptions:

| Tool | Input | Backed by |
|---|---|---|
| `setting` | name, firmware?, version?, vehicle? | `knowledge.lookup_setting` |
| `find_settings` | query, firmware?, version?, limit? | `knowledge.search_settings` |
| `version_changes` | firmware, from_version, to_version, name_filter?, vehicle? | `knowledge.compare_versions` |
| `search_docs` | query, firmware?, kind?, since?, limit? | `knowledge.search_chunks` (never transcripts or presets; presets have `search_presets`) |
| `search_presets` | query, version?, limit? | `knowledge.search_chunks(kinds=["preset"])` |
| `board` | query, firmware?, limit? | `knowledge.find_board` |
| `firmware_grep` | pattern, firmware, version?, path? | `knowledge.grep_source` (timeout, pattern length cap) |
| `firmware_read` | firmware, path, start?, end?, version? | `knowledge.read_source` (already confined to the source tree) |
| `analyze_cli_dump` | text? , file_id? (exactly one), version? | `tools.cli_dump.analyze` |
| `analyze_blackbox` | file_id, log_index? | `tools.blackbox.analyze_blackbox` (plots into the upload's dir) |
| `analyze_ardupilot_log` | file_id | `tools.aplog.analyze_ardupilot_log` (plots into the upload's dir) |
| `knowledge_status` | – | `knowledge.status` (transcripts hidden unless enabled) |
| `search_bardwell` | query, since?, kind?, limit? | only registered when `PROPWASH_ENABLE_TRANSCRIPTS=1` **and** transcripts were indexed when the app started |

- **No tool takes a filesystem path.** Files are referenced by `file_id` (uploads only). The USB tools (`list_usb_serial`, `read_flight_controller`, `read_ardupilot_params`) are not exposed: the server has no USB. Reading a quad happens in the browser via Web Serial, which attaches the text to the chat.
- Each executor: validates inputs (explicit schemas, unknown keys rejected, integers clamped to their maximum; versions and paths can't escape the source tree, a grep pattern can't become a git option), runs with a timeout (knowledge 20 s, analyzers 120 s), serializes to compact JSON with server paths scrubbed, caps size, and returns `(content_str, summary_for_ui, plots, sources)`. `sources` feed the `source` event (GitHub blob at the exact tag and line, doc URLs).
- Log analyzers parse untrusted files, so they run in a child process (no secrets in its environment) that is killed at the timeout, one at a time. The web app never builds `blackbox_decode` on demand (`scripts/build-blackbox-decode.sh` or `propwash setup --blackbox-decoder` does, from the same pinned commit); a blackbox file with more than 256 logs is refused.
- `summary_for_ui` is a short human string, e.g. `Betaflight 4.5.5: dyn_notch_count = 3 (0..5)`, `3 doc results`, `Blackbox log 3: 11 findings (8 warnings)`.

## HTTP API

All JSON. Errors: `{"error": {"code": str, "message": str, ...extras}}` with a suitable status (extras: `retry_after` on 429, `logs` on `analysis_failed`); 429s also carry a `Retry-After` header. Any route: `404 not_found` / `405 method_not_allowed` for an unknown path or method, `401 unauthorized` without the access token, `403 cross_site` (below). JSON endpoints: `415 unsupported_media_type`, `400 invalid_json`, `400 invalid_request` (a body that fails validation), `413 too_large`.

Every response carries `Content-Security-Policy: default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`, `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`. Cross-site protection (nothing uses cookies, but a page elsewhere could make a visitor's browser post a chat on the server's key): a non-GET `/api/*` request whose `Sec-Fetch-Site` is neither `same-origin` nor `none` gets `403 cross_site`, and the JSON endpoints require `Content-Type: application/json` (`415 unsupported_media_type`), which a cross-site page can't send without a preflight.

- `GET /` → `static/index.html`; `GET /static/...` → static files. Both `Cache-Control: no-cache` (revalidated by ETag, so a 304): with no build step the file names carry no content hash, and a long max-age would run an old `app.js` against a new `api.js` or backend after an upgrade.
- `GET /api/health` → `{"ok": true, "index_ready": bool, "settings": int, "boards": int, "chunks": int, "version": str}`. `index_ready` is the same rule as `propwash status`: settings for all three firmwares (`build.covers_all_firmwares`). While `propwash setup --status-port` builds a fresh install, a stand-in page answers instead: `index_ready: false` plus `"setup": "running"`, and `503 index_building` on other `/api/*` paths.
- `GET /api/config` → `{"key_mode": "server"|"byok"|"both", "server_key": bool, "models": [..], "default_model": str, "web_search": bool, "transcripts": bool, "max_upload_mb": int, "access_token_required": bool, "server_key_password_required": bool, "firmwares": {"betaflight": [versions], "inav": [...], "ardupilot": [...]}}`. `server_key_password_required` is true when `PROPWASH_SERVER_KEY_PASSWORD` is set and `key_mode` is `server` or `both`. Versions come from the index, or the fetch lists for a firmware it doesn't hold yet.
- `POST /api/upload` (multipart, field `file`) → `{"file_id": str, "name": str, "size": int, "kind": "blackbox"|"ardupilot"|"cli"|"unknown", "logs": [...]?}`. `file_id` is 32 random hex chars. Kind is sniffed from content: Betaflight/iNav blackbox header `H Product:`; ArduPilot DataFlash magic `0xA3 0x95` (or a text log's `FMT` lines); CLI text containing `# version`/`set `/`diff`. `logs` (blackbox only): `[{"index": 1-based, "size_bytes", "firmware", "craft", ...}]`, plus `duration_s`, `frames`, `start` when `blackbox_decode` is built. Files are streamed to disk and stored as `DATA/uploads/<file_id>/<sanitized-name>`; the original name is never used as a path component unsanitized. Errors: `400 invalid_upload`, `413 too_large`, `422 too_many_logs`, `429 rate_limited`.
- `POST /api/analyze` `{"file_id"? , "text"? , "log_index"? , "version"?}` (exactly one of `file_id`/`text`; text up to 2 MB) → `200` with the analyzer's JSON directly (no LLM, works without any API key). Plot URLs (`/api/files/...`) are included when produced; server paths are scrubbed. Failures: `400 invalid_request` (neither or both of `file_id`/`text`), `400 invalid_file_id`, `413 too_large` (text over 2 MB), `422 analysis_failed` (the analyzer's `error` as the message, plus the file's `logs` when known, e.g. a `log_index` out of range), `422 unsupported_file`, `404 not_found` (expired upload), `429 rate_limited` (`PROPWASH_UPLOAD_RATE_LIMIT`), `503 index_missing` (CLI analysis needs the index).
- `GET /api/files/{file_id}/plots/{name}` → PNG (name must match `^[A-Za-z0-9_.-]+\.png$` and exist inside that upload dir). No access token needed (see `PROPWASH_ACCESS_TOKEN`).
- `POST /api/chat` → `text/event-stream`. Body:
  ```json
  {"history": [ /* API-format messages from earlier turns, unchanged */ ],
   "message": "user text",
   "attachments": [{"file_id": "...", "name": "...", "kind": "blackbox", "log_index": 2}, {"kind": "cli_text", "name": "FC read (Web Serial)", "text": "..."}],
   "context": {"firmware": "betaflight", "version": "4.5"},
   "model": "claude-opus-5"}
  ```
  Headers: `X-Anthropic-Key` (BYOK), `X-Propwash-Password` (the host's password, for the server key), `Authorization: Bearer` (access token). Which key pays: "Key resolution" below.
  At most 10 attachments. `log_index` (optional, 1-based) is the log the pilot picked in a multi-log blackbox file. The server builds the new user turn: the user's text, inline `cli_text` attachments as text, then a context block with the selected firmware/version and the attachments (`file_id`, name, kind, log count, selected `log_index`), described from the server's own upload records (the client's name and kind aren't trusted; an expired upload is listed as unavailable). Inline `cli_text` is also stored as an upload of kind `cli` (up to 2 MB) and listed with its `file_id`; the inline copy is capped at 200 KiB (204,800 bytes), with a note that `analyze_cli_dump` with the `file_id` reads all of it.
  Failures before the model is called are ordinary JSON errors, not SSE: `400` (`invalid_json`, `invalid_request`, `model_not_allowed`, `invalid_history`, `empty_message`, `invalid_file_id`, `invalid_log_index`, `invalid_api_key`), `401` (`api_key_required`, `password_required`, `key_or_password_required`, `bad_password`: see "Key resolution"; no model call is made) or `401 unauthorized` (access token), `403 cross_site`, `413` (`too_large`, `history_too_long`), `415`, `429` (`rate_limited`, `too_many_attempts`), `503 index_missing`. Once the stream has started, failures are `error` events.

### Key resolution (POST /api/chat)

`pick_key` in `web/app.py`, after the body is validated and before the server key's history cap and rate limit (so a refused password costs no chat allowance):

| `PROPWASH_KEY_MODE` | `X-Anthropic-Key` | `PROPWASH_SERVER_KEY_PASSWORD` | Result |
|---|---|---|---|
| `byok` | sent | (ignored) | the user's key; not rate limited |
| `byok` | not sent | (ignored) | `401 api_key_required` |
| `server` | (ignored) | unset | the server key; rate limited |
| `server` | (ignored) | set | right `X-Propwash-Password`: the server key, rate limited. Missing: `401 password_required`. Wrong: `401 bad_password` |
| `both` | sent | (not checked) | the user's key; not rate limited |
| `both` | not sent | unset | the server key; rate limited |
| `both` | not sent | set | right password: the server key, rate limited. Missing: `401 key_or_password_required` ("Add your own Anthropic API key, or enter the host's password, in Settings."). Wrong: `401 bad_password` |

- The password is compared with `hmac.compare_digest` on the UTF-8 bytes. It never appears in a response, SSE event, error message or log line, and it never reaches the model client: it unlocks the server key and is not one.
- Wrong passwords are counted per client (`address_bucket(client_ip(...))`, the same as the rate limits: honouring `PROPWASH_TRUST_PROXY`, an IPv6 /64 as one client) in a one-hour sliding window. After 10, every request from that client that carries a password gets `429 too_many_attempts` (with `Retry-After` and `retry_after`) without being checked, the right password included, or the refusals would confirm a guess. A request without a password isn't a guess and isn't counted. A right password clears no count: behind a shared address one person's success must not buy a guesser more tries.
- Someone with many addresses gets past that, so wrong passwords from everyone together are capped too: after 200 in an hour, every password from anyone gets the same `429 too_many_attempts` ("locked for everyone") until the oldest expire, and a warning is logged (once per lockout, without values). Own keys keep working. The cost, that a guesser can keep friends off the key, is the price of a key that can't be brute-forced from a botnet or an IPv6 /48.
- Counts live in memory, like the rate limits: a restart clears them. Each limiter keeps at most 50,000 clients, dropping the least recently seen first, so memory and time per request stay flat however many addresses send.
- Startup warnings (logged once when the app is built, naming variables only): a password set in `byok` mode is ignored; `both` with a real server key and neither a password nor `PROPWASH_ACCESS_TOKEN` lets anyone who can reach the server spend the key.
- The client sends `X-Propwash-Password` only on `/api/chat`, and only when the server key would pay: never together with the user's key, never in `byok` (`chatAuthHeaders` in `static/api.js`).

### SSE events

Each event is `event: <type>\ndata: <json>\n\n`. While nothing happens for 15 s (a long analyzer run) the stream carries `: keepalive` comment lines, which SSE parsers ignore. The turn runs in its own task; closing the connection cancels it and the model stream.

| type | data | meaning |
|---|---|---|
| `start` | `{"model": str}` | request accepted |
| `thinking` | `{"text": str}` | summarized-thinking delta (UI shows a subtle "thinking" line) |
| `text` | `{"text": str}` | answer text delta (markdown) |
| `tool_start` | `{"id": str, "name": str, "input": obj, "server": bool}` | a client or server tool call began (server = web_search/web_fetch) |
| `tool_end` | `{"id": str, "name": str, "ok": bool, "summary": str, "plots": [url]}` | tool finished |
| `source` | `{"title": str, "url": str, "kind": str}` | a citable source surfaced by a tool result or web search (deduped per turn) |
| `notice` | `{"message": str}` | non-fatal notice (cut off, step limit, fallback model used) |
| `usage` | `{"input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"}` | cumulative for the turn |
| `history` | `{"messages": [...]}` | the messages to append to the client's stored history (the new user turn, all assistant turns, all tool-result turns), exactly as sent to/received from the API; only for a turn that didn't fail |
| `error` | `{"code": str, "message": str, "retry_after"?: int}` | fatal for this turn (codes under "Agent loop") |
| `done` | `{}` | end of stream |

Order: `start` first; `done` last, right after exactly one of `history` or `error`; each `tool_start` before its one `tool_end`.

The client stores `history` per conversation (localStorage) and sends it back verbatim.

## Frontend (static/)

- No build step. ES modules, plain CSS. Third-party code vendored in `static/vendor/` with pinned versions and licenses: a markdown renderer and DOMPurify. All model output is rendered through DOMPurify; links open in a new tab with `rel="noopener noreferrer"`.
- CSP-friendly: no inline scripts or handlers.
- Layout: conversation list (localStorage), chat pane, composer with attach (logs/diff files), paste-diff, "Read my quad (USB)" (Web Serial), firmware/version selector, model selector, settings (your API key, the host's password, access token), new chat, export conversation as Markdown.
- Settings shows the ways in that `/api/config` offers (`settingsLayout` in `format.js`): `byok`, the API key field; `server` with a password, only the password field; `both` with a password, two separate options, "Use your own Anthropic key" and "Or use the host's key" (a saved key wins, as on the server). A secret saved in this browser always keeps its section, saying when it isn't sent, so it can be removed after the host stops asking for it. Key, password and token are kept in localStorage (`secret:apiKey`, `secret:hostPassword`, `secret:token`), each with a plain-text warning and a Remove button. Save writes only the shown fields that changed, trimmed; a password that isn't printable ASCII is refused, since it can't be the host's (`settingsChanges`).
- Credentials: the composer shows a reminder, and Send opens Settings instead, when chat is missing what the server would ask for (`missingCredential` in `api.js`). A chat refused with `api_key_required`, `password_required`, `key_or_password_required` or `bad_password` reloads `/api/config` (the host may have changed it since the page loaded) and opens Settings on the field that fixes it, with that code's message (`credentialPrompt` in `format.js`); another 401 asks for the access token; `429 too_many_attempts` shows its wait inline, like other 429s (`credentialAction`).
- Rendering: streaming markdown; tool activity as compact chips (`Checked setting · Betaflight 4.5.5 dyn_notch_count`), expandable to show input/summary; plots inline (plain `<img>`: the plot route needs no token); sources list under each answer; a thinking indicator while `thinking` events stream; errors inline with retry (not offered for 400/413/415/422, which would fail the same way).
- Attachments: at most 10 per message (the backend's cap). A multi-log blackbox file gets a log picker; the pick goes to `/api/analyze` and to chat as `log_index`, and "Ask about these findings" sends the log the card is about.
- Several tabs: a conversation is written by one tab at a time (a Web Lock per conversation while it streams or analyzes); the others reload it from `storage` events.
- Web Serial (`serial.js`, Chrome/Edge, secure context): request port → 115200 baud → send `#` → read until prompt → run `version`, `diff all` (read-only allowlist identical to `propwash/tools/fc_serial.py`) → send `exit` (reboots without saving) → attach as `cli_text` and offer "Analyze" (calls `/api/analyze` with text) and "Ask" (sends to chat). Prompt detection: output ends with `\n# ` and the port has been quiet ≥ 300 ms. Props-off reminder before connecting.
- Works without an API key for everything that doesn't need the model: uploads + `/api/analyze` render findings as cards.
- Dark, restrained look (FPV OSD-inspired accents, not neon). Mobile-friendly. Keyboard: Enter sends, Shift+Enter newline.

## Data and licensing rules for the public repo

- The repo contains code, docs, tests, the SITL harvest fixtures (Betaflight output, GPL-3.0) and the vendored frontend libraries in `static/vendor/` (marked, MIT; DOMPurify, Apache-2.0 or MPL-2.0). It does **not** contain `data/` (cloned sources, index, uploads), sample logs, or any transcripts. Upstream licenses: README, "Data and licenses".
- The index is built from the upstream projects at install time (`propwash build`); every chunk keeps its source URL so answers cite and link.
- Joshua Bardwell transcripts are not part of the public app, and propwash has no way to fetch them. `search_bardwell` only appears when an operator already has transcript files of their own under `DATA/youtube/<channel>/` and sets `PROPWASH_ENABLE_TRANSCRIPTS=1`. Otherwise the system prompts (web and MCP) tell the model to point people to his channel search (`https://www.youtube.com/@JoshuaBardwell/search?query=...`) instead.
