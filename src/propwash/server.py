"""propwash MCP server: FPV/drone expertise grounded in firmware source, docs and logs."""

from __future__ import annotations

import importlib
import time
from pathlib import Path
from typing import Literal

from mcp.server.mcpserver import MCPServer

from . import knowledge
from .ingest import transcripts
from .tools import cli_dump, fc_serial

# The instructions are assembled from fragments, like the web app's prompt (web/prompt.py):
# the Bardwell index is only described when this process may search it, since a model told
# about a tool it doesn't have tends to invent what the tool would have said.
_ABOUT = """\
propwash gives you ground truth for FPV and drone systems: every Betaflight, iNav and
ArduPilot setting per firmware version (names, defaults, ranges, allowed values), the
projects' docs/wikis/release notes, Betaflight presets, flight-controller and receiver
board definitions, the firmware source itself, and analyzers for a pilot's own CLI dump
and flight logs.
"""

_ABOUT_TRANSCRIPTS = """\
This server also has a timestamped index of Joshua Bardwell's videos and livestreams.
"""

_RULES_HEAD = """
How to work:
1. Never state a setting name, default, range or allowed value from memory. Call `setting`
   (or `find_settings` when you only know the concept). Names and defaults change between
   versions (Betaflight 4.4 -> 4.5 -> 2025.12 -> 2026.6, iNav 6 -> 9, ArduPilot 4.6 -> 4.7);
   say which version you checked. ArduPilot metadata carries no defaults: find them with
   `firmware_grep` on AP_GROUPINFO.
2. Get the firmware and version before giving setting-level advice. If the pilot pastes a
   `diff all` or `dump`, run `analyze_cli_dump` first and build on its findings.
3. Diagnose like a senior tuner: mechanical causes first (props, bent shafts, bearings,
   loose stack or frame, soft mounting, wiring, capacitor), then noise/filtering, then PIDs
   and feedforward. Ask for a blackbox log and run `analyze_blackbox` (Betaflight) or
   `analyze_ardupilot_log`. Separate what the data shows from your judgment.
4. Cite. `search_docs` for official documentation and release notes (release notes explain
   why a default changed); `search_presets` for tunes experienced pilots published.
"""

_CHANNEL_SEARCH = "https://www.youtube.com/@JoshuaBardwell/search?query=<topic> (URL-encode the topic, spaces as +)"

_BARDWELL_LINK = f"""\
   You don't have Joshua Bardwell's transcripts, so never claim to know what he said in a
   particular video. When a walkthrough would help, point to his channel search:
   {_CHANNEL_SEARCH}.
"""

_BARDWELL_TRANSCRIPTS = f"""\
   `search_bardwell` finds where Joshua Bardwell explains something. Cite his video title, date
   and the timestamp link, and paraphrase in a sentence or two rather than quoting at length.
   Older videos can be out of date for current firmware: check them against `setting`/docs.
   For topics the index doesn't cover, point to his channel search:
   {_CHANNEL_SEARCH}.
"""

_RULES_TAIL = """\
5. When docs and code disagree, the code wins. Use `firmware_grep` and `firmware_read` to see
   what the firmware actually does, and cite file:line.
6. Hardware questions: `board` returns specs from the firmware's own target definitions
   (MCU, gyro, baro, OSD chip, flash, UART mapping). Commercial BNF/PNP quads aren't all in
   there. Say so and use web search for product pages when needed.
7. Safety and law are part of expertise: props off for any bench or motor test and whenever
   USB and a battery are connected together; LiPo charging/storage/damage; verify failsafe
   before flying; VTX and RF power/frequency limits depend on the country and licence. Don't
   help defeat Remote ID, geofencing or airspace restrictions.
"""


def instructions(with_transcripts: bool) -> str:
    return "".join((
        _ABOUT,
        _ABOUT_TRANSCRIPTS if with_transcripts else "",
        _RULES_HEAD,
        _BARDWELL_TRANSCRIPTS if with_transcripts else _BARDWELL_LINK,
        _RULES_TAIL,
    ))


# Read once, at import: it decides which tools exist. `propwash mcp --env-file` loads the
# file before importing this module, so a value set there counts.
TRANSCRIPTS = transcripts.transcripts_enabled()
INSTRUCTIONS = instructions(TRANSCRIPTS)

mcp = MCPServer(name="propwash", instructions=INSTRUCTIONS)

Firmware = Literal["betaflight", "inav", "ardupilot"]


