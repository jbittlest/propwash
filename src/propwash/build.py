"""Build or refresh the propwash index.

    python -m propwash.build                # params, boards, docs
    python -m propwash.build docs boards    # just those steps

Transcripts are a private, opt-in extra (see ingest/transcripts.py): the step only
runs with PROPWASH_ENABLE_TRANSCRIPTS=1 and indexes whatever this machine has
fetched, which may be nothing.

    PROPWASH_ENABLE_TRANSCRIPTS=1 python -m propwash.build transcripts

Each run is one transaction: if a step raises, the previous index stays as it was.
The boards step is the exception that is caught, since it leans on git and the
network for ArduPilot includes and losing boards shouldn't cost the rest. For the
same reason a firmware whose sources yield no settings keeps its previous ones.
Counts printed are rows stored, after INSERT OR REPLACE has merged duplicates.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from collections.abc import Iterable
from pathlib import Path

from .db import add_chunks, session, upsert_boards, upsert_params
from .ingest import ardupilot, docs, inav, transcripts
from .paths import DB_PATH

STEPS = ("params", "boards", "docs", "transcripts")
FIRMWARES = ("betaflight", "inav", "ardupilot")


def covers_all_firmwares(firmwares: Iterable[str]) -> bool:
    """The readiness rule: settings for every firmware. One rule for `propwash status`,
    `setup` and the web's /api/health."""
    return set(FIRMWARES) <= set(firmwares)


def index_ready(path: Path = DB_PATH) -> bool:
    """True when the index exists and covers every firmware. Read-only: never creates
    the database as a side effect."""
    if not path.is_file():
        return False
    try:
        con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        try:
            have = [r[0] for r in con.execute("SELECT DISTINCT firmware FROM params")]
        finally:
            con.close()
    except sqlite3.Error:
        return False
    return covers_all_firmwares(have)


def _optional(module: str):
    try:
        return __import__(f"propwash.ingest.{module}", fromlist=[module])
    except ImportError as e:
        print(f"  (skipping {module}: {e})")
        return None


def _params(con: sqlite3.Connection) -> None:
    t = time.time()
    inav_rows, ap_rows = inav.all_params(), ardupilot.all_params()
    if bf := _optional("betaflight"):
        bf_rows = bf.all_params()
    else:
        from .ingest.bf_sitl import sitl_rows
        bf_rows = sitl_rows()
    from .ingest import bf_reference
    stats = bf_reference.enrich(bf_rows)
    print(f"  betaflight: {len(bf_rows)} rows parsed; docs added {stats['descriptions']} descriptions, "
          f"{stats['defaults_from_docs']} missing defaults; static defaults agreeing with "
          f"real-FC dumps {stats['static_agree']}, disagreeing {len(stats['static_disagree'])}")
    for row in stats["static_disagree"][:12]:
        print("    doc-dump differs:", row)
    print(f"  inav: {len(inav_rows)} rows parsed; ardupilot: {len(ap_rows)} rows parsed")
    parsed = {"betaflight": bf_rows, "inav": inav_rows, "ardupilot": ap_rows}
    keep = [fw for fw, rows in parsed.items() if not rows]
    for fw in keep:
        n = con.execute("SELECT COUNT(*) FROM params WHERE firmware=?", (fw,)).fetchone()[0]
        print(f"  ! no {fw} settings: are its sources fetched? (propwash fetch)"
              + (f"; keeping the {n} from the previous build" if n else ""))
    con.execute(f"DELETE FROM params WHERE firmware NOT IN ({','.join('?' * len(keep))})", keep)
    for rows in parsed.values():
        upsert_params(con, rows)
    stored = dict(con.execute("SELECT firmware, COUNT(*) FROM params GROUP BY firmware").fetchall())
    per_fw = ", ".join(f"{fw} {stored.get(fw, 0)}" for fw in FIRMWARES)
    print(f"params: {sum(stored.values())} settings stored ({per_fw}) ({time.time() - t:.1f}s)")


def _boards(con: sqlite3.Connection) -> None:
    t = time.time()
    if not (boards := _optional("boards")):
        return
    try:
        rows, chunks = boards.all_boards(), boards.board_chunks()
    except Exception as e:  # noqa: BLE001 - see module docstring
        print(f"boards: FAILED ({type(e).__name__}: {e}); keeping the previous boards")
        return
    con.execute("DELETE FROM boards")
    upsert_boards(con, rows)
    con.execute("DELETE FROM chunks WHERE kind='board'")
    m = add_chunks(con, chunks)
    n = con.execute("SELECT COUNT(*) FROM boards").fetchone()[0]
    print(f"boards: {n} boards, {m} chunks ({time.time() - t:.1f}s)")


def _docs(con: sqlite3.Connection) -> None:
    t = time.time()
    con.execute("DELETE FROM chunks WHERE kind NOT IN ('transcript', 'board')")
    parts = []
    n = 0
    for label, rows in docs.all_doc_chunks().items():
        n += add_chunks(con, rows)
        parts.append(f"{label} {len(rows)}")
    n += (m := add_chunks(con, ardupilot.log_message_chunks()))
    parts.append(f"ardupilot-logmessages {m}")
    print(f"  {', '.join(parts)}")
    print(f"docs: {n} chunks ({time.time() - t:.1f}s)")


def _transcripts(con: sqlite3.Connection) -> None:
    t = time.time()
    n = transcripts.index_channel(con, transcripts.DEFAULT_CHANNEL)
    print(f"transcripts: +{n} videos ({time.time() - t:.1f}s)")


def _summary(con: sqlite3.Connection) -> str:
    fw = dict(con.execute("SELECT firmware, COUNT(*) FROM params GROUP BY firmware").fetchall())
    boards = con.execute("SELECT COUNT(*) FROM boards").fetchone()[0]
    chunks = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    settings = ", ".join(f"{f} {fw.get(f, 0)}" for f in FIRMWARES)
    return f"settings: {settings}; {boards} boards; {chunks} chunks"


class UnknownStep(ValueError):
    pass


def build(steps: list[str] | None = None) -> None:
    if unknown := [s for s in steps or () if s not in STEPS]:
        raise UnknownStep(f"unknown build step(s) {', '.join(unknown)}; choose from {', '.join(STEPS)}")
    wanted = list(steps or STEPS)
    if "transcripts" in wanted and not transcripts.transcripts_enabled():
        wanted.remove("transcripts")
        if steps:  # asked for by name: say why nothing happened
            print("transcripts: skipped (private opt-in; set PROPWASH_ENABLE_TRANSCRIPTS=1)")
    # Lazy git blob fetches (ArduPilot includes) must fail fast offline, not prompt.
    os.environ.setdefault("GIT_TERMINAL_PROMPT", "0")
    t = time.time()
    print(f"building {', '.join(wanted) or 'nothing'} -> {DB_PATH}", flush=True)
    with session() as con:
        for step in wanted:
            {"params": _params, "boards": _boards, "docs": _docs, "transcripts": _transcripts}[step](con)
        con.execute("INSERT INTO chunks(chunks) VALUES('optimize')")
        print(f"index: {_summary(con)} ({time.time() - t:.1f}s)")
    if not index_ready():
        print("  ! index not ready: it needs betaflight, inav and ardupilot settings; "
              "run `propwash fetch`, then `propwash build`")


if __name__ == "__main__":
    try:
        build(sys.argv[1:] or None)
    except UnknownStep as e:
        sys.exit(f"error: {e}")
