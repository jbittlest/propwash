"""SQLite store: exact parameter/board tables plus an FTS5 index over prose."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .paths import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS params (
    firmware TEXT NOT NULL,          -- betaflight | inav | ardupilot
    version TEXT NOT NULL,           -- 4.5.5, 9.1.0, 4.7.1
    vehicle TEXT NOT NULL DEFAULT '',-- ardupilot: Copter/Plane/Rover
    name TEXT NOT NULL,
    scope TEXT,                      -- master / pid_profile / rate_profile / battery_profile / group
    type TEXT,
    default_value TEXT,
    min TEXT,
    max TEXT,
    allowed TEXT,                    -- JSON: list of names, or {code: label}
    units TEXT,
    description TEXT,
    condition TEXT,                  -- compile-time guard (#ifdef USE_GPS) or AP user level
    source TEXT,                     -- file:line or URL
    default_source TEXT,             -- sitl | settings.yaml | static | none
    extra TEXT,                      -- JSON: bitmask, increment, reboot required, ...
    PRIMARY KEY (firmware, version, vehicle, name)
);
CREATE INDEX IF NOT EXISTS params_name ON params(name);

CREATE TABLE IF NOT EXISTS boards (
    firmware TEXT NOT NULL,          -- betaflight | inav | ardupilot | elrs
    name TEXT NOT NULL,
    manufacturer TEXT,
    mcu TEXT,
    sensors TEXT,                    -- JSON list: gyros, baros, mags
    features TEXT,                   -- JSON list: osd, flash, sdcard, blackbox, ...
    uarts TEXT,
    details TEXT,                    -- JSON blob of everything else parsed
    source TEXT,
    PRIMARY KEY (firmware, name)
);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(
    title, section, body,
    kind UNINDEXED,                  -- doc | wiki | release | preset | transcript | board | param
    firmware UNINDEXED,
    version UNINDEXED,
    source UNINDEXED,                -- path or URL
    url UNINDEXED,
    date UNINDEXED,
    tokenize = 'porter unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def connect(path: Path = DB_PATH) -> sqlite3.Connection:
    # The MCP server runs sync tools on worker threads; SQLite serializes access itself.
    con = sqlite3.connect(path, check_same_thread=False, timeout=30)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


@contextmanager
def session(path: Path = DB_PATH):
    con = connect(path)
    try:
        yield con
        con.commit()
    finally:
        con.close()


def upsert_params(con: sqlite3.Connection, rows: list[dict]) -> int:
    cols = ["firmware", "version", "vehicle", "name", "scope", "type", "default_value", "min",
            "max", "allowed", "units", "description", "condition", "source", "default_source",
            "extra"]
    data = []
    for r in rows:
        rec = {c: r.get(c) for c in cols}
        rec["vehicle"] = rec["vehicle"] or ""
        for k in ("allowed", "extra"):
            if rec[k] is not None and not isinstance(rec[k], str):
                rec[k] = json.dumps(rec[k])
        data.append(tuple(rec[c] for c in cols))
    con.executemany(f"INSERT OR REPLACE INTO params ({','.join(cols)}) "
                    f"VALUES ({','.join('?' * len(cols))})", data)
    return len(data)


def upsert_boards(con: sqlite3.Connection, rows: list[dict]) -> int:
    cols = ["firmware", "name", "manufacturer", "mcu", "sensors", "features", "uarts", "details",
            "source"]
    data = []
    for r in rows:
        rec = {c: r.get(c) for c in cols}
        for k in ("sensors", "features", "uarts", "details"):
            if rec[k] is not None and not isinstance(rec[k], str):
                rec[k] = json.dumps(rec[k])
        data.append(tuple(rec[c] for c in cols))
    con.executemany(f"INSERT OR REPLACE INTO boards ({','.join(cols)}) "
                    f"VALUES ({','.join('?' * len(cols))})", data)
    return len(data)


def add_chunks(con: sqlite3.Connection, rows: list[dict]) -> int:
    cols = ["title", "section", "body", "kind", "firmware", "version", "source", "url", "date"]
    con.executemany(f"INSERT INTO chunks ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                    [tuple(r.get(c) or "" for c in cols) for r in rows])
    return len(rows)


def clear_chunks(con: sqlite3.Connection, kind: str, firmware: str | None = None) -> None:
    if firmware is None:
        con.execute("DELETE FROM chunks WHERE kind = ?", (kind,))
    else:
        con.execute("DELETE FROM chunks WHERE kind = ? AND firmware = ?", (kind, firmware))
