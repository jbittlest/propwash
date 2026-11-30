"""Tool registry for the web agent: Anthropic tool definitions plus safe executors.

The MCP server (propwash.server) runs on the pilot's own machine; these tools run on a
shared server for whoever is chatting, with arguments chosen by a model that may have just
read an arbitrary web page. So, unlike the MCP tools:

- No tool takes a filesystem path. Files are uploads referenced by file_id and resolved
  inside DATA/uploads/<file_id>/ only. The USB tools are absent: the browser reads the FC.
- Every argument that reaches a path or a subprocess is validated here. A firmware version
  becomes a directory name in knowledge._source_dir (so '4.5/../../..' would escape the
  source tree), and a grep pattern is a git argument (so '-O<cmd>' would run a pager).
- Results are capped when they are created. History is append-only and resent on every
  request, so an oversized result can't be trimmed later.
- Log analyzers run in a child process that is killed at the timeout (run_isolated): they
  parse untrusted files, and a worker thread can't be stopped once it has started.

Input schemas are spelled out here, so the tool list is byte-identical on every request (it
is part of the cached prompt prefix).
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import inspect
import json
import logging
import mmap
import os
import re
import secrets
import shutil
import signal
import sqlite3
import sys
import time
import unicodedata
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .. import knowledge, paths
from ..build import covers_all_firmwares
from ..fetch import REPOS
from .config import Settings

log = logging.getLogger("propwash.web")

MAX_TOOL_RESULT_CHARS = 40_000
KNOWLEDGE_TIMEOUT_S = 20.0
ANALYZER_TIMEOUT_S = 120.0
LIST_LOGS_TIMEOUT_S = 30.0
MAX_PATTERN_CHARS = 200
MAX_CLI_BYTES = 2_000_000
# Analyzers hold a whole decoded log in memory; one at a time keeps a small instance alive.
# Others queue, and the wait counts toward their timeout. Listing an upload's logs (a decoder
# pass per log) has its own small allowance, so an upload doesn't wait behind an analysis.
ANALYZER_CONCURRENCY = 1
LIST_LOGS_CONCURRENCY = 2
# Every log in a blackbox file costs a decoder run when the file is listed or analyzed, and a
# "log" is just a 60-byte header line, so a file of repeated headers would be hours of work.
# Real files hold one log per arm: dozens at most.
MAX_BLACKBOX_LOGS = 256
# The upload store's file-count ceiling (the byte ceiling is PROPWASH_UPLOAD_QUOTA_MB).
MAX_UPLOADS = 5000

FILE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
PLOT_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+\.png$")
UPLOAD_META = ".meta.json"
FIRMWARES = ("betaflight", "inav", "ardupilot")
FW_LABEL = {"betaflight": "Betaflight", "inav": "iNav", "ardupilot": "ArduPilot"}
VERSION_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$"
PATH_PATTERN = r"^[A-Za-z0-9_][A-Za-z0-9_./+-]{0,299}$"

SERVER_TOOLS: tuple[dict[str, Any], ...] = (
    {"type": "web_search_20260209", "name": "web_search", "max_uses": 5},
    {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 3},
)
_REPOS = {r.key: r for r in REPOS}


class ToolInputError(ValueError):
    """Bad arguments or a missing file: goes back to the model as an is_error tool_result."""


class TooManyLogs(ToolInputError):
    """A blackbox file with more than MAX_BLACKBOX_LOGS logs."""


class IsolatedError(RuntimeError):
    """The function raised in the run_isolated child; the message is its 'Type: message'."""


@dataclass
class Outcome:
    data: Any
    summary: str
    sources: list[dict[str, str]] = field(default_factory=list)
    plots: list[str] = field(default_factory=list)
    error: bool = False


@dataclass
class ToolResult:
    """What the agent needs from one tool call: the capped JSON for the model, the UI line,
    plot URLs, and citable sources for the `source` SSE event."""
    content: str
    summary: str
    plots: list[str] = field(default_factory=list)
    sources: list[dict[str, str]] = field(default_factory=list)
    is_error: bool = False


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    schema: dict[str, Any]
    run: Callable[[dict[str, Any]], Outcome] | Callable[[dict[str, Any]], Awaitable[Outcome]]  # sync: in a thread
    timeout: float = KNOWLEDGE_TIMEOUT_S
    needs_index: bool = True

    def definition(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "input_schema": self.schema}


# ------------------------------------------------------------------ uploads

@dataclass(frozen=True)
class Upload:
    file_id: str
    name: str
    size: int
    kind: str
    created: float
    dir: Path
    logs: list[dict[str, Any]] | None = None

    @property
    def path(self) -> Path:
        return self.dir / self.name

    @property
    def plots_dir(self) -> Path:
        return self.dir / "plots"

    def public(self) -> dict[str, Any]:
        out: dict[str, Any] = {"file_id": self.file_id, "name": self.name, "size": self.size, "kind": self.kind}
        if self.logs is not None:
            out["logs"] = self.logs
        return out


def is_file_id(value: object) -> bool:
    # fullmatch: with re.match, `$` also matches before a trailing newline
    return isinstance(value, str) and bool(FILE_ID_RE.fullmatch(value))


def sanitize_name(raw: str | None, fallback: str = "upload") -> str:
    """A safe single path component: the last segment of the client's name, ASCII
    letters/digits/._- only, no leading or trailing '.', '_' or '-', at most 100 characters
    (extension kept). Idempotent, because Uploads.get re-checks stored names with it."""
    base = re.split(r"[\\/]", raw or "")[-1]
    base = unicodedata.normalize("NFKD", base).encode("ascii", "ignore").decode()
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._-")
    if len(base) > 100:
        stem, dot, ext = base.rpartition(".")
        base = (stem[:90].rstrip("._-") + dot + ext) if dot and 0 < len(ext) <= 9 else base[:100].rstrip("._-")
    base = base or fallback
    return base + "_" if base == "plots" else base


_CLI_RE = re.compile(rb"^(?:# version|# diff|# dump|diff(?: all)?\s*$|dump(?: all)?\s*$|set \w+\s*=|"
                     rb"feature -?\w+\s*$|serial \d+ \d+)", re.MULTILINE)
_AP_TEXT_RE = re.compile(rb"^FMT, *\d+, *\d+, *\w+,", re.MULTILINE)


def sniff_kind(head: bytes) -> str:
    """Kind from content, not the name: blackbox 'H Product:' header, ArduPilot DataFlash
    magic (or a text DataFlash log's FMT lines), or Betaflight/iNav CLI text."""
    if b"H Product:" in head:
        return "blackbox"
    if head[:2] == b"\xa3\x95" or _AP_TEXT_RE.search(head[:65536]):
        return "ardupilot"
    if b"\x00" not in head[:65536] and _CLI_RE.search(head[:262144]):
        return "cli"
    return "unknown"


class Uploads:
    """DATA/uploads/<file_id>/<sanitized-name>, plus .meta.json and plots/ beside it."""

    def __init__(self, root: Path):
        self.root = root

    def dir_for(self, file_id: str) -> Path:
        if not is_file_id(file_id):
            raise ToolInputError("file_id must be 32 lowercase hex characters")
        return self.root / file_id

    def reserve(self) -> tuple[str, Path]:
        self.root.mkdir(parents=True, exist_ok=True)
        file_id = secrets.token_hex(16)
        d = self.root / file_id
        d.mkdir(mode=0o700)
        return file_id, d

    def commit(self, file_id: str, name: str, size: int, kind: str,
               logs: list[dict[str, Any]] | None = None) -> Upload:
        d = self.dir_for(file_id)
        up = Upload(file_id, name, size, kind, time.time(), d, logs)
        meta = {"name": name, "size": size, "kind": kind, "created": up.created, "logs": logs}
        (d / UPLOAD_META).write_text(json.dumps(meta))
        return up

    def save_text(self, name: str, text: str, kind: str = "cli") -> Upload:
        file_id, d = self.reserve()
        clean = sanitize_name(name, "cli.txt")
        data = text.encode()
        (d / clean).write_bytes(data)
        return self.commit(file_id, clean, len(data), kind)

    def get(self, file_id: str) -> Upload | None:
        d = self.dir_for(file_id)
        try:
            meta = json.loads((d / UPLOAD_META).read_text())
        except (OSError, ValueError):
            return None
        name = meta.get("name")
        if not isinstance(name, str) or sanitize_name(name) != name or not (d / name).is_file():
            return None
        return Upload(file_id, name, int(meta.get("size") or 0), str(meta.get("kind") or "unknown"),
                      float(meta.get("created") or 0), d, meta.get("logs"))

    def require(self, file_id: str) -> Upload:
        up = self.get(file_id)
        if up is None:
            raise ToolInputError(f"no upload with file_id {file_id} (uploads expire; ask the pilot to attach it again)")
        return up

    def plot_file(self, file_id: str, name: str) -> Path | None:
        if not is_file_id(file_id) or not PLOT_NAME_RE.fullmatch(name):
            return None
        plots = (self.root / file_id / "plots").resolve()
        p = (plots / name).resolve()
        return p if p.parent == plots and p.is_file() else None

    def plot_url(self, up: Upload, p: str | Path) -> str | None:
        p = Path(p)
        if p.parent.resolve() != up.plots_dir.resolve() or not PLOT_NAME_RE.fullmatch(p.name):
            return None
        return f"/api/files/{up.file_id}/plots/{p.name}"

    def discard(self, file_id: str) -> None:
        shutil.rmtree(self.dir_for(file_id), ignore_errors=True)

    def _entries(self) -> list[tuple[float, Path]]:
        """(created, dir) of every upload; dirs deleted meanwhile are skipped."""
        out: list[tuple[float, Path]] = []
        if not self.root.is_dir():
            return out
        for d in self.root.iterdir():
            if not is_file_id(d.name):
                continue
            try:
                if not d.is_dir():
                    continue
                try:
                    created = float(json.loads((d / UPLOAD_META).read_text())["created"])
                except (OSError, ValueError, KeyError, TypeError):
                    created = d.stat().st_mtime  # half-written upload: age by mtime
            except OSError:
                continue
            out.append((created, d))
        return out

    def cleanup(self, max_age_s: float, now: float | None = None) -> int:
        """Delete uploads (and their plots) older than max_age_s; returns how many."""
        cutoff = (now or time.time()) - max_age_s
        removed = 0
        for created, d in self._entries():
            if created < cutoff:
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
        return removed

    def enforce_quota(self, max_bytes: int, max_count: int = MAX_UPLOADS, keep: Collection[str] = ()) -> int:
        """Delete the oldest uploads (with their plots) until the store holds at most max_bytes
        in at most max_count uploads; returns how many. `keep` (uploads just made) is spared.
        The TTL alone doesn't bound the disk: anyone can upload for a whole TTL."""
        entries = sorted((created, d.name, _tree_size(d), d) for created, d in self._entries())
        total, count = sum(e[2] for e in entries), len(entries)
        removed = 0
        for _, name, size, d in entries:
            if total <= max_bytes and count <= max_count:
                break
            if name in keep:
                continue
            shutil.rmtree(d, ignore_errors=True)
            total, count, removed = total - size, count - 1, removed + 1
        if removed:
            log.info("upload quota: deleted the %d oldest upload(s)", removed)
        return removed


def _tree_size(d: Path) -> int:
    total = 0
    for root, _, files in os.walk(d):
        for f in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(root, f)).st_size
    return total


