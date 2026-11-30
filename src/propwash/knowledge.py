"""Query layer over the propwash index: settings, docs, transcripts, boards, source."""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from functools import lru_cache

from rapidfuzz import fuzz, process

from .db import connect
from .fetch import BF_VERSIONS, INAV_VERSIONS
from .paths import SOURCES

FIRMWARES = ("betaflight", "inav", "ardupilot")
STOPWORDS = set("""a an and are as at be but by can do does for from how i if in into is it its
me my of on or should so than that the their then there these this to too was what when where
which who why will with you your quad drone""".split())


@lru_cache(maxsize=1)
def _con() -> sqlite3.Connection:
    return connect()


def _version_key(v: str) -> tuple:
    return tuple(int(x) if x.isdigit() else x for x in re.split(r"[.\-]", v))


def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    for k in ("allowed", "extra"):
        if d.get(k):
            try:
                d[k] = json.loads(d[k])
            except (TypeError, json.JSONDecodeError):
                pass
    return {k: v for k, v in d.items() if v not in (None, "", [], {})}


def latest_version(firmware: str, vehicle: str = "") -> str | None:
    rows = _con().execute("SELECT DISTINCT version FROM params WHERE firmware=? AND vehicle=?",
                          (firmware, vehicle)).fetchall()
    versions = sorted((r[0] for r in rows), key=_version_key)
    return versions[-1] if versions else None


def normalize_version(firmware: str, version: str | None) -> str | None:
    """Map '4.5' -> '4.5.5', '2025.12' -> '2025.12.5', '9' -> '9.1.0'."""
    if not version:
        return None
    known = {"betaflight": BF_VERSIONS, "inav": INAV_VERSIONS}.get(firmware)
    if known is None:
        rows = _con().execute("SELECT DISTINCT version FROM params WHERE firmware=?", (firmware,))
        known = [r[0] for r in rows]
    version = version.strip().lstrip("vV")
    if version in known:
        return version
    matches = [k for k in known if k.startswith(version + ".") or k == version]
    if not matches and version.count(".") >= 2:
        # A patch release that isn't indexed (4.5.1, 2025.12.2): use the indexed release of
        # the same line, not the newest firmware.
        line = ".".join(version.split(".")[:2])
        matches = [k for k in known if k.startswith(line + ".")]
    return sorted(matches, key=_version_key)[-1] if matches else version


# ---------------------------------------------------------------- settings

def lookup_setting(name: str, firmware: str | None = None, version: str | None = None,
                   vehicle: str | None = None) -> dict:
    con = _con()
    name = name.strip()
    firmwares = [firmware] if firmware else list(FIRMWARES)
    out: dict = {"query": name, "results": []}
    for fw in firmwares:
        q = "SELECT * FROM params WHERE firmware=? AND name=? COLLATE NOCASE"
        args: list = [fw, name]
        if vehicle and fw == "ardupilot":
            q += " AND vehicle=? COLLATE NOCASE"
            args.append(vehicle)
        rows = [_row(r) for r in con.execute(q, args)]
        if not rows:
            continue
        rows.sort(key=lambda r: (r.get("vehicle", ""), _version_key(r["version"])))
        want = normalize_version(fw, version)
        focus = [r for r in rows if r["version"] == want] if want else []
        if not focus:
            latest = rows[-1]["version"]
            focus = [r for r in rows if r["version"] == latest]
        history = [{"version": r["version"], **({"vehicle": r["vehicle"]} if r.get("vehicle") else {}),
                    "default": r.get("default_value"), "range": _range(r)} for r in rows]
        present = {r["version"] for r in rows}
        all_versions = sorted({r[0] for r in con.execute(
            "SELECT DISTINCT version FROM params WHERE firmware=?", (fw,))}, key=_version_key)
        out["results"].append({
            "firmware": fw, "details": focus,
            "history": _collapse_history(history),
            "missing_in_versions": [v for v in all_versions if v not in present],
        })
    if not out["results"]:
        out["not_found"] = True
        out["did_you_mean"] = suggest_settings(name, firmware)
    return out


