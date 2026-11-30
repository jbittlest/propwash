"""Compare the Worker's /api/tool (and /api/params) with the server's own tools.

    .venv/bin/python hosted/worker/test/compare_tools.py --worker http://127.0.0.1:18787 [--ref DIR]

The reference is the server's code (propwash.web.tools.ToolRegistry, so knowledge.py's SQL
and the same JSON serialization) run on a copy of the local index without transcripts, the
index a server without the private captions would have. It is built in --ref (default
~/Library/Application Support/propwash/hosted-cache/ref) from the local index if missing.
Exits non-zero when a result differs; with --verbose it prints the first difference.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CACHE = Path.home() / "Library" / "Application Support" / "propwash" / "hosted-cache"
SOURCE_DB = Path(os.environ.get("PROPWASH_DATA", Path.home() / "Library" / "Application Support" / "propwash")) / "propwash.db"

CASES: list[tuple[str, dict]] = [
    ("setting", {"name": "dyn_notch_count"}),
    ("setting", {"name": "DYN_NOTCH_COUNT", "firmware": "betaflight", "version": "4.3"}),
    ("setting", {"name": "gyro_lpf1_static_hz", "version": "4.4"}),
    ("setting", {"name": "ATC_RAT_RLL_P"}),
    ("setting", {"name": "atc_rat_rll_p", "vehicle": "Plane"}),
    ("setting", {"name": "FRAME_CLASS", "firmware": "ardupilot", "vehicle": "Rover"}),
    ("setting", {"name": "nav_rth_altitude", "firmware": "inav", "version": "9"}),
    ("setting", {"name": "dyn_notch_widht"}),
    # the older lines, and patch releases that aren't indexed (their line's table)
    ("setting", {"name": "d_roll", "firmware": "betaflight", "version": "3.5"}),
    ("setting", {"name": "d_min_roll", "firmware": "betaflight", "version": "4.0.2"}),
    ("setting", {"name": "anti_gravity_gain", "firmware": "betaflight", "version": "4.2.5"}),
    ("setting", {"name": "nav_rth_altitude", "firmware": "inav", "version": "2.6"}),
    ("setting", {"name": "ATC_ANG_RLL_P", "firmware": "ardupilot", "vehicle": "Copter", "version": "4.1"}),
    ("version_changes", {"firmware": "betaflight", "from_version": "3.5", "to_version": "4.2"}),
    ("version_changes", {"firmware": "inav", "from_version": "2.6", "to_version": "5.1"}),
    ("setting", {"name": "throttle_boost", "firmware": "inav"}),
    ("setting", {"name": "serialrx_provider"}),
    ("setting", {"name": "LOG_LEVEL"}),
    ("setting", {"name": "osd_units", "version": "v2025.12"}),
    ("setting", {"name": "x", "version": "4.5/../.."}),
    ("setting", {"version": "4.5"}),
    ("setting", {"name": "dyn_notch_count", "colour": "red"}),
    ("setting", {"name": "a" * 101}),
    ("find_settings", {"query": "throttle boost"}),
    ("find_settings", {"query": "rth altitude", "firmware": "inav"}),
    ("find_settings", {"query": "harmonic notch", "firmware": "ardupilot"}),
    ("find_settings", {"query": "arming angle", "version": "4.4", "limit": 5}),
    ("find_settings", {"query": "rate rate profile", "limit": 100}),
    ("find_settings", {"query": "the a of"}),
    ("find_settings", {"query": "battery voltage scale", "firmware": "ardupilot", "version": "4.6"}),
    ("find_settings", {"query": "gps rescue", "limit": "7"}),
    ("find_settings", {"query": "filter", "limit": 0}),
    ("version_changes", {"firmware": "betaflight", "from_version": "4.4", "to_version": "4.5"}),
    ("version_changes", {"firmware": "betaflight", "from_version": "4.3", "to_version": "2026.6", "name_filter": "dterm"}),
    ("version_changes", {"firmware": "inav", "from_version": "8", "to_version": "9", "name_filter": "nav"}),
    ("version_changes", {"firmware": "ardupilot", "from_version": "4.6", "to_version": "4.7"}),
    ("version_changes", {"firmware": "ardupilot", "from_version": "4.6", "to_version": "4.7", "vehicle": "Plane",
                         "name_filter": "Q_"}),
    ("version_changes", {"firmware": "betaflight", "from_version": "4.5", "to_version": "4.5"}),
    ("version_changes", {"firmware": "betaflight", "from_version": "3.5", "to_version": "4.5", "name_filter": "rpm"}),
    ("search_docs", {"query": "rpm filter"}),
    ("search_docs", {"query": "how do I set up gps rescue on my quad"}),
    ("search_docs", {"query": "elrs binding phrase", "firmware": "elrs"}),
    ("search_docs", {"query": "blackbox", "kind": "release", "since": "2025-01-01", "limit": 20}),
    ("search_docs", {"query": "osd uart", "kind": "board", "firmware": "inav"}),
    ("search_docs", {"query": "fc vtx bf", "limit": 3}),
    ("search_docs", {"query": "_ . -"}),
    ("search_docs", {"query": "\"quoted\" AND OR NOT"}),
    ("search_docs", {"query": "ATC_RAT_RLL_P log message", "firmware": "ardupilot", "kind": "logmessage"}),
    ("search_docs", {"query": "dshot bidirectional", "kind": "wiki"}),
    ("search_docs", {"query": "x", "since": "2025-13"}),
    ("search_presets", {"query": "freestyle 5 inch filters"}),
    ("search_presets", {"query": "bardwell rates", "version": "4.3"}),
    ("search_presets", {"query": "cinewhoop", "limit": 10}),
    ("board", {"query": "speedybee f405 v4"}),
    ("board", {"query": "matek h743"}),
    ("board", {"query": "cube orange", "firmware": "ardupilot"}),
    ("board", {"query": "happymodel ep2", "firmware": "elrs"}),
    ("board", {"query": "f4", "limit": 10}),
    ("board", {"query": "a very long board name that nobody would ever type into a box", "firmware": "betaflight"}),
    ("board", {"query": "TBS Lucid H7", "firmware": "inav"}),
    ("board", {"query": "!!!"}),
    ("knowledge_status", {}),
    ("knowledge_status", {"verbose": True}),
]


def build_reference(ref: Path) -> Path:
    """The local index without transcripts, in the server's own schema (src/propwash/db.py)."""
    db = ref / "propwash.db"
    if db.is_file():
        return db
    from propwash.db import SCHEMA

    ref.mkdir(parents=True, exist_ok=True)
    tmp = db.with_suffix(".partial")
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp.resolve().as_uri(), uri=True)
    con.executescript(SCHEMA)
    con.execute("ATTACH ? AS src", (SOURCE_DB.resolve().as_uri() + "?mode=ro",))
    con.execute("INSERT INTO params SELECT * FROM src.params")
    bcols = "firmware, name, manufacturer, mcu, sensors, features, uarts, details, source"
    con.execute(f"INSERT INTO boards(rowid, {bcols}) SELECT rowid, {bcols} FROM src.boards ORDER BY rowid")
    ccols = "title, section, body, kind, firmware, version, source, url, date"
    con.execute(f"INSERT INTO chunks(rowid, {ccols}) SELECT rowid, {ccols} FROM src.chunks "
                "WHERE kind != 'transcript' ORDER BY rowid")
    con.commit()
    con.close()
    tmp.rename(db)
    return db