# ------------------------------------------------------------------ blackbox preflight

def decoder_ready() -> bool:
    """Whether blackbox_decode is built. The web app never builds it on demand (the analyzer
    would git-clone and compile it inside a request, and killing that half way leaves a
    broken build dir): `propwash setup --blackbox-decoder` builds it, as the Docker image does."""
    from ..tools import blackbox

    return blackbox.DECODER.is_file() and os.access(blackbox.DECODER, os.X_OK)


def blackbox_log_count(path: Path, stop_after: int = MAX_BLACKBOX_LOGS) -> int:
    """How many logs (start headers) a blackbox file holds, counting to stop_after + 1 at most.
    Memory-mapped, so a big file isn't read into memory just to be refused."""
    from ..tools import blackbox

    marker = blackbox._LOG_START
    with open(path, "rb") as f:
        if os.fstat(f.fileno()).st_size == 0:
            return 0
        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            n, pos = 0, mm.find(marker)
            while pos >= 0 and n <= stop_after:
                n += 1
                pos = mm.find(marker, pos + len(marker))
    return n


def too_many_logs(name: str) -> TooManyLogs:
    return TooManyLogs(f"{name} holds more than {MAX_BLACKBOX_LOGS} blackbox logs, which no real flight log "
                       "file does (one log per arm); split it or erase the flash more often")


