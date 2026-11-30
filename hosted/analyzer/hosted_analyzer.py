"""The Python half of the in-browser analyzer: what hosted/analyzer/core.js calls in Pyodide.

src/propwash's analyzer modules run unchanged next to this file. It does what the web server
does around the same functions (propwash.web.tools and the /api/upload and /api/analyze
handlers in propwash.web.app), minus the upload store: a request's file lives in its own dir
under /work for the length of the call, and results name the file the visitor picked, never
a path in this filesystem.

What the browser doesn't have, and how it is stood in for:
- blackbox_decode: blackbox.py calls run_decoder() below on emscripten, which runs the same
  pinned commit compiled to WebAssembly (hosted/decoder/build-wasm.sh) through core.js.
- the knowledge index: only its `params` table is used here (doctor's setting checks,
  cli_dump's settings table). core.js fetches the rows a request needs from the hosted API
  and hands them to load_params(), which writes them into an index at the usual DB_PATH,
  so knowledge/db/doctor read it as they would on a server.
- firmware sources: cli_dump reads mode names and serial function bits from two files of
  the firmware's source tree; core.js fetches them from jsDelivr's GitHub mirror at the
  release tag propwash.fetch.REPOS pins and writes them where cli_dump looks.
- rapidfuzz: Pyodide has no build of it, so its own pure-Python implementation is served
  (RAPIDFUZZ_IMPLEMENTATION=python): same scores, slower, and only used for "did you mean".
- httpx: propwash.fetch imports it for downloaders that never run here, so an empty module
  satisfies the import.

Functions that core.js calls take and return plain strings (JSON), so no Python object
crosses into JavaScript.
"""

from __future__ import annotations

import itertools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import types
import unicodedata
from pathlib import Path
from typing import Any

os.environ.setdefault("PROPWASH_DATA", "/propwash")
os.environ.setdefault("RAPIDFUZZ_IMPLEMENTATION", "python")
sys.modules.setdefault("httpx", types.ModuleType("httpx"))

from propwash import db, fetch, knowledge
from propwash.paths import SOURCES
from propwash.tools import blackbox, cli_dump, doctor

WORK = Path("/work")
# The web server's limits, so a file the hosted site accepts is one the server would too.
SNIFF_BYTES = 1024 * 1024          # web.app.SNIFF_BYTES
MAX_BLACKBOX_LOGS = 256            # web.tools.MAX_BLACKBOX_LOGS
MAX_CLI_BYTES = 2_000_000          # web.tools.MAX_CLI_BYTES
VERSION_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$"  # web.tools.VERSION_PATTERN
_CLI_RE = re.compile(rb"^(?:# version|# diff|# dump|diff(?: all)?\s*$|dump(?: all)?\s*$|set \w+\s*=|"
                     rb"feature -?\w+\s*$|serial \d+ \d+)", re.MULTILINE)
_AP_TEXT_RE = re.compile(rb"^FMT, *\d+, *\d+, *\w+,", re.MULTILINE)
# The firmware source files cli_dump reads (box_names, serial_functions), under src/main/.
_CLI_SOURCES = {"betaflight": ("msp/msp_box.c", "io/serial.h"), "inav": ("fc/fc_msp_box.c", "io/serial.h")}
_PARAM_COLUMNS = ("firmware", "version", "vehicle", "name", "scope", "type", "default_value", "min", "max",
                  "allowed", "units", "description", "condition", "source", "default_source", "extra")

_loaded: set[tuple[str, str]] = set()   # (firmware, version) tables fetched, even if empty
_all_loaded: set[str] = set()           # firmwares with every version fetched
_seq = itertools.count(1)

with db.session():  # an empty index with the full schema, where knowledge and doctor look
    pass


# ------------------------------------------------------------------ the decoder

def run_decoder(cmd: list[str], timeout: float, keep_stdout: bool) -> subprocess.CompletedProcess:
    """blackbox._run_decoder on emscripten: cmd[0] is the (absent) native binary, the last
    argument the log's path in this filesystem. Raises TimeoutExpired as subprocess.run would."""
    from _propwash_js import decode  # registered by core.js
    from pyodide.ffi import to_js

    r = decode(to_js(cmd[1:]), timeout, keep_stdout)
    if r.timedOut:
        raise subprocess.TimeoutExpired(cmd, timeout)
    return subprocess.CompletedProcess(cmd, r.code, r.stdout.to_bytes() if keep_stdout else None,
                                       r.stderr.to_bytes())


# ------------------------------------------------------------------ settings tables

def load_params(firmware: str, version: str, payload: str) -> int:
    """Store one settings table from the API's {"columns": [...], "rows": [[...], ...]}.
    Only rows of the table that was asked for are kept, whatever else a response holds."""
    data = json.loads(payload) if payload else {}
    cols = list(data.get("columns") or [])
    if cols and not ({"firmware", "version", "name"} <= set(cols) <= set(_PARAM_COLUMNS)):
        raise ValueError(f"unexpected params columns from the API: {cols[:20]}")
    rows = [dict(zip(cols, r)) for r in data.get("rows") or []]
    rows = [r for r in rows if r.get("firmware") == firmware and r.get("version") == version]
    with db.session() as con:
        n = db.upsert_params(con, rows)
    knowledge._names.cache_clear()  # suggest_settings' name list
    _loaded.add((firmware, version))
    return n


