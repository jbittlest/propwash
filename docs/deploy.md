# Deploying propwash

propwash is one Python process (FastAPI under uvicorn) and one data directory holding
the fetched upstream sources, the SQLite index and uploads. Every way of running it
below is the same `propwash serve` behind a different wrapper.

| Where | Good for | Effort |
|---|---|---|
| [GitHub Codespaces](#github-codespaces) | Trying it, developing, personal use with your own key | One click |
| [Docker Compose](#docker-and-docker-compose) | A laptop or home server | `docker compose up` |
| [Render](#render) | A public or club instance on the internet | A Blueprint, a paid instance |
| [Bare metal](#bare-metal-systemd-and-a-reverse-proxy) | A VPS you already run | systemd unit + reverse proxy |

Configuration is environment variables only; `.env.example` lists every one with
comments, and `docs/web-design.md` is the reference.

## What first start does

The index is built from the upstream projects at install time, not shipped. On first
start (the container entrypoint, or `propwash setup` by hand):

1. **fetch**: shallow, sparse git clones of Betaflight, iNav and ArduPilot at the pinned
   releases, plus their docs, wikis, presets, board definitions, ExpressLRS, EdgeTX,
   HDZero, Bluejay and AM32 docs; ArduPilot parameter and log-message metadata from
   autotest.ardupilot.org; release notes from the GitHub API. Usually one to three
   minutes on a server connection.
2. **build**: parse all of that into `propwash.db`. About 30 seconds on a recent laptop,
   a minute or two on a small cloud instance, peaking around 400 MB of RAM.

The blackbox analyzer also needs `blackbox_decode`, compiled from a pinned
betaflight/blackbox-tools commit by `scripts/build-blackbox-decode.sh` (under a minute;
`propwash setup --blackbox-decoder` builds the same commit). The Docker image builds it
at image build time and ships it; Codespaces and the bare metal steps below run the
script once.

Afterwards the data directory holds about 350 MB: roughly 230 MB of sources, 100 MB of
index and 20 MB of downloads. Later starts find the index and skip all of this, so they
take seconds.

It needs outbound HTTPS to github.com, api.github.com and autotest.ardupilot.org, and at
run time api.anthropic.com. The GitHub API allows 60 unauthenticated requests an hour,
which one fetch stays under; set `GITHUB_TOKEN` (no scopes needed) if you share an IP
with other GitHub API users.

In the Docker image, a small status page answers on the web port while this runs:
`/api/health` returns `{"ok": true, "index_ready": false, ...}` and every page explains
that the index is being built and reloads itself. Hosts with startup deadlines (Render
cancels a deploy that isn't healthy within 15 minutes) therefore see a live service
straight away. When setup finishes, the real app takes over the port.

If setup fails (no network, a rate limit, a full disk), the app starts anyway, logs why,
and retries setup on the next start. Log analysis works without the index; setting
lookups, docs and boards need it. `propwash status` lists what the index holds and exits
non-zero until it covers Betaflight, iNav and ArduPilot; that is the check the container
uses to decide whether to rerun setup.

## Who pays for the model

| `PROPWASH_KEY_MODE` | Who pays | Use it for |
|---|---|---|
| `byok` (default without a server key) | Each user, with their own key pasted into the app's settings | Instances for other people: hosting is your only cost |
| `server` (default with `ANTHROPIC_API_KEY`) | You | Yourself, or a group you trust |
| `both` | The user if they sent a key; otherwise you, for people with the password (`PROPWASH_SERVER_KEY_PASSWORD`) | Sharing with friends: they use your key, anyone else brings their own ([below](#sharing-your-key-with-friends)) |

In BYOK mode the key stays in the user's browser and travels with each chat request; the
server uses it for that request and never stores or logs it (details in `SECURITY.md`).
Uploads and log analysis never need a key.

If your key pays:

- **Put a lock on it.** Either set `PROPWASH_SERVER_KEY_PASSWORD`, so only people who
  have the password chat on your key (the next section), or set `PROPWASH_ACCESS_TOKEN`
  to a long random string (`python -c "import secrets; print(secrets.token_urlsafe(32))"`)
  and share it only with the people you mean to pay for; the UI asks for either once.
  Both can be set. Do this even when the app only listens on localhost: web pages open in
  a browser on that machine can reach `http://localhost:8000` too (DNS rebinding makes a
  page on another site look same-origin to the browser), and a password or token is the
  one thing such a page can't supply. In `both` mode with neither, the app logs a warning
  at startup.
- **Keep the rate limit.** `PROPWASH_RATE_LIMIT` (default `20/hour` per client IP) applies
  to chats the server key pays for. Behind a proxy it only works per client if
  `PROPWASH_TRUST_PROXY` is set; otherwise everyone shares one bucket.
- **Cap the spend at the source.** Create the key in its own Anthropic Console workspace
  and give that workspace a spend limit. That is the only limit that can't be
  misconfigured on the server.
- **Tune the cost per answer.** A chat turn with tool calls reads settings, docs and
  analyzer output, so it runs to many thousands of input tokens; prompt caching makes the
  repeated history in later turns much cheaper. To spend less, offer a cheaper model
  (`PROPWASH_MODELS=claude-sonnet-5-5`, `PROPWASH_MODEL=claude-sonnet-5-5`), lower
  `PROPWASH_EFFORT` to `medium`, or turn off web search (`PROPWASH_WEB_SEARCH=0`), which
  is billed per search on top of tokens. Current prices: Anthropic's pricing page.

Even in BYOK mode, anyone who can reach the instance can upload files and run log
analysis, which need no key. The app bounds that: a size cap per upload
(`PROPWASH_MAX_UPLOAD_MB`), a per-client limit on uploads and analyses
(`PROPWASH_UPLOAD_RATE_LIMIT`), a cap on the upload store (`PROPWASH_UPLOAD_QUOTA_MB`,
oldest deleted first) and `PROPWASH_UPLOAD_TTL_HOURS`. Those limits are per IP address,
though, and analysis is CPU-heavy, so on a small instance one determined person with
many addresses can still keep it busy for everyone. Put an instance that is reachable
from the internet behind `PROPWASH_ACCESS_TOKEN` in BYOK mode too, unless running it
open to the public is the point (the Render Blueprint generates a token). Behind your
own reverse proxy, a request limit on `/api/upload` and `/api/analyze` helps as well.

## Sharing your key with friends

The recommended setup for an instance where a few people use your key and anyone else
can bring their own, in `.env` (or your host's environment settings):

```ini
PROPWASH_KEY_MODE=both
ANTHROPIC_API_KEY=sk-ant-...
PROPWASH_SERVER_KEY_PASSWORD=several-words-nobody-would-guess
```

Tell your friends the password. They enter it once in the app's Settings, under "Or use
the host's key", and chat on your key within `PROPWASH_RATE_LIMIT` (per address, as for
any chat on your key). Everyone else sees "Add your own Anthropic API key, or enter the
host's password" and can use their own key, which the rate limit doesn't apply to. Uploads
and log analysis need neither.

- **Use a passphrase, not a word.** At least 8 characters, or the app refuses to start;
  a few unrelated words are easy to share and hard to guess. Each client address gets 10
  wrong passwords an hour (an IPv6 /64 counts as one address); after that every password
  it sends is refused (`429`) until the hour is up, the right one included. Across all
  addresses, 200 wrong passwords in an hour lock your key for everyone the same way (own
  keys still work) and the log says so: that caps what someone with many addresses can
  try, at the price of letting them keep your friends off your key for a while. Printable
  ASCII only (letters, digits, spaces, symbols): browsers can't send anything else in a
  header, and the app refuses to start with anything else.
- **Behind a proxy, set `PROPWASH_TRUST_PROXY`.** Wrong passwords are counted per client
  address like the rate limits. If the app sees every visitor as the proxy, one person's
  typos lock everyone out for an hour.
- **To change it,** edit the variable and restart. Friends then see "That isn't the host's
  password" and enter the new one. Restarting also clears all wrong-password counts.
- **It is not an access token.** The password only decides whose key pays; the instance
  stays open to anyone who can reach it. For a private instance, set
  `PROPWASH_ACCESS_TOKEN` as well: people need the token to use the app at all, and the
  password to use your key.
- **Where to set it:** `.env` (or the shell you run `docker compose` from) for Docker
  Compose, `/etc/propwash.env` on bare metal, the service's **Environment** page on
  Render, a Codespaces secret of that name in a codespace.
- The browser keeps the password in `localStorage`, like a key, and sends it only to this
  server and only with chats that use your key. The server never logs or echoes it.

With `PROPWASH_KEY_MODE=server` the password is required for every chat, and visitors
can't bring their own keys. In `byok` mode it is ignored (the app says so at startup).

## GitHub Codespaces

1. On the repository page: **Code**, **Codespaces**, **Create codespace on main**. To use
   your own key without pasting it into the app, first add an `ANTHROPIC_API_KEY`
   Codespaces secret (GitHub **Settings**, **Codespaces**, **Secrets**, with access to this
   repository), or use **New with options** where the dev container asks for it. Add a
   `PROPWASH_ACCESS_TOKEN` secret (any long random string) alongside it: VS Code desktop
   forwards the port to localhost on your machine, where other web pages can reach it.
2. Creation installs dependencies, builds `blackbox_decode` and runs `propwash setup`:
   about five minutes, visible in the "postCreateCommand" terminal.
3. The web app then starts on port 8000 and the forwarded URL opens in a new browser tab
   (the app refuses to be framed, so VS Code's built-in preview can't show it). Its log is
   `/tmp/propwash-server.log`. Use Chrome or Edge for "Read my quad (USB)": the URL is
   HTTPS, so Web Serial works, and your browser talks to the USB port on your own machine.

Forwarded ports are private to your GitHub account by default. If you make port 8000
public, set `PROPWASH_ACCESS_TOKEN` first, whoever pays for the model.

After adding or changing a secret, restart the codespace, or restart the server:
`pkill -f "propwash serve"; bash .devcontainer/start-server.sh`. For development, stop it
and run `.venv/bin/propwash serve --reload` in a terminal.

The codespace stops when idle; the index lives on its disk, so the next start takes
seconds. A 2-core machine is enough.

`devcontainer.json` sets `"waitFor": "postStartCommand"`: Codespaces otherwise runs the
setup and start commands only once an editor attaches, which never happens for a codespace
created with `gh codespace create` or woken up by someone opening its port link. So
creation takes as long as setup (several minutes on 2 cores), and every start launches the
app, with your Codespaces secrets.

### Sharing a codespace's link with a friend

1. Add the Codespaces secrets `ANTHROPIC_API_KEY` and `PROPWASH_SERVER_KEY_PASSWORD`
   (8+ characters) with access to the repository:
   `gh secret set NAME --user --app codespaces --repos OWNER/propwash` prompts for each value.
2. `gh codespace create -R OWNER/propwash -b main -m basicLinux32gb --idle-timeout 240m`
3. `gh codespace ports visibility 8000:public -c CODESPACE` and share the URL that
   `gh codespace ports -c CODESPACE` prints, plus the password.

Anyone with the link can analyze logs; only people with the password chat on your key.
The link works while the codespace runs (it stops after the idle timeout; start it again
from github.com/codespaces or with `gh codespace ssh -c CODESPACE -- true`). Codespaces is
a development environment, not a host: fine for a friend or two, not for a public site.

## Docker and Docker Compose

```bash
cp .env.example .env        # optional: uncomment what you need
docker compose up --build   # first start: a few minutes of setup in the log
```

Then open http://localhost:8000. Sources, index and uploads live in the `propwash-data`
volume (`docker compose down -v` deletes it). Useful commands:

```bash
docker compose logs -f propwash
docker compose exec -u propwash propwash propwash status
```

Give `docker compose exec` the `-u propwash` every time: it runs as root otherwise, and
anything it writes under `/data` ends up root-owned. (The entrypoint hands such files
back to the app user on the next start, but until then setup and uploads can fail.)
`docker compose run --rm propwash <command>` goes through the entrypoint and needs no
flag.

Compose publishes the port on 127.0.0.1 only, because Docker-published ports bypass host
firewalls such as ufw. Loopback alone doesn't protect a server key, though: web pages
open in a browser on the same machine can reach localhost too. Whenever
`ANTHROPIC_API_KEY` is set, set `PROPWASH_ACCESS_TOKEN` or `PROPWASH_SERVER_KEY_PASSWORD`
too. To serve other machines, put
a TLS reverse proxy in front (see bare metal below: the same nginx or Caddy config works
with the container), or change the mapping to `"8000:8000"`. Web Serial needs HTTPS or
localhost, so a plain `http://192.168...` address can't read a quad anyway.

Compose doesn't pass `GITHUB_TOKEN` through from your shell, where it is often a personal
token with broad scopes. If first-start setup hits the GitHub API rate limit, run it once
with a token, then start as usual:

```bash
GITHUB_TOKEN=... docker compose run --rm -e GITHUB_TOKEN propwash propwash setup
docker compose up -d
```

A `GITHUB_TOKEN` in `.env` is used too. Either way the entrypoint unsets it before
starting the server.

Without Compose:

```bash
docker build -t propwash .
docker run -d --name propwash -p 127.0.0.1:8000:8000 -v propwash-data:/data \
  --env-file .env --restart unless-stopped propwash
```

The image holds code and the pinned `blackbox_decode`, never data or keys, and no
compiler. It starts as root just long enough to hand everything under `/data` to its
unprivileged user (uid 1000), then drops to it with `no_new_privs` set. Give it 2 GB of
memory if people will upload long blackbox logs. Any command after the image name
replaces the web server, e.g. `docker run --rm -v propwash-data:/data propwash
propwash status`.

**Updating.** `git pull && docker compose up --build -d` updates the code. An existing
index is not rebuilt automatically, so after an update that adds firmware versions or
changes the ingest code, rebuild it:

```bash
docker compose stop propwash
docker compose run --rm propwash propwash setup     # fetch what's missing, rebuild
docker compose up -d
```

Sources that track a branch (docs, wikis, presets, board configs) are cloned once, and
release notes are downloaded once. To refresh them, run
`propwash fetch --force --only docs wiki presets config releases` in place of
`propwash setup` above (delete `/data/downloads/releases` first to get new release
notes), then `propwash build`.

## Render

`render.yaml` is a Blueprint for one Docker web service: a `1c-2g` instance, a 5 GB
persistent disk at `/data`, health checks on `/api/health`, BYOK mode, a generated
`PROPWASH_ACCESS_TOKEN`, and `PROPWASH_TRUST_PROXY=3`.

1. Fork the repository.
2. In the Render dashboard: **New**, **Blueprint**, pick your fork. Render asks for
   `ANTHROPIC_API_KEY` and `PROPWASH_SERVER_KEY_PASSWORD`; leave both empty for a BYOK
   instance.
3. The first deploy builds the image (a few minutes), then runs first-start setup on the
   disk (a few more). The status page answers health checks within seconds, so the
   deploy goes live quickly and visitors see "first start" until the app takes over.
   Watch it in the **Logs** tab.
4. Copy `PROPWASH_ACCESS_TOKEN` from the service's **Environment** page and give it to the
   people who should use the instance. The app asks for it once per browser.

Things to know:

- Keep the access token, even in BYOK mode, unless you mean to run a public instance.
  Uploads and log analysis need no model key, so without a token anyone who finds the URL
  can use the instance's single CPU and its disk, up to the per-client limits (see "Who
  pays for the model"). To go public anyway, delete `PROPWASH_ACCESS_TOKEN` in the
  service's **Environment** and consider a larger plan.
- `PROPWASH_TRUST_PROXY=3`: on Render, `X-Forwarded-For` has been observed to read
  `<client>, <Cloudflare edge>, <Render proxy>`, appended to whatever the client sent, so
  the client is the third entry from the right. With `1`, every visitor would get the
  Render proxy's address and share one rate-limit bucket. If Render changes that chain,
  this number has to follow it: too high lets clients choose their own address.
- Disks need a paid instance, and a service with a disk runs one instance and is briefly
  down during each deploy (Render stops the old instance before starting the new one).
  The sources and index on the disk survive deploys, so only the first one is slow.
- `1c-2g` is sized for blackbox analysis of large logs; setup alone fits in less. Change
  `plan` in `render.yaml` or in the dashboard.
- To pay with your own key: set `ANTHROPIC_API_KEY` and `PROPWASH_KEY_MODE=server` (or
  `both`) in the service's **Environment**, and keep `PROPWASH_ACCESS_TOKEN` and
  `PROPWASH_TRUST_PROXY=3`. To share it with friends, use `both` and add
  `PROPWASH_SERVER_KEY_PASSWORD` ([Sharing your key with friends](#sharing-your-key-with-friends)).
- After an update that changes firmware versions or ingest code, delete the index from
  the service's **Shell** (`rm /data/propwash.db`) and restart or redeploy: the entrypoint
  rebuilds it on start, as the app's own user, with the status page up meanwhile. (Running
  `propwash setup` in the Shell works too, but as root: restart afterwards so the
  entrypoint hands the files it wrote back to the app user.)

## Bare metal: systemd and a reverse proxy

On a Debian or Ubuntu server with git, a C compiler (`build-essential`) and
[uv](https://docs.astral.sh/uv/getting-started/installation/) installed system-wide:

```bash
sudo useradd --system --create-home --home-dir /var/lib/propwash --shell /usr/sbin/nologin propwash
sudo git clone https://github.com/jbittlest/propwash /opt/propwash
sudo chown -R propwash:propwash /opt/propwash
cd /opt/propwash
sudo -u propwash -H uv sync --frozen --no-dev
sudo -u propwash -H env PROPWASH_DATA=/var/lib/propwash/data sh scripts/build-blackbox-decode.sh
sudo -u propwash -H env PROPWASH_DATA=/var/lib/propwash/data .venv/bin/propwash setup
sudo install -m 600 .env.example /etc/propwash.env    # then edit: keys, token, proxy
```

Running everything as `propwash` matters: if uv downloads a Python, it lands in that
user's home, where the service can read it. If setup hits the GitHub API rate limit, add
`GITHUB_TOKEN=...` after `env` on the setup line; the service itself doesn't need it.

`/etc/systemd/system/propwash.service`:

```ini
[Unit]
Description=propwash web app
After=network-online.target
Wants=network-online.target

[Service]
User=propwash
Group=propwash
WorkingDirectory=/opt/propwash
EnvironmentFile=/etc/propwash.env
Environment=PROPWASH_DATA=/var/lib/propwash/data
Environment=PROPWASH_TRUST_PROXY=1
ExecStart=/opt/propwash/.venv/bin/propwash serve --host 127.0.0.1 --port 8000
Restart=on-failure
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/propwash

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now propwash
journalctl -u propwash -f
```

`propwash serve` binds 127.0.0.1 by default; only the proxy should be reachable from
outside. Put TLS in front with either of these.

Caddy (fetches and renews certificates itself, and streams server-sent events as they
arrive):

```
propwash.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

nginx (certificates from certbot or similar):

```nginx
server {
    listen 443 ssl;
    server_name propwash.example.com;
    # ssl_certificate / ssl_certificate_key: from certbot

    client_max_body_size 64m;        # at least PROPWASH_MAX_UPLOAD_MB

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;         # chat answers stream token by token (SSE)
        proxy_read_timeout 600s;     # a long agent turn can be quiet for a while
    }
}
```

`PROPWASH_TRUST_PROXY=1` makes the app take the client IP from the `X-Forwarded-For`
entry your proxy appended (the last one), so rate limits see real clients. With a chain
of proxies, set it to the number of entries they append (a CDN in front of nginx: 2).
Leave it at 0 whenever clients can reach the app directly, or they can forge the header.
At 0 the header is ignored entirely: `propwash serve` turns off uvicorn's own
`X-Forwarded-For` handling, which would otherwise believe the header from anything that
connects over 127.0.0.1. If you start uvicorn yourself instead, pass `--no-proxy-headers`.

To update: `sudo -u propwash git -C /opt/propwash pull`, `sudo -u propwash -H uv sync
--frozen --no-dev` in `/opt/propwash`, then `sudo systemctl restart propwash`. Rebuild the
index as in the Docker section (`propwash setup` as the `propwash` user with the same
`PROPWASH_DATA`) when firmware versions or ingest code change.

## Troubleshooting

- **`index_ready: false` after first start.** Read the setup output in the log. Usual
  causes: no route to github.com, the GitHub API rate limit (set `GITHUB_TOKEN`), or a
  full disk. Restart to retry, or run setup by hand as the app user:
  `docker compose run --rm propwash propwash setup` (or `docker compose exec -u propwash
  propwash propwash setup`), or `propwash setup` as the service user on bare metal.
- **The app exits at startup naming a variable.** Invalid configuration fails fast rather
  than falling back to a default that changes who pays, e.g.
  `PROPWASH_KEY_MODE=server` without `ANTHROPIC_API_KEY`, or a
  `PROPWASH_SERVER_KEY_PASSWORD` with accents or emoji or under 8 characters. Fix the
  variable.
- **Friends get "Too many wrong passwords".** Ten wrong passwords from one address lock
  it out of your key for an hour; own keys still work. Restarting the app clears the
  counts. If it keeps happening to everyone at once, the app is behind a proxy without
  `PROPWASH_TRUST_PROXY`, so every visitor shares one address. If the message says the
  key is "locked for everyone", 200 wrong passwords arrived within an hour, which the log
  also reports: someone is probably guessing. Restart to let friends back in. If it keeps
  happening, set `PROPWASH_ACCESS_TOKEN` as well: without the token nobody reaches chat to
  guess at all.
- **Answers arrive all at once, or the chat times out, behind a proxy.** Turn off response
  buffering for the app (`proxy_buffering off` in nginx) and raise the read timeout.
- **Uploads fail with 413.** Raise the proxy's body limit (`client_max_body_size`) to at
  least `PROPWASH_MAX_UPLOAD_MB`.
- **Permission denied under `/data`.** Usually files a root `docker compose exec` left
  behind. The container gives everything under `/data` back to the app user whenever it
  starts as root, so restart it. If you run it with `--user`, that user must own the
  volume.
- **"Read my quad" is missing or greyed out.** Web Serial needs Chrome or Edge and an
  HTTPS page (or localhost).