# ------------------------------------------------------------------ isolated analyzer runs

_CHILD_ENV_DROP = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", re.IGNORECASE)
Runner = Callable[..., Awaitable[Any]]


async def run_isolated(target: str, *args: Any, timeout: float | None = None) -> Any:
    """Call `module:function(*args)` in a child interpreter and return its JSON result.

    asyncio.wait_for over a worker thread only stops waiting: the thread runs on, so a timed
    out analysis of a hostile file would keep a CPU (and the analyzer slot) busy for as long
    as it likes. The child runs in its own process group, and a timeout or cancellation kills
    the group, including any blackbox_decode it started. It gets no secrets from the
    environment, and its stdout carries only the reply (stray prints go to stderr)."""
    env = {k: v for k, v in os.environ.items() if not _CHILD_ENV_DROP.search(k)}
    code = (f"import sys; sys.path.append({str(paths.PACKAGE.parent)!r}); "
            "from propwash.web.tools import _child_main; _child_main()")
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-P", "-c", code, json.dumps({"target": target, "args": args}),
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True, env=env)
    try:
        async with asyncio.timeout(timeout):
            out, _ = await proc.communicate()
    except BaseException:  # timed out, or the request went away
        _kill_group(proc)
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.shield(proc.wait())
        raise
    try:
        reply = json.loads(out)
    except ValueError:
        raise RuntimeError(f"{target} died (exit status {proc.returncode})") from None
    if "error" in reply:
        raise IsolatedError(reply["error"])
    return reply["result"]


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)  # start_new_session: the child's pid is its group id
        else:  # Windows has no process groups
            proc.kill()


def _child_main() -> None:
    """The run_isolated child: one call, one JSON reply ({"result"} or {"error"}) on stdout."""
    req = json.loads(sys.argv[1])
    reply = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)  # what the analyzer or a C library prints must not corrupt the reply
    try:
        module, _, func = req["target"].partition(":")
        result: dict[str, Any] = {"result": getattr(importlib.import_module(module), func)(*req["args"])}
    except Exception as e:  # noqa: BLE001 - reported to the parent, which decides what it means
        result = {"error": f"{type(e).__name__}: {e}"}
    with reply:
        json.dump(result, reply, default=str)


# ------------------------------------------------------------------ index facts

def index_stats(db_path: Path) -> dict[str, Any]:
    """Counts for /api/health and /api/config. Opens the index read-only: knowledge's own
    connection runs CREATE TABLE IF NOT EXISTS, which would leave an empty index behind.
    Ready means what `propwash status` and `setup` mean: settings for every firmware, so a
    half-finished build doesn't open chat on a partial index."""
    out: dict[str, Any] = {"index_ready": False, "settings": 0, "boards": 0, "chunks": 0,
                           "transcripts": False, "firmwares": {}}
    if not db_path.is_file():
        return out
    try:
        con = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            q = lambda sql: con.execute(sql).fetchone()[0]
            out["settings"] = q("SELECT COUNT(*) FROM params")
            out["boards"] = q("SELECT COUNT(*) FROM boards")
            out["chunks"] = q("SELECT COUNT(*) FROM chunks")
            out["transcripts"] = con.execute(
                "SELECT 1 FROM chunks WHERE kind='transcript' LIMIT 1").fetchone() is not None
            fws: dict[str, list[str]] = {}
            for fw, v in con.execute("SELECT DISTINCT firmware, version FROM params"):
                fws.setdefault(fw, []).append(v)
            out["firmwares"] = {fw: sorted(vs, key=knowledge._version_key) for fw, vs in sorted(fws.items())}
        finally:
            con.close()
    except sqlite3.Error:
        return out
    out["index_ready"] = covers_all_firmwares(out["firmwares"])
    return out


# ------------------------------------------------------------------ sources and links

def repo_url(ref: str | None) -> str | None:
    """'betaflight-4.5.5/src/main/cli/settings.c:695' -> the GitHub blob at that tag and line."""
    if not ref:
        return None
    if ref.startswith(("https://", "http://")):
        return ref
    key, _, rest = ref.partition("/")
    repo = _REPOS.get(key)
    m = re.fullmatch(r"(.+?)(?::(\d+))?", rest) if rest else None
    if not repo or not m:
        return None
    return f"https://github.com/{repo.slug}/blob/{repo.ref}/{quote(m[1])}" + (f"#L{m[2]}" if m[2] else "")


def _tree_url(firmware: str, version: str | None) -> tuple[str, str]:
    """(blob base URL, resolved version) for a firmware source tree, as knowledge resolves it."""
    key, v = knowledge._source_dir(firmware, version)
    repo = _REPOS.get(key)
    return (f"https://github.com/{repo.slug}/blob/{repo.ref}/" if repo else ""), v


def _source(title: str, url: str | None, kind: str) -> list[dict[str, str]]:
    return [{"title": title, "url": url, "kind": kind}] if url and url.startswith(("https://", "http://")) else []


def _chunk_sources(rows: list[dict[str, Any]]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for r in rows:
        title = r.get("title") or r.get("url") or ""
        section = r.get("section")
        if section and section != title and not title.endswith(section):
            title = f"{title} - {section.split(' > ')[-1]}"
        out += _source(title, r.get("url"), r.get("kind") or "doc")
    return out


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}{'es' if word.endswith(('ch', 's')) else 's'}"


# ------------------------------------------------------------------ input validation