def _range(r: dict) -> str | None:
    if r.get("allowed") and isinstance(r["allowed"], list):
        return "|".join(map(str, r["allowed"][:40]))
    if r.get("allowed") and isinstance(r["allowed"], dict):
        return "; ".join(f"{k}={v}" for k, v in list(r["allowed"].items())[:40])
    if r.get("min") is not None or r.get("max") is not None:
        return f"{r.get('min', '?')}..{r.get('max', '?')}"
    return None


def _collapse_history(history: list[dict]) -> list[dict]:
    """Merge consecutive versions with identical default/range to keep output short."""
    out: list[dict] = []
    for h in history:
        key = (h.get("vehicle"), h["default"], h["range"])
        if out and (out[-1].get("vehicle"), out[-1]["default"], out[-1]["range"]) == key:
            out[-1]["versions"].append(h["version"])
        else:
            out.append({**{k: v for k, v in h.items() if k != "version"}, "versions": [h["version"]]})
    return out


@lru_cache(maxsize=8)
def _names(firmware: str | None) -> list[str]:
    q = "SELECT DISTINCT name FROM params" + (" WHERE firmware=?" if firmware else "")
    return [r[0] for r in _con().execute(q, (firmware,) if firmware else ())]


def suggest_settings(name: str, firmware: str | None = None, limit: int = 8) -> list[str]:
    names = _names(firmware)
    spaced = [n.lower().replace("_", " ") for n in names]
    q = name.lower().replace("_", " ")
    # ratio catches typos (dyn_notch_widht), token_set catches reordering/partials.
    scored = sorted(((max(fuzz.ratio(q, s), fuzz.token_set_ratio(q, s) * 0.95), n)
                     for s, n in zip(spaced, names)), reverse=True)
    sub = [n for n in names if name.lower() in n.lower()][:limit]
    ranked = sub + [n for _, n in scored if n not in sub]
    return ranked[:limit]


def search_settings(query: str, firmware: str | None = None, version: str | None = None,
                    limit: int = 15) -> list[dict]:
    """Keyword search across setting names and descriptions (latest version per firmware)."""
    words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if w not in STOPWORDS]
    if not words:
        return []
    con = _con()
    results = []
    for fw in ([firmware] if firmware else FIRMWARES):
        vehicles = [""] if fw != "ardupilot" else ["Copter", "Plane", "Rover"]
        for veh in vehicles:
            v = normalize_version(fw, version) or latest_version(fw, veh)
            rows = con.execute("SELECT * FROM params WHERE firmware=? AND version=? AND vehicle=?",
                               (fw, v, veh)).fetchall()
            for r in rows:
                hay_name = r["name"].lower()
                hay = hay_name + " " + (r["description"] or "").lower()
                score = sum(3 if w in hay_name else 1 for w in words if w in hay)
                if score and all(w in hay for w in words[:1]):
                    results.append((score, _row(r)))
    results.sort(key=lambda x: -x[0])
    seen, out = set(), []
    for _, r in results:
        key = (r["firmware"], r["name"])
        if key in seen:
            continue
        seen.add(key)
        out.append({k: r[k] for k in ("firmware", "version", "vehicle", "name", "default_value",
                                      "min", "max", "allowed", "description") if k in r})
        if len(out) >= limit:
            break
    return out


def compare_versions(firmware: str, from_version: str, to_version: str,
                     name_filter: str | None = None, vehicle: str = "") -> dict:
    a, b = normalize_version(firmware, from_version), normalize_version(firmware, to_version)
    veh = vehicle if firmware == "ardupilot" else ""
    rows = lambda v: {r["name"]: _row(r) for r in _con().execute(  # noqa: E731
        "SELECT * FROM params WHERE firmware=? AND version=? AND vehicle=?", (firmware, v, veh))}
    old, new = rows(a), rows(b)
    if name_filter:
        f = name_filter.lower()
        old = {k: v for k, v in old.items() if f in k.lower()}
        new = {k: v for k, v in new.items() if f in k.lower()}
    changed = []
    for k in sorted(set(old) & set(new)):
        o, n = old[k], new[k]
        diffs = {}
        if o.get("default_value") != n.get("default_value"):
            diffs["default"] = [o.get("default_value"), n.get("default_value")]
        if _range(o) != _range(n):
            diffs["range"] = [_range(o), _range(n)]
        if diffs:
            changed.append({"name": k, **diffs})
    removed, added = sorted(set(old) - set(new)), sorted(set(new) - set(old))
    return {"firmware": firmware, "from": a, "to": b, "added": added, "removed": removed,
            "changed": changed,
            "renamed_guesses": _rename_guesses(removed, added)}