def post(url: str, body: dict, ip: str) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "CF-Connecting-IP": ip})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def get(url: str, ip: str) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"CF-Connecting-IP": ip, "Accept-Encoding": "identity"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def first_diff(a: str, b: str) -> str:
    i = next((k for k in range(min(len(a), len(b))) if a[k] != b[k]), min(len(a), len(b)))
    return f"at char {i}:\n    native: ...{a[max(0, i - 120):i + 120]!r}\n    worker: ...{b[max(0, i - 120):i + 120]!r}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--worker", default="http://127.0.0.1:18787")
    ap.add_argument("--ref", type=Path, default=CACHE / "ref")
    ap.add_argument("--verbose", "-v", action="store_true")
    a = ap.parse_args()

    os.environ["PROPWASH_DATA"] = str(a.ref)  # before propwash.paths is imported
    sys.path.insert(0, str(ROOT / "src"))
    db = build_reference(a.ref)
    from propwash import knowledge
    from propwash.web.config import Settings
    from propwash.web.tools import ToolRegistry, Uploads

    settings = Settings(key_mode="byok", data=a.ref)
    registry = ToolRegistry(settings, Uploads(a.ref / "uploads"), index_ready=lambda: True)

    failures = 0
    meters = []
    for n, (name, args) in enumerate(CASES):
        native = asyncio.run(registry.execute(name, json.loads(json.dumps(args))))
        status, w = post(f"{a.worker}/api/tool", {"name": name, "input": args}, f"198.51.100.{n % 250 + 1}")
        problems = []
        if status != 200:
            problems.append(f"HTTP {status}: {w}")
        else:
            if w["content"] != native.content:
                problems.append("content " + first_diff(native.content, w["content"]))
            if w["summary"] != native.summary:
                problems.append(f"summary: native {native.summary!r} worker {w['summary']!r}")
            if w["is_error"] != native.is_error:
                problems.append(f"is_error: native {native.is_error} worker {w['is_error']}")
            if w.get("sources", []) != native.sources:
                problems.append(f"sources: native {native.sources[:2]} worker {w.get('sources', [])[:2]}")
        d1 = w.get("d1") if status == 200 else None
        if d1:
            meters.append((name, args, d1))
        tag = "ok  " if not problems else "DIFF"
        print(f"{tag} {name} {json.dumps(args)[:90]}  ->  {native.summary[:70]}"
              + (f"  [D1 {d1['queries']}q {d1['rows_read']} read]" if d1 else ""))
        if problems:
            failures += 1
            for p in problems[: (3 if a.verbose else 1)]:
                print("     " + p[:1500 if a.verbose else 300])

    # unknown tool: an HTTP 400 (the server's agent turns it into an error tool_result)
    status, w = post(f"{a.worker}/api/tool", {"name": "firmware_grep", "input": {}}, "198.51.100.251")
    ok = status == 400 and w["error"]["code"] == "unknown_tool"
    failures += not ok
    print(f"{'ok  ' if ok else 'DIFF'} unknown tool -> HTTP {status} {w.get('error', {}).get('code')}")

    # /api/params against the reference index, and /api/params/versions
    con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    cols = [r[1] for r in con.execute("PRAGMA table_info(params)")]
    for fw, v in (("betaflight", "4.5.5"), ("inav", "9.1.0"), ("ardupilot", "4.7.1"), ("betaflight", "2025.12")):
        status, raw = get(f"{a.worker}/api/params?firmware={fw}&version={v}", "198.51.100.252")
        full = knowledge.normalize_version(fw, v)
        rows = [list(r) for r in con.execute(f"SELECT {', '.join(cols)} FROM params WHERE firmware=? AND version=? "
                                             "ORDER BY vehicle, name", (fw, full))]
        ok = status == 200 and json.loads(raw) == {"columns": cols, "rows": rows}
        failures += not ok
        print(f"{'ok  ' if ok else 'DIFF'} /api/params {fw} {v}: HTTP {status}, {len(rows)} rows, {len(raw) / 1e6:.2f} MB")
    status, raw = get(f"{a.worker}/api/params/versions", "198.51.100.252")
    want = {}
    for fw, v in con.execute("SELECT DISTINCT firmware, version FROM params"):
        want.setdefault(fw, []).append(v)
    want = {fw: sorted(want.get(fw, []), key=knowledge._version_key) for fw in ("betaflight", "inav", "ardupilot")}
    ok = status == 200 and json.loads(raw) == want
    failures += not ok
    print(f"{'ok  ' if ok else 'DIFF'} /api/params/versions: {json.loads(raw) if status == 200 else status}")

    if meters:
        worst = sorted(meters, key=lambda m: -m[2]["rows_read"])[:5]
        total = sum(m[2]["rows_read"] for m in meters)
        print(f"D1 rows read: {total} over {len(meters)} calls; most: "
              + "; ".join(f"{m[0]} {json.dumps(m[1])[:40]} {m[2]['rows_read']}" for m in worst))
    print(f"{len(CASES) + 6 - failures}/{len(CASES) + 6} match" if not failures else f"{failures} difference(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