def validate(schema: dict[str, Any], args: Any) -> dict[str, Any]:
    """Check tool input against its (flat) schema: required keys, types, enums, patterns,
    lengths, bounds; unknown keys are rejected so a misspelt argument isn't silently dropped.
    Integers above `maximum` are clamped (a too-large limit isn't worth a round trip)."""
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ToolInputError("tool input must be a JSON object")
    props: dict[str, dict[str, Any]] = schema.get("properties", {})
    required = set(schema.get("required", ()))
    if unknown := sorted(set(args) - set(props)):
        raise ToolInputError(f"unknown argument(s): {', '.join(unknown)}")
    out: dict[str, Any] = {}
    for key, spec in props.items():
        v = args.get(key)
        if isinstance(v, str) and spec.get("type") == "string":
            v = v.strip() or None
        if v is None:
            if key in required:
                raise ToolInputError(f"missing required argument: {key}")
            if "default" in spec:
                out[key] = spec["default"]
            continue
        if spec.get("type") == "string":
            if not isinstance(v, str):
                raise ToolInputError(f"{key} must be a string")
            if len(v) > spec.get("maxLength", 20_000) or "\x00" in v:
                raise ToolInputError(f"{key} is too long (max {spec.get('maxLength', 20_000)} characters)")
            if "enum" in spec and v not in spec["enum"]:
                raise ToolInputError(f"{key} must be one of: {', '.join(spec['enum'])}")
            if "pattern" in spec and not re.search(spec["pattern"], v):
                raise ToolInputError(f"{key} has an invalid format: {v[:80]!r}")
        elif spec.get("type") == "integer":
            if isinstance(v, float) and v.is_integer() or isinstance(v, str) and re.fullmatch(r"-?\d{1,9}", v.strip()):
                v = int(v)
            if isinstance(v, bool) or not isinstance(v, int):
                raise ToolInputError(f"{key} must be an integer")
            if "minimum" in spec and v < spec["minimum"]:
                raise ToolInputError(f"{key} must be at least {spec['minimum']}")
            v = min(v, spec.get("maximum", v))
        out[key] = v
    return out


def _safe_version(v: str | None) -> str | None:
    if v is not None and (".." in v or not re.fullmatch(VERSION_PATTERN, v)):
        raise ToolInputError(f"not a firmware version: {v[:40]!r}")
    return v


def _safe_path(p: str | None) -> str | None:
    if p is not None and (not re.fullmatch(PATH_PATTERN, p) or ".." in p.split("/")):
        raise ToolInputError("path must be relative to the firmware tree (as firmware_grep prints it), without '..'")
    return p


# ------------------------------------------------------------------ schemas

def _str(desc: str, **kw: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **kw}


def _int(desc: str, default: int | None = None, minimum: int = 1, maximum: int | None = None) -> dict[str, Any]:
    s: dict[str, Any] = {"type": "integer", "description": desc, "minimum": minimum}
    if maximum is not None:
        s["maximum"] = maximum
    if default is not None:
        s["default"] = default
    return s


def _obj(props: dict[str, Any], required: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}


FIRMWARE = _str("betaflight, inav or ardupilot", enum=list(FIRMWARES))
VERSION = _str("Firmware version, e.g. '4.5', '2025.12', '9', '4.7'", pattern=VERSION_PATTERN)
VEHICLE = _str("ArduPilot vehicle", enum=["Copter", "Plane", "Rover"])
FILE_ID = _str("file_id of an attachment (32 hex characters)", pattern=FILE_ID_RE.pattern)
SINCE = _str("Only results dated on or after YYYY-MM-DD", pattern=r"^\d{4}-\d{2}-\d{2}$")
DOC_FIRMWARES = ["betaflight", "inav", "ardupilot", "elrs", "edgetx", "hdzero", "bluejay", "am32"]


# The knowledge tools' descriptions are the MCP server's docstrings (propwash/server.py),
# carried over as text: importing that module builds an MCPServer, which installs a Rich log
# handler on the root logger. The file tools are described for file_ids instead of paths.
DESCRIPTIONS = {
    "setting": "Exact lookup of a firmware setting/parameter: default, range or allowed values, scope (master "
               "/ PID profile / rate profile), compile-time condition, description, source, and how it changed "
               "across versions. `version` accepts '4.5', '2025.12', '9', '4.7'. `vehicle` is for ArduPilot: "
               "Copter, Plane or Rover. Returns did_you_mean on a miss.",
    "find_settings": "Find settings by concept when you don't know the exact name, e.g. 'throttle boost', 'rth "
                     "altitude', 'harmonic notch', 'arming angle'. Searches names and descriptions.",
    "version_changes": "What changed between two firmware versions: settings added, removed (with likely "
                       "renames) and defaults/ranges changed. Optional substring filter, e.g. 'dterm' or 'rpm'.",
    "search_docs": "Full-text search of official documentation: Betaflight docs + wiki, iNav docs + wiki, "
                   "ArduPilot wiki, ExpressLRS, EdgeTX, HDZero, Bluejay/AM32, release notes for all of them, "
                   "ArduPilot log-message definitions and board READMEs. firmware: betaflight, inav, ardupilot, "
                   "elrs, edgetx, hdzero, bluejay, am32. since: 'YYYY-MM-DD' (release notes).",
    "search_presets": "Search Betaflight presets: published tunes, filter setups, rates and factory BNF "
                      "configurations (with their CLI). version: '4.3', '4.4', '4.5', '2025.12'...",
    "search_bardwell": "Search Joshua Bardwell's YouTube videos and livestreams. Returns the video title, upload "
                       "date, a short excerpt and a link to the exact timestamp. since: 'YYYY-MM-DD' to prefer "
                       "advice that matches current firmware. Paraphrase; don't quote at length.",
    "board": "Look up a flight controller / receiver / ESC target from the firmware's own board definitions: "
             "MCU, gyro(s), baro, OSD chip, flash/SD, UART pins or SERIALn mapping, and defaults like "
             "vbat/current scale. Fuzzy: 'speedybee f405 v4', 'matek h743', 'cube orange'.",
    "firmware_grep": "Grep the firmware source (extended regex) to see what the code really does. Betaflight/iNav "
                     "trees are src/main at each release tag; ArduPilot is master (libraries/, ArduCopter/, "
                     "ArduPlane/, Rover/, hwdef). path narrows it, e.g. 'src/main/flight'.",
    "firmware_read": "Read lines from a firmware source file (paths as returned by firmware_grep).",
    "knowledge_status": "What propwash currently knows: settings per firmware/version (and how many have "
                        "defaults), document chunks per source, and boards per firmware.",
    "analyze_cli_dump": "Analyze a Betaflight or iNav `diff all` / `dump`. Pass the file_id of an attachment (an "
                        "uploaded file or a Web Serial read), or the text itself for a short paste. Validates "
                        "every line against that exact firmware version, reconstructs the effective configuration "
                        "(untouched settings = that version's defaults), decodes ports and modes, and flags "
                        "misconfigurations with evidence. version overrides the version in the header.",
    "analyze_blackbox": "Analyze an uploaded Betaflight blackbox log (.bbl/.bfl/.txt) by file_id: gyro and D-term "
                        "noise spectra (motor noise vs frame resonance vs prop wash), step response per axis, "
                        "motor saturation and imbalance, tracking error, battery sag, crashes and failsafes. "
                        "`diagnosis` comes first: a verdict, ranked issues (critical > problem > minor) with causes "
                        "and fixes, CLI written for that firmware version and checked against its settings table, "
                        "and what looks healthy. Build on it and the measurements; don't contradict them without "
                        "saying why. A file can hold several logs (one per arm): log_index is 1-based and defaults "
                        "to the largest. The pilot sees the plots and the diagnosis card.",
    "analyze_ardupilot_log": "Analyze an uploaded ArduPilot DataFlash log (.bin, or a text .log) by file_id: errors "
                             "and events decoded, vibration and clipping, IMU noise vs harmonic notch config, EKF "
                             "health, GPS, compass interference, power/brownouts, motor saturation and imbalance, "
                             "attitude tracking, loop performance. The pilot sees the plots.",
}