def _rename_guesses(removed: list[str], added: list[str]) -> list[list[str]]:
    guesses = []
    for r in removed:
        hit = process.extractOne(r, added, scorer=fuzz.ratio) if added else None
        if hit and hit[1] >= 80:
            guesses.append([r, hit[0]])
    return guesses


# ---------------------------------------------------------------- full text

# The docs, the community and the auto-captions all use different names for the same things.
SYNONYMS = {
    "elrs": ["expresslrs"], "expresslrs": ["elrs"], "bf": ["betaflight"], "ap": ["ardupilot"],
    "fc": ["flight controller"], "vtx": ["video transmitter"], "rx": ["receiver"],
    "tx": ["transmitter"], "esc": ["esc"], "blheli": ["bluejay", "am32"], "osd": ["osd"],
    "propwash": ["prop wash"], "failsafe": ["fail safe"], "gps": ["gnss"], "lipo": ["battery"],
    "bidir": ["bidirectional"], "ff": ["feedforward"], "feedforward": ["feed forward"],
    "whoop": ["tinywhoop", "tiny whoop"], "dji": ["o3", "o4"], "walksnail": ["avatar"],
}


def _fts_term(t: str) -> str:
    parts = [p for p in re.split(r"[_.\-\s]", t) if p]
    return '"' + " ".join(parts) + '"'


def _fts_query(text: str, mode: str) -> str:
    groups = []
    for tok in re.findall(r"[A-Za-z0-9_.\-]+", text):
        t = tok.strip(".-").lower()
        if not t or t in STOPWORDS:
            continue
        alts = [_fts_term(t)] + [_fts_term(s) for s in SYNONYMS.get(t, []) if s != t]
        groups.append(alts[0] if len(alts) == 1 else "(" + " OR ".join(alts) + ")")
    return f" {mode} ".join(groups)


def search_chunks(query: str, kinds: list[str] | None = None, firmware: str | None = None,
                  since: str | None = None, limit: int = 8, exclude_kinds: list[str] | None = None,
                  excerpt_chars: int = 1500) -> list[dict]:
    con = _con()
    where, args = ["chunks MATCH ?"], []
    if kinds:
        where.append(f"kind IN ({','.join('?' * len(kinds))})")
        args += kinds
    if exclude_kinds:
        where.append(f"kind NOT IN ({','.join('?' * len(exclude_kinds))})")
        args += exclude_kinds
    if firmware:
        where.append("firmware = ?")
        args.append(firmware)
    if since:
        where.append("date >= ?")
        args.append(since)
    sql = (f"SELECT title, section, kind, firmware, version, date, url, source, body, "
           f"snippet(chunks, 2, '«', '»', ' … ', 40) AS snip, bm25(chunks, 8.0, 3.0, 1.0) AS rank "
           f"FROM chunks WHERE {' AND '.join(where)} ORDER BY rank LIMIT ?")
    # Precise (all terms) first, then top up with any-term matches so a long
    # natural-language question still returns something useful.
    rows: list = []
    seen: set = set()
    for mode in ("AND", "OR"):
        q = _fts_query(query, mode)
        if not q:
            return []
        try:
            batch = con.execute(sql, [q, *args, limit]).fetchall()
        except sqlite3.OperationalError:
            batch = []
        for r in batch:
            key = (r["url"], r["section"], r["body"][:80])
            if key not in seen and len(rows) < limit:
                seen.add(key)
                rows.append(r)
        if len(rows) >= limit:
            break
    out = []
    for r in rows:
        d = {k: r[k] for k in ("title", "section", "kind", "firmware", "version", "date", "url")
             if r[k]}
        d["excerpt"] = r["snip"] if r["kind"] == "transcript" else r["body"][:excerpt_chars]
        out.append(d)
    return out


# ---------------------------------------------------------------- boards

