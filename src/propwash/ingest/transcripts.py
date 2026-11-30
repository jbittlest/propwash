"""Index YouTube transcripts as timestamped windows.

PRIVATE, OPT-IN. Transcripts are someone else's words: they belong in a private
index on the machine that fetched them and must not be redistributed, committed,
or baked into a shared image. propwash ships no fetcher; this module only indexes
per-video JSON files an operator already has under DATA/youtube/<channel>/. Nothing
touches them unless PROPWASH_ENABLE_TRANSCRIPTS=1 (`transcripts_enabled`, the one
check the build, the MCP server and the web app share): without it `build` skips
the step and neither server offers `search_bardwell`.

Each chunk is ~75 s of speech and links to that moment in the video, so the
assistant cites "Bardwell, 2023, at 12:40" rather than paraphrasing a whole
video. Auto-captions mangle FPV vocabulary ("beta flight", "d shot"); we fix
the common cases so keyword search actually matches.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Mapping

from ..db import add_chunks
from ..paths import DATA

ENABLE_VAR = "PROPWASH_ENABLE_TRANSCRIPTS"
DEFAULT_CHANNEL = "JoshuaBardwell"
WINDOW_S = 75
FIXES = [
    (r"\bbeta\s?flight\b", "Betaflight"), (r"\bi\s?nav\b", "iNav"),
    (r"\bardu\s?pilot\b", "ArduPilot"), (r"\bardu\s?copter\b", "ArduCopter"),
    (r"\bexpress\s?(?:l\s?r\s?s|elrs)\b", "ExpressLRS"), (r"\be\s?l\s?r\s?s\b", "ELRS"),
    (r"\bd\s?shot\b", "DShot"), (r"\bblue\s?jay\b", "Bluejay"), (r"\bb\s?l\s?heli\b", "BLHeli"),
    (r"\bam\s?32\b", "AM32"), (r"\bwalk\s?snail\b", "Walksnail"), (r"\bhd\s?zero\b", "HDZero"),
    (r"\bedge\s?tx\b", "EdgeTX"), (r"\bopen\s?tx\b", "OpenTX"), (r"\bcross\s?fire\b", "Crossfire"),
    (r"\bp\s?i\s?d\b", "PID"), (r"\bp\s?i\s?ds\b", "PIDs"), (r"\bblack\s?box\b", "blackbox"),
    (r"\bfeed\s?forward\b", "feedforward"), (r"\bair\s?mode\b", "airmode"),
    (r"\bo\s?s\s?d\b", "OSD"), (r"\bv\s?t\s?x\b", "VTX"), (r"\bf\s?c\b", "FC"),
    (r"\be\s?s\s?c\b", "ESC"), (r"\bl\s?q\b", "LQ"), (r"\br\s?s\s?s\s?i\b", "RSSI"),
    (r"\bspeedy\s?bee\b", "SpeedyBee"), (r"\bgep\s?rc\b", "GEPRC"),
    (r"\btiny\s?whoop\b", "Tiny Whoop"), (r"\bpid\s?toolbox\b", "PIDtoolbox"),
]
_FIXES = [(re.compile(p, re.IGNORECASE), r) for p, r in FIXES]


def transcripts_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Whether this process may index or search the private transcript store: only when
    PROPWASH_ENABLE_TRANSCRIPTS is 1/true/yes/on. Anything else, a typo included, means
    off, so the published default never exposes someone else's words. (The web app also
    rejects a malformed value at startup, like its other switches.)"""
    raw = (os.environ if env is None else env).get(ENABLE_VAR) or ""
    return raw.strip().lower() in ("1", "true", "yes", "on")


def normalize(text: str) -> str:
    text = text.replace("[Music]", "").replace("[Applause]", "")
    for rx, rep in _FIXES:
        text = rx.sub(rep, text)
    return re.sub(r"\s+", " ", text).strip()


def _stamp(t: float) -> str:
    t = int(t)
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


def video_chunks(v: dict, channel: str) -> list[dict]:
    out, start, buf = [], None, []
    date = v.get("upload_date") or ""
    date = f"{date[:4]}-{date[4:6]}-{date[6:]}" if len(date) == 8 else date

    def flush():
        if buf:
            body = normalize(" ".join(buf))
            if len(body) > 60:
                out.append({
                    "title": v["title"], "section": _stamp(start), "body": body,
                    "kind": "transcript", "firmware": "", "version": v.get("kind", "video"),
                    "source": f"youtube:{channel}:{v['id']}", "date": date,
                    "url": f"https://www.youtube.com/watch?v={v['id']}&t={int(start)}s",
                })

    for seg in v.get("segments", []):
        if start is None:
            start = seg["t"]
        if seg["t"] - start >= WINDOW_S:
            flush()
            start, buf = seg["t"], []
        buf.append(seg["text"])
    flush()
    return out


def index_channel(con: sqlite3.Connection, channel: str = DEFAULT_CHANNEL) -> int:
    """Incrementally add transcripts that aren't indexed yet. Returns videos added
    (0 when nothing has been fetched for the channel)."""
    con.execute("CREATE TABLE IF NOT EXISTS indexed_videos (id TEXT PRIMARY KEY, channel TEXT, "
                "title TEXT, upload_date TEXT, kind TEXT, chunks INTEGER)")
    done = {r[0] for r in con.execute("SELECT id FROM indexed_videos")}
    root = DATA / "youtube" / channel
    added = 0
    for path in sorted(root.glob("*.json")):
        if path.name.startswith("_") or path.stem in done:
            continue
        try:
            v = json.loads(path.read_text())
        except json.JSONDecodeError:
            continue  # still being written by a running fetch; picked up next time
        chunks = video_chunks(v, channel)
        add_chunks(con, chunks)
        con.execute("INSERT OR REPLACE INTO indexed_videos VALUES (?,?,?,?,?,?)",
                    (v["id"], channel, v["title"], v.get("upload_date"), v.get("kind"), len(chunks)))
        added += 1
    return added
