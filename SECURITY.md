# Security

## Reporting a vulnerability

Please report security problems privately through GitHub: the repository's **Security**
tab, then **Report a vulnerability**. Don't open a public issue for them. Include what
you found, how to reproduce it, and what an attacker gains. This is a volunteer project,
so replies are best effort, but reports are read and fixed before anything else.

If that button is missing (private reporting is off, or you are on a fork), open an
issue titled "Security contact request" with no details. A maintainer will open a private
security advisory and add you to it, and the details go there.

Only the latest `main` is supported. If you run a deployment, update to it.

## What the app does with API keys

- **Server key** (`ANTHROPIC_API_KEY`): read from the environment at startup, used only
  to call the Anthropic API, never sent to the browser, written to disk, or logged. The
  Docker image never contains one; it arrives as an environment variable at run time.
- **Your own key** (bring-your-own-key mode): the browser keeps it in this site's
  `localStorage` on your device and sends it with each chat request in the
  `X-Anthropic-Key` header. The server uses it for that request only and never stores,
  logs, or echoes it, including in error messages (a rejected key is reported as
  rejected, without the key). Anyone with access to that browser profile can read it,
  so don't enter a key on a shared computer, and prefer a key in an Anthropic Console
  workspace with a spend limit.
- **Host's password** (`PROPWASH_SERVER_KEY_PASSWORD`): when set, a chat on the server
  key (modes `server` and `both`) must carry it in the `X-Propwash-Password` header. The
  browser stores it in `localStorage` like a key and sends it only to this server, only
  with chats that use the server key. The server compares it in constant time, never
  logs or echoes it, and never passes it to the model client. Each client address (an
  IPv6 /64 counts as one) gets 10 wrong guesses an hour, and after 200 wrong guesses from
  everyone together in an hour every password is refused unchecked until the window
  passes. Someone with many addresses can therefore lock friends off the key for up to
  an hour, but gets no more than 200 guesses an hour; own keys keep working. The app
  refuses to start with a password under 12 characters or outside printable ASCII. The
  password only decides whose key pays: it doesn't close the app to anyone (the access
  token does).
- **Access token** (`PROPWASH_ACCESS_TOKEN`): when set, every `/api/*` call needs
  `Authorization: Bearer <token>` except `/api/health` and plot images
  (`GET /api/files/{file_id}/plots/{name}`). An `<img>` can't send the header, and a
  plot's URL already carries its upload's 128-bit random `file_id`. The browser stores
  the token in `localStorage` the same way.
- Model output is rendered through DOMPurify, links open with
  `rel="noopener noreferrer"`, and the frontend has no inline scripts, so the page can
  run under a strict Content Security Policy. These exist largely to keep a stored key
  away from injected script.

## Uploads

- Flight logs and CLI dumps are stored as `DATA/uploads/<file_id>/<sanitized-name>`,
  where `file_id` is 32 random hex characters. The original file name is never used as
  a path component unsanitized. The kind is sniffed from the content, not the name.
- Uploads are capped at `PROPWASH_MAX_UPLOAD_MB` (64 by default) and deleted, with any
  plots, after `PROPWASH_UPLOAD_TTL_HOURS` (24 by default). Uploads and analyses are
  limited per client IP (`PROPWASH_UPLOAD_RATE_LIMIT`) and the store as a whole is capped
  (`PROPWASH_UPLOAD_QUOTA_MB`, oldest deleted first).
- Files are parsed locally: Betaflight/iNav logs by `blackbox_decode`, ArduPilot logs by
  pymavlink. `blackbox_decode` is a C program built from one pinned
  betaflight/blackbox-tools commit, the same whether `scripts/build-blackbox-decode.sh`,
  `propwash setup --blackbox-decoder` or the MCP server's analyzer (on first use, when
  the binary is missing) builds it: that exact commit is fetched and checked before
  building, and upstream's Makefile and the compiler get nothing from the caller's
  environment but `PATH`, so no keys or tokens reach them. The web app never builds it.
  The Docker image builds it at image build time and ships no compiler.
- These parsers read untrusted input, which is one reason to run propwash in a container
  or as an unprivileged system user (both deployment paths in `docs/deploy.md` do). The
  web app runs each analysis in a child process whose environment has every variable
  named like a secret (`KEY`, `TOKEN`, `SECRET`, `PASSWORD`, `CREDENTIAL`) removed, and
  kills it, with anything it started, at a timeout.
- No web-app model tool takes a filesystem path: files are referenced by `file_id` only,
  the firmware source reader is confined to the fetched source tree, and plots are served
  only by a strict file-name pattern from inside their upload's directory. (The MCP
  server's analyzers do take local paths: it runs as you, for a client on your machine.)
- When you chat, your message, any CLI text you attach, and the analyzers' findings on
  your uploads are sent to the Anthropic API under whichever key is in use. The raw log
  file is not.

## USB and your flight controller

- The server never touches USB. Reading a quad happens in your browser through Web
  Serial (Chrome or Edge, on HTTPS or localhost), and only after you pick the port in
  the browser's own permission prompt.
- The reader is read-only by construction. It enters the CLI, sends commands from a
  fixed allowlist (`version`, `diff all`, `dump`, `status`, `get`, `resource` and similar,
  the same list as `src/propwash/tools/fc_serial.py`), and leaves with `exit`, which
  reboots the flight controller without saving. Commands that change anything (`set`,
  `save`, `defaults`, `bl`, `dfu`, `flash` and the rest) cannot be sent. Take the props
  off anyway whenever a battery is connected.
- The MCP server's `read_flight_controller` uses the same allowlist over a local serial
  port; `read_ardupilot_params` only requests the parameter list over MAVLink.

## Running a deployment safely

- A deployment with a server key spends your money for anyone who can reach it. Set
  `PROPWASH_ACCESS_TOKEN` or `PROPWASH_SERVER_KEY_PASSWORD`, keep `PROPWASH_RATE_LIMIT`,
  and put TLS in front.
- That includes an instance that only listens on localhost (`propwash serve`, the Compose
  file, a port VS Code forwards from a codespace). Web pages open in your browser can
  reach localhost too, for example through DNS rebinding, which makes a page on another
  site look same-origin to the browser. The token or password is what such a page can't
  supply.
- Uploads and log analysis need no model key. The limits above are per IP address, so
  an internet-facing instance without a token is open to anyone with enough addresses to
  spend its CPU. Keep one behind `PROPWASH_ACCESS_TOKEN` in BYOK mode too unless it is
  meant to be public; the Render Blueprint generates one.
- Set `PROPWASH_TRUST_PROXY` only behind a reverse proxy you control, to the number of
  proxies that append to `X-Forwarded-For`; otherwise clients can spoof it and dodge the
  rate limit and the wrong-password counts. Start the app with `propwash serve`, which
  turns off uvicorn's own `X-Forwarded-For` handling: by default uvicorn believes the
  header from any connection over 127.0.0.1, so a local proxy, a forwarded port or a
  DNS-rebinding page could pick its own address before the app sees the request. If you
  run uvicorn yourself, pass `--no-proxy-headers`.
- The container starts as root only to hand its data volume to an unprivileged user
  (uid 1000), then drops to it with `no_new_privs` set for setup and serving.

See `docs/deploy.md` for the details.