@mcp.tool()
def setting(name: str, firmware: Firmware | None = None, version: str | None = None,
            vehicle: str | None = None) -> dict:
    """Exact lookup of a firmware setting/parameter: default, range or allowed values,
    scope (master / PID profile / rate profile), compile-time condition, description, source,
    and how it changed across versions. `version` accepts '4.5', '2025.12', '9', '4.7'.
    `vehicle` is for ArduPilot: Copter, Plane or Rover. Returns did_you_mean on a miss."""
    return knowledge.lookup_setting(name, firmware, version, vehicle)


@mcp.tool()
def find_settings(query: str, firmware: Firmware | None = None, version: str | None = None,
                  limit: int = 15) -> list[dict]:
    """Find settings by concept when you don't know the exact name, e.g. 'throttle boost',
    'rth altitude', 'harmonic notch', 'arming angle'. Searches names and descriptions."""
    return knowledge.search_settings(query, firmware, version, limit)


@mcp.tool()
def version_changes(firmware: Firmware, from_version: str, to_version: str,
                    name_filter: str | None = None, vehicle: str = "") -> dict:
    """What changed between two firmware versions: settings added, removed (with likely
    renames) and defaults/ranges changed. Optional substring filter, e.g. 'dterm' or 'rpm'."""
    return knowledge.compare_versions(firmware, from_version, to_version, name_filter, vehicle)


@mcp.tool()
def search_docs(query: str, firmware: str | None = None,
                kind: Literal["doc", "wiki", "release", "logmessage", "board", "any"] = "any",
                since: str | None = None, limit: int = 8) -> list[dict]:
    """Full-text search of official documentation: Betaflight docs + wiki, iNav docs + wiki,
    ArduPilot wiki, ExpressLRS, EdgeTX, HDZero, Bluejay/AM32, release notes for all of them,
    ArduPilot log-message definitions and board READMEs. firmware: betaflight, inav,
    ardupilot, elrs, edgetx, hdzero, bluejay, am32. since: 'YYYY-MM-DD' (release notes)."""
    kinds = None if kind == "any" else [kind]
    return knowledge.search_chunks(query, kinds=kinds, firmware=firmware, since=since, limit=limit,
                                   exclude_kinds=None if kinds else ["transcript", "preset"])


@mcp.tool()
def search_presets(query: str, version: str | None = None, limit: int = 6) -> list[dict]:
    """Search Betaflight presets: published tunes, filter setups, rates and factory BNF
    configurations (with their CLI). version: '4.3', '4.4', '4.5', '2025.12'..."""
    rows = knowledge.search_chunks(query + (f" {version}" if version else ""), kinds=["preset"],
                                   limit=limit, excerpt_chars=3000)
    return rows


_last_refresh = 0.0


def _refresh_transcripts() -> None:
    """A caption fetch can run for hours; fold newly fetched videos in as they land. Never
    touches the store unless PROPWASH_ENABLE_TRANSCRIPTS allowed it."""
    global _last_refresh
    if not TRANSCRIPTS or time.time() - _last_refresh < 600:
        return
    _last_refresh = time.time()
    con = knowledge._con()
    if transcripts.index_channel(con, transcripts.DEFAULT_CHANNEL):
        con.commit()


def search_bardwell(query: str, since: str | None = None, kind: Literal["any", "video", "stream"] = "any",
                    limit: int = 8) -> list[dict]:
    """Search Joshua Bardwell's YouTube videos and livestreams. Returns the video title,
    upload date, a short excerpt and a link to the exact timestamp. since: 'YYYY-MM-DD' to
    prefer advice that matches current firmware. Paraphrase; don't quote at length."""
    _refresh_transcripts()
    rows = knowledge.search_chunks(query, kinds=["transcript"], since=since, limit=limit * 2)
    if kind != "any":
        rows = [r for r in rows if r.get("version") == kind]
    return rows[:limit]


if TRANSCRIPTS:  # a private, opt-in index (ingest/transcripts.py): no tool without the flag
    mcp.tool()(search_bardwell)


@mcp.tool()
def board(query: str, firmware: Literal["betaflight", "inav", "ardupilot", "elrs", "am32"] | None = None,
          limit: int = 5) -> list[dict]:
    """Look up a flight controller / receiver / ESC target from the firmware's own board
    definitions: MCU, gyro(s), baro, OSD chip, flash/SD, UART pins or SERIALn mapping, and
    defaults like vbat/current scale. Fuzzy: 'speedybee f405 v4', 'matek h743', 'cube orange'."""
    return knowledge.find_board(query, firmware, limit)