# ------------------------------------------------------------------ the registry

class ToolRegistry:
    def __init__(self, settings: Settings, uploads: Uploads, *, index_ready: Callable[[], bool],
                 transcripts_indexed: bool = False, runner: Runner | None = None):
        """runner: how log analyzers run (default run_isolated, looked up per call)."""
        self.settings = settings
        self.uploads = uploads
        self._index_ready = index_ready
        self._runner = runner
        self._slots: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Semaphore]] = {}
        self.transcripts = settings.enable_transcripts and transcripts_indexed
        dirs = (settings.data, settings.data.resolve(), paths.DATA, paths.DATA.resolve())
        self._scrub = sorted({str(d) for d in dirs if d.is_absolute() and len(d.parts) > 2}, key=len, reverse=True)
        def tool(name: str, schema: dict[str, Any], run: Callable[[dict[str, Any]], Any], **kw: Any) -> Tool:
            return Tool(name, DESCRIPTIONS[name], schema, run, **kw)

        slow = {"timeout": ANALYZER_TIMEOUT_S}
        tools = [
            tool("setting", _obj({
                "name": _str("Exact setting/parameter name, e.g. dyn_notch_count or ATC_RAT_RLL_P", maxLength=100),
                "firmware": FIRMWARE, "version": VERSION, "vehicle": VEHICLE}, ("name",)), self._setting),
            tool("find_settings", _obj({
                "query": _str("What the setting does, in words", maxLength=300),
                "firmware": FIRMWARE, "version": VERSION,
                "limit": _int("Max results", 15, maximum=50)}, ("query",)), self._find_settings),
            tool("version_changes", _obj({
                "firmware": FIRMWARE, "from_version": VERSION, "to_version": VERSION,
                "name_filter": _str("Substring of setting names, e.g. 'dterm' or 'rpm'", maxLength=100),
                "vehicle": VEHICLE}, ("firmware", "from_version", "to_version")), self._version_changes),
            tool("search_docs", _obj({
                "query": _str("Search terms", maxLength=500),
                "firmware": _str("Project to search", enum=DOC_FIRMWARES),
                "kind": _str("Document kind", enum=["doc", "wiki", "release", "logmessage", "board", "any"],
                             default="any"),
                "since": SINCE, "limit": _int("Max results", 8, maximum=20)}, ("query",)), self._search_docs),
            tool("search_presets", _obj({
                "query": _str("Search terms, e.g. 'freestyle 5 inch filters'", maxLength=300),
                "version": VERSION, "limit": _int("Max results", 6, maximum=10)}, ("query",)),
                 self._search_presets),
            tool("board", _obj({
                "query": _str("Board name, fuzzy", maxLength=100),
                "firmware": _str("Firmware whose target definitions to search",
                                 enum=["betaflight", "inav", "ardupilot", "elrs", "am32"]),
                "limit": _int("Max results", 5, maximum=10)}, ("query",)), self._board),
            tool("firmware_grep", _obj({
                "pattern": _str("Extended regex", maxLength=MAX_PATTERN_CHARS),
                "firmware": FIRMWARE, "version": VERSION,
                "path": _str("Subdirectory or file to search, e.g. src/main/flight", pattern=PATH_PATTERN)},
                ("pattern", "firmware")), self._firmware_grep, needs_index=False),
            tool("firmware_read", _obj({
                "firmware": FIRMWARE,
                "path": _str("File path as firmware_grep prints it", pattern=PATH_PATTERN),
                "start": _int("First line", 1), "end": _int("Last line (at most 400 lines are returned)"),
                "version": VERSION}, ("firmware", "path")), self._firmware_read, needs_index=False),
            tool("analyze_cli_dump", _obj({
                "file_id": FILE_ID, "text": _str("CLI output, when there is no file_id", maxLength=MAX_CLI_BYTES),
                "version": VERSION}), self._analyze_cli_dump, **slow),
            tool("analyze_blackbox", _obj({
                "file_id": FILE_ID, "log_index": _int("1-based log number within the file")}, ("file_id",)),
                 self._analyze_blackbox, needs_index=False, **slow),
            tool("analyze_ardupilot_log", _obj({"file_id": FILE_ID}, ("file_id",)), self._analyze_ardupilot_log,
                 needs_index=False, **slow),
            tool("knowledge_status", _obj({}), self._knowledge_status),
        ]
        if self.transcripts:
            tools.append(tool("search_bardwell", _obj({
                "query": _str("Search terms", maxLength=300), "since": SINCE,
                "kind": _str("Videos, livestreams or both", enum=["any", "video", "stream"], default="any"),
                "limit": _int("Max results", 8, maximum=20)}, ("query",)), self._search_bardwell))
        self.tools: dict[str, Tool] = {t.name: t for t in sorted(tools, key=lambda t: t.name)}
        server_tools = [dict(t) for t in SERVER_TOOLS] if settings.web_search else []
        self._definitions = [t.definition() for t in self.tools.values()] + server_tools

    def definitions(self) -> list[dict[str, Any]]:
        """Client tools sorted by name, then the server tools. Same list (and bytes) every call."""
        return self._definitions

    # ---------------------------------------------------------------- execution

    async def execute(self, name: str, args: Any) -> ToolResult:
        o = await self.run(name, args)
        return ToolResult(content=self._serialize(o.data), summary=o.summary, plots=o.plots,
                          sources=o.sources, is_error=o.error)

    async def run(self, name: str, args: Any) -> Outcome:
        """Validate, run with a timeout, and never raise: failures come back as an error
        Outcome the model can read and recover from. Sync tools run in a worker thread; the
        log analyzers are async and do their work in a killable child (run_isolated), so the
        timeout really stops them."""
        tool = self.tools.get(name)
        if tool is None:
            return _fail(f"unknown tool {name!r}", f"{name}: unknown tool")
        try:
            clean = validate(tool.schema, args)
            if tool.needs_index and not self._index_ready():
                raise ToolInputError("the knowledge index isn't built on this server yet (`propwash setup`)")
        except ToolInputError as e:
            return _fail(str(e), f"{name}: {e}")
        try:
            work = tool.run(clean) if inspect.iscoroutinefunction(tool.run) else asyncio.to_thread(tool.run, clean)
            return await asyncio.wait_for(work, tool.timeout)
        except TimeoutError:
            return _fail(f"{name} timed out after {tool.timeout:.0f} s", f"{name}: timed out")
        except ToolInputError as e:
            return _fail(str(e), f"{name}: {e}")
        except Exception as e:  # one broken tool must not end the turn; the model sees the error
            log.warning("tool %s failed: %s", name, e, exc_info=True)
            msg = self.scrub(f"{type(e).__name__}: {e}")
            return _fail(msg, f"{name}: failed")

    def _slot(self, name: str, size: int) -> asyncio.Semaphore:
        """A semaphore of the running event loop (the server has one; tests make several)."""
        loop = asyncio.get_running_loop()
        held = self._slots.get(name)
        if held is None or held[0] is not loop:
            held = self._slots[name] = (loop, asyncio.Semaphore(size))
        return held[1]

    async def _isolated(self, slot: str, size: int, target: str, *args: Any) -> Any:
        """Run target in a child process once a slot is free (the caller's timeout covers the wait)."""
        async with self._slot(slot, size):
            return await (self._runner or run_isolated)(target, *args)

    async def blackbox_logs(self, path: Path) -> list[dict[str, Any]]:
        """The log list of a blackbox upload: with durations from blackbox_decode when it is
        built and answers within LIST_LOGS_TIMEOUT_S, else from the headers alone. Raises
        TooManyLogs for a file no real flight produces."""
        n = await asyncio.to_thread(blackbox_log_count, path)
        if n > MAX_BLACKBOX_LOGS:
            raise too_many_logs(path.name)
        if n and decoder_ready():
            try:
                return await asyncio.wait_for(self._isolated("list_logs", LIST_LOGS_CONCURRENCY,
                                                             "propwash.tools.blackbox:list_logs", str(path)),
                                              LIST_LOGS_TIMEOUT_S)
            except Exception as e:  # noqa: BLE001 - slow or failing decoder: the headers still list the logs
                log.info("list_logs fell back to headers: %s", type(e).__name__)
        return await asyncio.to_thread(blackbox_log_list, path)

    def scrub(self, obj: Any) -> Any:
        """Server paths don't belong in model context or the browser (strings, recursively)."""
        return _replace_strings(obj, *((p, "<data>") for p in self._scrub))

    def _serialize(self, data: Any) -> str:
        return cap(json.dumps(self.scrub(data), ensure_ascii=False, separators=(",", ":"), default=str))

    # ---------------------------------------------------------------- knowledge tools

    def _setting(self, a: dict[str, Any]) -> Outcome:
        r = knowledge.lookup_setting(a["name"], a.get("firmware"), _safe_version(a.get("version")),
                                     a.get("vehicle"))
        if r.get("not_found"):
            dym = r.get("did_you_mean") or []
            return Outcome(r, f"{a['name']}: not found" + (f" (did you mean {', '.join(dym[:3])}?)" if dym else ""))
        sources: list[dict[str, str]] = []
        for res in r["results"]:
            for d in res.get("details", []):
                if (url := repo_url(d.get("source"))) and url != d.get("source"):
                    d["source_url"] = url
            d0 = res["details"][0]
            ref = d0.get("source", "")
            title = (f"{FW_LABEL.get(res['firmware'], res['firmware'])} parameter {d0['name']}"
                     if ref.startswith("http") else f"{ref.split('/', 1)[-1]} ({res['firmware']} {d0['version']})")
            sources += _source(title, d0.get("source_url") or repo_url(ref), "doc" if ref.startswith("http") else "source")
        first = r["results"][0]
        d = first["details"][0]
        label = f"{FW_LABEL.get(first['firmware'], first['firmware'])} {d['version']}"
        if d.get("vehicle"):
            label += f" {d['vehicle']}"
        rng = knowledge._range(d)
        summary = (f"{label}: {d['name']} = {d['default_value']}" if d.get("default_value") is not None
                   else f"{label}: {d['name']} (no default in metadata)")
        if rng:
            summary += f" ({rng if len(rng) <= 60 else rng[:57] + '...'})"
        if len(r["results"]) > 1:
            summary += f" (+{len(r['results']) - 1} more firmware)"
        return Outcome(r, summary, sources)

    def _find_settings(self, a: dict[str, Any]) -> Outcome:
        rows = knowledge.search_settings(a["query"], a.get("firmware"), _safe_version(a.get("version")), a["limit"])
        return Outcome(rows, f"{_plural(len(rows), 'setting')} matching '{a['query']}'")

    def _version_changes(self, a: dict[str, Any]) -> Outcome:
        fw = a["firmware"]
        vehicle = a.get("vehicle") or ("Copter" if fw == "ardupilot" else "")
        r = knowledge.compare_versions(fw, _safe_version(a["from_version"]), _safe_version(a["to_version"]),
                                       a.get("name_filter"), vehicle)
        n = (len(r["added"]), len(r["removed"]), len(r["changed"]))
        if not any(n):
            r["note"] = "No differences found. If you expected some, check both versions exist (knowledge_status)."
        return Outcome(r, f"{FW_LABEL[fw]} {r['from']} -> {r['to']}: {n[0]} added, {n[1]} removed, {n[2]} changed")

    def _search_docs(self, a: dict[str, Any]) -> Outcome:
        kinds = None if a["kind"] == "any" else [a["kind"]]
        rows = knowledge.search_chunks(a["query"], kinds=kinds, firmware=a.get("firmware"), since=a.get("since"),
                                       limit=a["limit"], exclude_kinds=None if kinds else ["transcript", "preset"])
        return Outcome(rows, f"{_plural(len(rows), 'doc result')}", _chunk_sources(rows))

    def _search_presets(self, a: dict[str, Any]) -> Outcome:
        v = _safe_version(a.get("version"))
        rows = knowledge.search_chunks(a["query"] + (f" {v}" if v else ""), kinds=["preset"], limit=a["limit"],
                                       excerpt_chars=3000)
        return Outcome(rows, _plural(len(rows), "preset"), _chunk_sources(rows))

    def _search_bardwell(self, a: dict[str, Any]) -> Outcome:
        rows = knowledge.search_chunks(a["query"], kinds=["transcript"], since=a.get("since"), limit=a["limit"] * 2)
        if a["kind"] != "any":
            rows = [r for r in rows if r.get("version") == a["kind"]]
        rows = rows[:a["limit"]]
        return Outcome(rows, _plural(len(rows), "video moment"), _chunk_sources(rows))

    def _board(self, a: dict[str, Any]) -> Outcome:
        rows = knowledge.find_board(a["query"], a.get("firmware"), a["limit"])
        for r in rows:
            if url := repo_url(r.get("source")):
                r["source_url"] = url
        if not rows:
            return Outcome(rows, "no matching boards")
        top = rows[0]
        return Outcome(rows, f"{_plural(len(rows), 'board')}, best match {top['name']} ({top['firmware']})",
                       _source(f"{top['name']} target ({top['firmware']})", top.get("source_url"), "source"))

    def _firmware_grep(self, a: dict[str, Any]) -> Outcome:
        pattern = a["pattern"]
        if "\n" in pattern:
            raise ToolInputError("pattern must be a single line")
        if pattern.startswith("-"):
            pattern = "[-]" + pattern[1:]  # same regex, but git can't read it as an option
        fw, version = a["firmware"], _safe_version(a.get("version"))
        r = knowledge.grep_source(pattern, fw, version, _safe_path(a.get("path")))
        if "error" in r:
            return Outcome(r, f"grep failed: {r['error'][:80]}", error=True)
        base, v = _tree_url(fw, version)
        if base:
            r["link"] = base + "{path}#L{line}"
        return Outcome(r, f"{_plural(r['total_matches'], 'match')} in {FW_LABEL[fw]} {v}"
                          + (" (truncated)" if r.get("truncated") else ""))

    def _firmware_read(self, a: dict[str, Any]) -> Outcome:
        fw, version, path = a["firmware"], _safe_version(a.get("version")), _safe_path(a["path"])
        r = knowledge.read_source(fw, path, a["start"], a.get("end"), version)
        if "error" in r:
            return Outcome(r, f"{path}: not found", error=True)
        base, v = _tree_url(fw, version)
        lo, _, hi = r["lines"].partition("-")
        url = f"{base}{quote(path)}#L{lo}-L{hi}" if base else None
        if url:
            r["url"] = url
        return Outcome(r, f"{FW_LABEL[fw]} {v} {path}:{r['lines']}",
                       _source(f"{path}:{r['lines']} ({fw} {v})", url, "source"))

    def _knowledge_status(self, a: dict[str, Any]) -> Outcome:
        s = knowledge.status()
        if not self.transcripts:
            s.pop("transcripts", None)
            s["chunks"] = [c for c in s["chunks"] if c["kind"] != "transcript"]
        n_set = sum(r["count"] for r in s["settings"])
        n_chunks = sum(c["count"] for c in s["chunks"])
        return Outcome(s, f"index: {n_set} settings, {n_chunks} doc chunks, {sum(s['boards'].values())} boards")

    # ---------------------------------------------------------------- analyzers

    def _analyze_cli_dump(self, a: dict[str, Any]) -> Outcome:
        from ..tools import cli_dump

        if bool(a.get("file_id")) == bool(a.get("text")):
            raise ToolInputError("pass exactly one of file_id or text")
        text, up = a.get("text"), None
        if a.get("file_id"):
            up = self.uploads.require(a["file_id"])
            if up.kind in ("blackbox", "ardupilot"):
                raise ToolInputError(f"{up.name} is a {up.kind} log, not CLI text; use the "
                                     f"{'analyze_blackbox' if up.kind == 'blackbox' else 'analyze_ardupilot_log'} tool")
            with open(up.path, "rb") as f:
                text = f.read(MAX_CLI_BYTES).decode("utf-8", errors="replace")
        r = cli_dump.analyze(text or "", _safe_version(a.get("version")))
        if "error" in r:
            return Outcome(r, f"CLI: {r['error'][:80]}", error=True)
        if up:
            r = {"file": up.name, **r}
        sev = [f["severity"] for f in r["findings"]]
        summary = (f"CLI {r['dump_type']}: {FW_LABEL.get(r['firmware'], r['firmware'])} "
                   f"{r['declared_version'] or r['validated_against']}, {_plural(len(sev), 'finding')}"
                   + _severity_note(sev, ("error", "warn")))
        return Outcome(_front(r, ("file", "firmware", "declared_version", "validated_against", "findings")), summary)

    async def _analyze_blackbox(self, a: dict[str, Any]) -> Outcome:
        up = self._log_upload(a["file_id"], "blackbox")
        n = await asyncio.to_thread(blackbox_log_count, up.path)
        if n > MAX_BLACKBOX_LOGS:
            raise too_many_logs(up.name)
        if not n:
            raise ToolInputError(f"{up.name} contains no Betaflight/iNav blackbox log header")
        if not decoder_ready():
            raise ToolInputError("blackbox_decode isn't built on this server, so blackbox logs can't be decoded "
                                 "(the operator can build it with `propwash setup --blackbox-decoder`)")
        r = await self._isolated("analyzer", ANALYZER_CONCURRENCY, "propwash.tools.blackbox:analyze_blackbox",
                                 str(up.path), a.get("log_index"), str(up.plots_dir))
        r = self._localize(r, up)
        if "error" in r:
            return Outcome(r, f"Blackbox: {r['error'][:80]}", error=True)
        verdict = (r.get("diagnosis") or {}).get("verdict") or {}
        n = len((r.get("diagnosis") or {}).get("issues") or [])
        summary = (f"Blackbox log {r.get('log_index')}: {verdict['title']} ({_plural(n, 'issue')})"
                   if verdict.get("title") else f"Blackbox log {r.get('log_index')}: "
                   + _plural(len(r.get("findings", [])), "finding"))
        return Outcome(_front(r, ("diagnosis", "file", "log_index", "logs_in_file", "findings", "plots")),
                       summary, plots=r.get("plots") or [])

    async def _analyze_ardupilot_log(self, a: dict[str, Any]) -> Outcome:
        up = self._log_upload(a["file_id"], "ardupilot")
        try:
            r = await self._isolated("analyzer", ANALYZER_CONCURRENCY, "propwash.tools.aplog:analyze_ardupilot_log",
                                     str(up.path), str(up.plots_dir))
        except IsolatedError as e:  # pymavlink raises assorted errors on files it can't parse
            r = {"error": f"could not read {up.name} as an ArduPilot DataFlash log: {e}"}
        r = self._localize(r, up)
        if "error" in r and "findings" not in r:
            return Outcome(r, f"ArduPilot log: {str(r['error'])[:80]}", error=True)
        plots = r.get("plots") if isinstance(r.get("plots"), list) else []
        sev = [f["severity"] for f in r.get("findings", [])]
        summary = (f"ArduPilot log: {_plural(len(sev), 'finding')}" + _severity_note(sev, ("critical", "warning")))
        return Outcome(_front(r, ("file", "headline", "findings", "plots")), summary, plots=plots)

    def _log_upload(self, file_id: str, kind: str) -> Upload:
        up = self.uploads.require(file_id)
        if up.kind not in (kind, "unknown"):
            other = {"blackbox": "analyze_blackbox", "ardupilot": "analyze_ardupilot_log",
                     "cli": "analyze_cli_dump"}.get(up.kind, "another tool")
            raise ToolInputError(f"{up.name} looks like {up.kind}, not a {kind} log; use {other}")
        return up

    def _localize(self, r: dict[str, Any], up: Upload) -> dict[str, Any]:
        """Analyzer output mentions absolute paths: show the upload's name, and plots as URLs."""
        if isinstance(r.get("plots"), list):
            r["plots"] = [u for p in r["plots"] if (u := self.uploads.plot_url(up, p))]
        if "file" in r:
            r["file"] = up.name
        return _replace_strings(r, (str(up.dir) + "/", ""), (str(up.dir.resolve()) + "/", ""))

    async def analyze(self, *, file_id: str | None = None, text: str | None = None,
                      log_index: int | None = None, version: str | None = None) -> Outcome:
        """/api/analyze: pick the analyzer from the upload's sniffed kind (or CLI for text)."""
        if text is not None:
            return await self.run("analyze_cli_dump", {"text": text, "version": version})
        up = self.uploads.require(file_id or "")
        if up.kind == "blackbox":
            args: dict[str, Any] = {"file_id": up.file_id}
            if log_index is not None:
                args["log_index"] = log_index
            return await self.run("analyze_blackbox", args)
        if up.kind == "ardupilot":
            return await self.run("analyze_ardupilot_log", {"file_id": up.file_id})
        if up.kind == "cli":
            return await self.run("analyze_cli_dump", {"file_id": up.file_id, "version": version})
        raise ToolInputError(f"{up.name} isn't a recognised blackbox log, ArduPilot log or CLI dump")