def loaded_all(firmware: str) -> None:
    _all_loaded.add(firmware)


def _missing(firmware: str, version: str | None) -> list[list[str]]:
    return [[firmware, version]] if version and (firmware, version) not in _loaded else []


def blackbox_needs(path: str, log_index: int | None) -> str:
    """The settings table the doctor will check this log against (doctor.Firmware.table),
    if it isn't loaded yet: {"params": [[firmware, version]]}."""
    try:
        raw, segs, idx = blackbox._pick_segment(path, log_index)
    except (OSError, ValueError):
        return json.dumps({"params": []})  # analyze_blackbox reports it
    fw = blackbox._firmware(blackbox._headers(raw, segs[idx - 1][0]))
    table = doctor.Firmware({"firmware_name": fw["name"], "firmware_version": fw["version"]}).table
    return json.dumps({"params": _missing("betaflight", table)})


def cli_needs(text: str, version: str | None) -> str:
    """What analyze_cli still needs fetched: {"params": [[fw, version]], "all_versions": fw | None,
    "sources": [{"path", "url"}]}. core.js fetches, loads, and asks again until nothing is left.

    The settings table of the version cli_dump will validate against comes first. Every other
    version of that firmware is needed only when the dump has a setting that table lacks
    (suggest_settings searches the names of all versions) or there is no such table (the error
    lists the known versions): the same answers the server gives from its full index."""
    try:
        version = _safe_version(version)
    except ValueError:
        return json.dumps({})
    d = cli_dump.parse(text or "")
    fw = d.firmware or "betaflight"
    declared = version or d.version
    if fw not in _CLI_SOURCES or not declared:
        return json.dumps({})
    tv = knowledge.normalize_version(fw, ".".join(declared.split(".")[:2]))
    out: dict[str, Any] = {"params": _missing(fw, tv), "all_versions": None, "sources": []}
    if not out["params"] and fw not in _all_loaded:
        table = cli_dump._table(fw, tv)
        if not table or any(n not in table for s in d.sets.values() for n in s):
            out["all_versions"] = fw
    key, _ = knowledge._source_dir(fw, tv)
    repo = next((r for r in fetch.REPOS if r.key == key), None)
    if repo is not None:  # an unknown version has no sources on the server either
        for rel in _CLI_SOURCES[fw]:
            dest = SOURCES / key / "src" / "main" / rel
            if not dest.is_file():
                out["sources"].append({"path": str(dest),
                                       "url": f"https://cdn.jsdelivr.net/gh/{repo.slug}@{repo.ref}/src/main/{rel}"})
    return json.dumps(out)


# ------------------------------------------------------------------ requests

def new_upload(name: str) -> str:
    """A fresh dir for one request's file; returns the path core.js writes the bytes to."""
    d = WORK / str(next(_seq))
    d.mkdir(parents=True)
    return str(d / sanitize_name(name, "upload.bin"))


def discard(path: str) -> None:
    """Remove a request's dir (the file, its plots)."""
    d = Path(path).parent
    if d.parent == WORK:
        shutil.rmtree(d, ignore_errors=True)


def sniff(path: str) -> str:
    """/api/upload's view of a file: {"kind", "logs"}, logs listed as the server lists them."""
    with open(path, "rb") as f:
        head = f.read(SNIFF_BYTES)
    kind = sniff_kind(head)
    logs = None
    if kind == "blackbox":
        n = _log_count(path)
        if n > MAX_BLACKBOX_LOGS:
            return json.dumps({"error": _too_many_logs(path), "code": "too_many_logs"})
        logs = blackbox.list_logs(path) if n else _header_logs(path)
    return json.dumps({"kind": kind, "logs": logs})


def analyze_blackbox(path: str, name: str, log_index: int | None, table_error: str | None = None) -> str:
    """analyze_blackbox() as the server runs it, plus where its plots are:
    {"result": {...}, "plots": [[name, path], ...]} or {"error", "code", "logs"?}.
    table_error: why the doctor's settings table couldn't be fetched, noted in the result."""
    n = _log_count(path)
    if n > MAX_BLACKBOX_LOGS:
        return json.dumps({"error": _too_many_logs(path), "code": "too_many_logs"})
    if not n:
        return json.dumps({"error": f"{Path(path).name} contains no Betaflight/iNav blackbox log header",
                           "code": "unsupported_file"})
    plots_dir = Path(path).parent / "plots"
    r = blackbox.analyze_blackbox(path, log_index, str(plots_dir))
    plots = [[Path(p).name, str(p)] for p in r.get("plots") or []]
    r = _localize(r, path, name)
    if "error" in r:
        return _json({"error": r["error"], "code": "analysis_failed",
                      **({"logs": r["logs"]} if r.get("logs") else {})})
    if table_error and isinstance(r.get("notes"), list):
        r["notes"].append(f"The settings table couldn't be loaded ({table_error}), so the suggested CLI "
                          "wasn't checked against this firmware's setting names and ranges.")
    if plots:
        r["plots"] = [p[0] for p in plots]  # core.js swaps in {name, png}
    return _json({"result": r, "plots": plots})


