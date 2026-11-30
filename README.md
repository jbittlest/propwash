# propwash

**An FPV and drone expert you can chat with, grounded in the firmware itself.**

propwash answers Betaflight, iNav and ArduPilot questions from the source code,
the official docs and your own quad's data, not from memory. Paste a `diff all`,
drop in a blackbox log, or plug your flight controller into the browser, and it
tells you what's actually going on, with links to where every fact comes from.

**Try it: [jbittlest.github.io/propwash](https://jbittlest.github.io/propwash/)**. Drop a
blackbox log and the doctor analyzes it right in your browser (the log never leaves
your computer). Chat runs on the host's key and needs the host's password.

[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/jbittlest/propwash)

![propwash checking a Betaflight default against the firmware source and docs](docs/images/chat.png)

<sub>Screenshots are from demo mode (`PROPWASH_FAKE_LLM=1`): the tool calls and their results are real, the wording is scripted.</sub>

## What it knows

- **Every setting, per firmware version.** Betaflight 3.5 → 2026.6, iNav 2.6 → 9,
  ArduPilot Copter, Plane and Rover 4.1 → 4.7 (the newest release of each line; a
  patch release reads its line's table): names, defaults, ranges, allowed values, and
  exactly how they changed between versions. Betaflight defaults are extracted from
  the firmware source and checked against the running firmware (see
  [How the defaults are verified](#how-the-defaults-are-verified)). Older lines don't
  publish their settings in a machine-readable form (iNav before 2.6 has no defaults
  in settings.yaml; ArduPilot's versioned metadata starts at 4.1).
- **The docs.** Betaflight docs and wiki, iNav docs and wiki, the ArduPilot wiki,
  ExpressLRS, EdgeTX, HDZero, Bluejay and AM32, every GitHub release note for
  Betaflight, iNav, ArduPilot, ExpressLRS and EdgeTX, ArduPilot log-message
  definitions, and every Betaflight preset (published tunes and factory configs).
- **The source.** When the docs aren't enough it reads the firmware at the exact
  release tag and cites file and line.
- **Boards.** ~2,000 flight controllers, receivers and ESCs from the firmwares'
  own target definitions: MCU, gyro, baro, OSD chip, UART/SERIALn mapping.
- **The web**, for commercial quads, product specs and news (via Claude's web search).

## What it can do with your quad

- **Check a `diff all` or `dump`** against your exact firmware version: settings
  that don't exist in that version, out-of-range values, and misconfigurations
  like an RPM filter without bidirectional DShot, an HD OSD with no MSP UART, GPS
  Rescue with no GPS port, or VTX control with no vtxtable.
- **Read your flight controller over USB** straight from the browser (Chrome or
  Edge, Web Serial). Read-only: write commands are never sent.
- **Blackbox doctor:** drop a Betaflight blackbox log and get a verdict, the
  problems ranked the way a tuner works (what can bring the quad down, then
  hardware and noise, then the tune, then power and balance), what each one
  means, and the fixes as CLI for that firmware version, using the values the
  quad flew with and checked against that release's settings table. Crashes,
  desyncs, failsafes and in-air disarms are told apart from collisions. Under it
  sit the measurements: gyro and D-term noise (motor noise vs frame resonance vs
  prop wash), step response, motor saturation and imbalance, tracking error,
  battery sag, disarm reason.
- **Analyze ArduPilot `.bin` logs:** errors and events decoded, vibration and
  clipping, harmonic-notch placement vs the measured noise, EKF health, GPS,
  compass interference, power and brownouts, motor balance, attitude tracking.

The analyzers work without an API key. Only the chat needs one.

![A factory BetaFPV Air75 diff validated against Betaflight 4.5.5 with no AI](docs/images/diff-analysis.png)

## Run it

### GitHub Codespaces (no install)

Click **Open in GitHub Codespaces** above. The first start fetches the upstream
sources and builds the index (about 5 minutes), then the app opens in a browser
tab. Add an `ANTHROPIC_API_KEY` [Codespaces secret](https://github.com/settings/codespaces)
(with a `PROPWASH_ACCESS_TOKEN` secret beside it: [why](docs/deploy.md#github-codespaces))
or paste your key into the app's settings.

### Docker

```bash
git clone https://github.com/jbittlest/propwash && cd propwash
docker compose up
```

Open http://localhost:8000. The first start builds the index into a Docker
volume; later starts are instant.

### Local

Requires Python 3.12+, [uv](https://docs.astral.sh/uv/), git, and make with a C
compiler for the blackbox decoder (macOS: `xcode-select --install`; Debian/Ubuntu:
`build-essential`).

```bash
git clone https://github.com/jbittlest/propwash && cd propwash
uv sync
sh scripts/build-blackbox-decode.sh   # blackbox_decode from a pinned commit, into data/bin
uv run propwash setup                 # fetch sources + build the index (~350 MB, a few minutes)
uv run propwash serve                 # http://localhost:8000
```

Without the decoder, everything except blackbox log analysis works.

More options (reverse proxy, Render, systemd): [docs/deploy.md](docs/deploy.md).

## API keys and cost

Chat uses the Claude API (Claude Opus 5.5). Three modes, set with
`PROPWASH_KEY_MODE`:

| Mode | Who pays | Use it for |
|---|---|---|
| `byok` | each user pastes their own key; it stays in their browser and is only sent with their own requests | public instances |
| `server` | the `ANTHROPIC_API_KEY` on the server | your own machine or Codespace |
| `both` | users' own keys, or the server key for password holders (`PROPWASH_SERVER_KEY_PASSWORD`) | sharing with friends |

A password (`PROPWASH_SERVER_KEY_PASSWORD`: only people you give it to chat on your
key), rate limiting and an optional access token protect a server key. See
[Sharing your key with friends](docs/deploy.md#sharing-your-key-with-friends).

## Use it from Claude Desktop or Claude Code

The same tools are available as an MCP server on stdio (`uv run propwash mcp`),
once `propwash setup` has built the index.

**Claude Code:** open this folder and it offers to enable the `propwash` server
defined in `.mcp.json`.

**Claude Desktop:** add this to `claude_desktop_config.json`, with the absolute path
of your checkout. It works whatever directory Claude Desktop starts it from, since a
source checkout always uses its own `data/`:

```json
{
  "mcpServers": {
    "propwash": {
      "command": "uv",
      "args": ["--directory", "/path/to/propwash", "run", "propwash", "mcp"]
    }
  }
}
```

If Claude Desktop can't find `uv`, put its full path (the output of `which uv`) in
`command`. The MCP server runs on your machine, so it also reads log files by path
and a flight controller plugged into your computer (`read_flight_controller`,
`read_ardupilot_params`, read-only).

## How it works

```mermaid
flowchart LR
  B[Browser<br/>chat · uploads · Web Serial] -- SSE --> A[FastAPI]
  A --> L[Agent loop<br/>Claude API + tools]
  L --> K[(Index<br/>settings · docs · boards)]
  L --> T[Analyzers<br/>diff · blackbox · ArduPilot]
  L --> S[Firmware source<br/>at release tags]
  L --> W[Web search]
```

`propwash setup` shallow-clones the upstream projects (firmware source at
release tags, docs, wikis, board definitions, presets), downloads ArduPilot's
parameter and log-message metadata and the release notes, and builds a SQLite index with
full-text search. Nothing is scraped from third-party sites and every result
keeps its source URL, so answers cite and link.

### How the defaults are verified

Betaflight has no machine-readable settings reference, and its defaults are
spread across C reset templates. propwash parses `settings.c`, models the C
preprocessor and interprets the parameter-group reset code for each version,
configured as a generic flight controller (optional features compiled in, an MCU
with an FPU like every current FC). That extractor is checked against two
independent sources:

- **Betaflight's SITL** (the firmware compiled for a PC), booted and asked for
  every setting through its CLI. SITL leaves out features a real FC has (OSD, GPS,
  telemetry, LED strip and more), so it knows only part of each version's settings.
  Configured like SITL, the extractor agrees with it on **every default, range,
  allowed-value list and scope** SITL reports: 300 settings in 4.4.3, 311 in 4.5.5,
  334 in 2025.12.5, and 406 in each of 2026.6.1 and 2026.6.2. The harvests ship in
  `src/propwash/fixtures/betaflight-sitl/`. Where SITL's target differs from real
  hardware (sensor buses, motor protocol, `max_aux_channels`: 14 with an FPU, 6
  without), the index gives the real-FC value, marks the setting target-dependent
  and shows SITL's value alongside.
- **The `get` output of real flight controllers** published in Betaflight's docs for
  4.5 and 2025.12, leaving out hardware settings (sensors, pins, battery scaling and
  the like): 1,082 of 1,086 defaults agree. The other four are defaults that the
  board's own target configuration sets: `dshot_burst` in both versions,
  `dashboard_i2c_bus`, and `align_board_yaw` (that FC is mounted rotated 45°). The
  index shows the docs board's value next to those.

Settings that neither source covers rest on the static extraction alone: about
half of 4.4.3 and 2026.6.1 (no docs dump for those), about 12% of 4.5.5 and 22% of
2025.12.5, and all of 3.5.7 through 4.3.2 (see Limitations). `tests/test_bf_agreement.py`
recomputes the SITL and docs-dump numbers from the sources, and CI's weekly
from-scratch build runs it.

iNav settings come from its `settings.yaml`; ArduPilot parameters from its
versioned parameter metadata (which has no defaults, so propwash reads those
from the source when needed).

## Limitations

- Commercial ready-to-fly quads are only covered through web search and a few
  factory presets; the board database covers what the firmware defines.
- Log-analyzer thresholds follow the ArduPilot wiki where it gives one; other
  thresholds are labelled as heuristics in the output. Blackbox motor imbalance
  assumes a quad-X in Betaflight's motor order.
- Betaflight 3.5.7 to 4.3.2 defaults are source-derived only (no SITL harvest:
  4.3.2's SITL doesn't boot on macOS, where the harvests were made). 3.5 and 4.0 are
  modelled as an F722 build, the lines after as an H743, so MCU-specific defaults are
  for those chips. The blackbox doctor writes CLI fixes for 4.3 and later; older logs
  get the values in words.
- It's a tool for understanding your setup, not a substitute for testing
  carefully. Props off for any bench work, verify failsafe before flying, and
  check your local rules for VTX and radio power.

## Data and licenses

propwash's own code is MIT licensed ([LICENSE](LICENSE)). The repository also
contains third-party material: the frontend libraries vendored in
`src/propwash/web/static/vendor/` (marked, MIT; DOMPurify, Apache-2.0 or MPL-2.0;
license files alongside) and the SITL harvests in
`src/propwash/fixtures/betaflight-sitl/`, which are output of Betaflight firmware
(GPL-3.0). The Docker image adds `blackbox_decode`, compiled from
betaflight/blackbox-tools (GPL-3.0).

Everything else is fetched from upstream by `propwash setup` and stays on your
machine; every indexed result keeps its source URL, so answers cite and link. As
the upstream repositories state their licenses: Betaflight firmware, board configs
and presets, iNav, ArduPilot, ExpressLRS (firmware and docs), Bluejay and AM32 are
GPL-3.0; EdgeTX firmware, whose release notes are indexed, is GPL-2.0; the ArduPilot
wiki is CC BY-SA 3.0; the EdgeTX user manual is CC BY-SA 4.0 (stated in its README);
the HDZero docs are Apache-2.0. These carry no license file: the Betaflight docs site
(`betaflight/betaflight.com`, whose README shows a GPL-3.0 badge), the Betaflight and
iNav wikis, ExpressLRS's board targets, the EdgeTX user manual, and ArduPilot's
parameter and log-message metadata from autotest.ardupilot.org. propwash is not
affiliated with any of these projects.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Security issues: [SECURITY.md](SECURITY.md).