@mcp.tool()
def firmware_grep(pattern: str, firmware: Firmware, version: str | None = None,
                  path: str | None = None) -> dict:
    """Grep the firmware source (extended regex) to see what the code really does.
    Betaflight/iNav trees are src/main at each release tag; ArduPilot is master (libraries/,
    ArduCopter/, ArduPlane/, Rover/, hwdef). path narrows it, e.g. 'src/main/flight'."""
    return knowledge.grep_source(pattern, firmware, version, path)


@mcp.tool()
def firmware_read(firmware: Firmware, path: str, start: int = 1, end: int | None = None,
                  version: str | None = None) -> dict:
    """Read lines from a firmware source file (paths as returned by firmware_grep)."""
    return knowledge.read_source(firmware, path, start, end, version)


@mcp.tool()
def analyze_cli_dump(text: str | None = None, path: str | None = None,
                     version: str | None = None) -> dict:
    """Analyze a Betaflight or iNav `diff all` / `dump` (paste the text, or give a file path).
    Validates every line against that exact firmware version, reconstructs the effective
    configuration (untouched settings = that version's defaults), decodes ports and modes,
    and flags misconfigurations with evidence."""
    if not text and path:
        text = Path(path).expanduser().read_text(errors="replace")
    if not text:
        return {"error": "Provide the CLI output as text or a path to a file."}
    return cli_dump.analyze(text, version)


def _optional_tool(module: str, func: str):
    try:
        return getattr(importlib.import_module(f"propwash.tools.{module}"), func)
    except (ImportError, AttributeError) as e:
        msg = f"{module} analyzer not installed: {e}"  # `e` is unbound once the except block ends
        return lambda *a, **k: {"error": msg}


@mcp.tool()
def analyze_blackbox(path: str, log_index: int | None = None, plots_dir: str | None = None) -> dict:
    """Analyze a Betaflight blackbox log (.bbl/.bfl): gyro and D-term noise spectra (motor
    noise vs frame resonance vs prop wash), step response per axis, motor saturation and
    imbalance, tracking error, battery sag, crashes and failsafes. `diagnosis` comes first:
    verdict, ranked issues with causes and fixes, and CLI for that firmware version checked
    against its settings table. Multi-log files: pass log_index (see list)."""
    return _optional_tool("blackbox", "analyze_blackbox")(str(Path(path).expanduser()), log_index, plots_dir)


@mcp.tool()
def analyze_ardupilot_log(path: str, plots_dir: str | None = None) -> dict:
    """Analyze an ArduPilot DataFlash log (.bin): errors/events decoded, vibration and
    clipping, IMU noise vs harmonic notch config, EKF health, GPS, compass interference,
    power/brownouts, motor saturation and imbalance, attitude tracking, loop performance."""
    return _optional_tool("aplog", "analyze_ardupilot_log")(str(Path(path).expanduser()), plots_dir)


@mcp.tool()
def list_usb_serial() -> list[dict]:
    """List USB serial devices and which look like flight controllers (STM32/AT32 VCP,
    ArduPilot/Cube/Holybro...)."""
    return fc_serial.list_fc_ports()


@mcp.tool()
def read_flight_controller(port: str | None = None, commands: list[str] | None = None,
                           analyze: bool = True) -> dict:
    """Read a Betaflight/iNav flight controller plugged in over USB (read-only: version, diff
    all, dump, status, get, resource, serial, tasks...; write commands are refused). Defaults
    to `version` + `diff all` and runs analyze_cli_dump on the result. Leaving the CLI reboots
    the FC without saving. Remind the pilot to take props off if a battery is connected.
    Close Betaflight/iNav Configurator first: only one app can hold the port."""
    r = fc_serial.read_cli(port, commands)
    outs = r.get("outputs", {})
    diff = next((v for k, v in outs.items() if k.startswith(("diff", "dump"))), None)
    if analyze and diff:
        r["analysis"] = cli_dump.analyze(outs.get("version", "") + "\n" + diff)
    return r


@mcp.tool()
def read_ardupilot_params(port: str | None = None, baud: int = 115200) -> dict:
    """Fetch the full parameter table from an ArduPilot flight controller over MAVLink/USB
    (read-only). Compare against `setting` metadata to spot non-default or suspicious values."""
    return fc_serial.read_ardupilot_params(port, baud)


@mcp.tool()
def knowledge_status() -> dict:
    """What propwash currently knows: settings per firmware/version (and how many have
    defaults), document chunks per source and boards per firmware."""
    s = knowledge.status()
    if not TRANSCRIPTS:  # as in the web app: a disabled private index isn't reported either
        s.pop("transcripts", None)
        s["chunks"] = [c for c in s["chunks"] if c["kind"] != "transcript"]
    return s


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":
    main()