def analyze_cli(text: str, version: str | None) -> str:
    """The server's analyze_cli_dump on pasted text: {"result": {...}} or {"error", "code"}."""
    if len((text or "").encode()) > MAX_CLI_BYTES:
        return json.dumps({"error": f"CLI text is limited to {MAX_CLI_BYTES // 1_000_000} MB.", "code": "too_large"})
    try:
        version = _safe_version(version)
    except ValueError as e:
        return json.dumps({"error": str(e), "code": "invalid_request"})
    r = cli_dump.analyze(text or "", version)
    if "error" in r:
        return _json({"error": r["error"], "code": "analysis_failed"})
    return _json({"result": _front(r, ("file", "firmware", "declared_version", "validated_against", "findings"))})


# ------------------------------------------------------------------ the server's helpers, mirrored

def sniff_kind(head: bytes) -> str:
    """web.tools.sniff_kind: blackbox 'H Product:' header, ArduPilot DataFlash magic (or a text
    DataFlash log's FMT lines), or Betaflight/iNav CLI text."""
    if b"H Product:" in head:
        return "blackbox"
    if head[:2] == b"\xa3\x95" or _AP_TEXT_RE.search(head[:65536]):
        return "ardupilot"
    if b"\x00" not in head[:65536] and _CLI_RE.search(head[:262144]):
        return "cli"
    return "unknown"


def sanitize_name(raw: str | None, fallback: str = "upload") -> str:
    """web.tools.sanitize_name: plot file names derive from it, as on the server."""
    base = re.split(r"[\\/]", raw or "")[-1]
    base = unicodedata.normalize("NFKD", base).encode("ascii", "ignore").decode()
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._-")
    if len(base) > 100:
        stem, dot, ext = base.rpartition(".")
        base = (stem[:90].rstrip("._-") + dot + ext) if dot and 0 < len(ext) <= 9 else base[:100].rstrip("._-")
    base = base or fallback
    return base + "_" if base == "plots" else base


def _safe_version(v: str | None) -> str | None:
    if v is not None and (".." in v or not re.fullmatch(VERSION_PATTERN, v)):
        raise ValueError(f"not a firmware version: {v[:40]!r}")
    return v


def _log_count(path: str, stop_after: int = MAX_BLACKBOX_LOGS) -> int:
    raw = Path(path).read_bytes()
    n, pos = 0, raw.find(blackbox._LOG_START)
    while pos >= 0 and n <= stop_after:
        n += 1
        pos = raw.find(blackbox._LOG_START, pos + len(blackbox._LOG_START))
    return n


def _header_logs(path: str) -> list[dict[str, Any]]:
    """web.tools.blackbox_log_list: the logs from their headers alone."""
    raw = Path(path).read_bytes()
    return [{"index": i, "size_bytes": e - s, "firmware": h.get("Firmware revision"), "craft": h.get("Craft name") or None}
            for i, (s, e) in enumerate(blackbox._segments(raw), 1) for h in [blackbox._headers(raw, s)]]


def _too_many_logs(path: str) -> str:
    return (f"{Path(path).name} holds more than {MAX_BLACKBOX_LOGS} blackbox logs, which no real flight log "
            "file does (one log per arm); split it or erase the flash more often")


def _front(d: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {**{k: d[k] for k in keys if k in d}, **{k: v for k, v in d.items() if k not in keys}}


def _localize(r: dict[str, Any], path: str, name: str) -> dict[str, Any]:
    """The visitor's file name instead of this filesystem's paths (as web.tools._localize)."""
    d = str(Path(path).parent) + "/"

    def walk(x: Any) -> Any:
        if isinstance(x, str):
            return x.replace(d, "")
        if isinstance(x, dict):
            return {k: walk(v) for k, v in x.items()}
        if isinstance(x, (list, tuple)):
            return [walk(v) for v in x]
        return x

    out = walk(r)
    if "file" in out:
        out["file"] = name
    return out


def _json(obj: Any) -> str:
    """JSON that JSON.parse accepts: a stray NaN/inf (the server's json.dumps would print NaN) is null."""
    def clean(x: Any) -> Any:
        if isinstance(x, float) and not math.isfinite(x):
            return None
        if isinstance(x, dict):
            return {str(k): clean(v) for k, v in x.items()}
        if isinstance(x, (list, tuple)):
            return [clean(v) for v in x]
        return x

    return json.dumps(clean(obj), ensure_ascii=False, default=str, allow_nan=False)