# ------------------------------------------------------------------ helpers

def blackbox_log_list(path: Path) -> list[dict[str, Any]]:
    """The logs in a blackbox file from their headers alone: no decoder run, so it is instant
    and works where blackbox_decode isn't built. Durations need blackbox.list_logs."""
    from ..tools import blackbox

    raw = path.read_bytes()
    out = []
    for i, (s, e) in enumerate(blackbox._segments(raw), 1):
        h = blackbox._headers(raw, s)
        out.append({"index": i, "size_bytes": e - s, "firmware": h.get("Firmware revision"),
                    "craft": h.get("Craft name") or None})
    return out


def _fail(message: str, summary: str) -> Outcome:
    return Outcome({"error": message}, summary, error=True)


def _severity_note(sev: list[str], levels: tuple[str, str]) -> str:
    parts = [_plural(sev.count(lv), {"warn": "warning"}.get(lv, lv)) for lv in levels if sev.count(lv)]
    return f" ({', '.join(parts)})" if parts else ""


def _front(d: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    """Findings first, so the part a truncation would cut is the detail, not the verdict."""
    return {**{k: d[k] for k in keys if k in d}, **{k: v for k, v in d.items() if k not in keys}}


def _replace_strings(obj: Any, *pairs: tuple[str, str]) -> Any:
    if isinstance(obj, str):
        for old, new in pairs:
            obj = obj.replace(old, new)
        return obj
    if isinstance(obj, dict):
        return {k: _replace_strings(v, *pairs) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_replace_strings(v, *pairs) for v in obj]
    return obj


def cap(text: str, limit: int = MAX_TOOL_RESULT_CHARS) -> str:
    if len(text) <= limit:
        return text
    note = ("\n[truncated: the result was {:,} characters and this is the first {:,}. Narrow the request "
            "(a filter, a smaller limit or line range) to see the rest.]")
    keep = limit - len(note.format(len(text), limit))
    return text[:keep] + note.format(len(text), keep)