def find_board(query: str, firmware: str | None = None, limit: int = 10) -> list[dict]:
    con = _con()
    q = "SELECT * FROM boards" + (" WHERE firmware=?" if firmware else "")
    rows = [dict(r) for r in con.execute(q, (firmware,) if firmware else ())]
    if not rows:
        return []
    norm = lambda s: re.sub(r"[^a-z0-9]", "", (s or "").lower())  # noqa: E731
    target = norm(query)
    keyed = {}
    for r in rows:
        details = json.loads(r["details"]) if r.get("details") else {}
        text = " ".join([r["name"], r.get("manufacturer") or "", details.get("summary", "")])
        keyed[len(keyed)] = (norm(r["name"]), text.lower(), r, details)
    scored = []
    for i, (n, text, r, details) in keyed.items():
        s = 100 if n == target else max(fuzz.WRatio(target, n), fuzz.partial_ratio(query.lower(), text) * 0.9)
        scored.append((s, i))
    scored.sort(reverse=True)
    out = []
    for s, i in scored[:limit]:
        _, _, r, details = keyed[i]
        rec = {k: r[k] for k in ("firmware", "name", "manufacturer", "mcu", "source") if r.get(k)}
        for k in ("sensors", "features", "uarts"):
            if r.get(k):
                rec[k] = json.loads(r[k])
        rec["details"] = details
        rec["match_score"] = round(s)
        out.append(rec)
    return out


# ---------------------------------------------------------------- source

def _source_dir(firmware: str, version: str | None) -> tuple[str, str]:
    if firmware == "betaflight":
        v = normalize_version(firmware, version) or BF_VERSIONS[-1]
        return f"betaflight-{v}", v
    if firmware == "inav":
        v = normalize_version(firmware, version) or INAV_VERSIONS[-1]
        return f"inav-{v}", v
    if firmware == "ardupilot":
        return "ardupilot", "master"
    raise ValueError(f"unknown firmware {firmware!r}; use betaflight, inav or ardupilot")


def grep_source(pattern: str, firmware: str, version: str | None = None,
                path: str | None = None, max_results: int = 60) -> dict:
    key, v = _source_dir(firmware, version)
    root = SOURCES / key
    cmd = ["git", "-C", str(root), "grep", "-n", "-I", "-E", "--max-count", "20", pattern]
    if path:
        cmd += ["--", path]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if res.returncode not in (0, 1):
        return {"error": res.stderr.strip()[:500]}
    lines = res.stdout.splitlines()
    return {"firmware": firmware, "version": v, "matches": [l[:300] for l in lines[:max_results]],
            "truncated": len(lines) > max_results, "total_matches": len(lines)}


def read_source(firmware: str, path: str, start: int = 1, end: int | None = None,
                version: str | None = None) -> dict:
    key, v = _source_dir(firmware, version)
    root = (SOURCES / key).resolve()
    f = (root / path).resolve()
    if root not in f.parents or not f.is_file():
        return {"error": f"no such file in {key}: {path}"}
    lines = f.read_text(errors="replace").splitlines()
    end = min(end or start + 120, len(lines), start + 400)
    body = "\n".join(f"{i}: {lines[i - 1]}" for i in range(max(1, start), end + 1))
    return {"firmware": firmware, "version": v, "path": path, "lines": f"{start}-{end}",
            "total_lines": len(lines), "text": body}


def status() -> dict:
    con = _con()
    params = con.execute("SELECT firmware, vehicle, version, COUNT(*) n, "
                         "SUM(default_value IS NOT NULL) d FROM params "
                         "GROUP BY firmware, vehicle, version").fetchall()
    chunks = con.execute("SELECT kind, firmware, COUNT(*) FROM chunks GROUP BY kind, firmware").fetchall()
    boards = con.execute("SELECT firmware, COUNT(*) FROM boards GROUP BY firmware").fetchall()
    try:
        videos = con.execute("SELECT COUNT(*), MIN(upload_date), MAX(upload_date) FROM indexed_videos").fetchone()
    except sqlite3.OperationalError:
        videos = (0, None, None)
    return {
        "settings": [{"firmware": r[0], "vehicle": r[1] or None, "version": r[2], "count": r[3],
                      "with_defaults": r[4]} for r in params],
        "chunks": [{"kind": r[0], "firmware": r[1] or None, "count": r[2]} for r in chunks],
        "boards": {r[0]: r[1] for r in boards},
        "transcripts": {"videos_indexed": videos[0], "oldest": videos[1], "newest": videos[2]},
    }
