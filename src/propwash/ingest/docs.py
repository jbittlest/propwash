"""Chunk every prose source into the FTS index.

Chunks follow the documents' own heading structure so a hit lands on the
section that answers the question, and every chunk carries a URL the
assistant can cite. Release notes and Betaflight presets are indexed too:
release notes explain *why* a default changed, presets encode tunes that
experienced pilots published for specific quads.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

from ..fetch import INAV_VERSIONS
from ..paths import DOWNLOADS, SOURCES

MAX_CHARS = 2400
LATEST_INAV = INAV_VERSIONS[-1]
PRODUCT = {"betaflight": "Betaflight", "inav": "iNav", "ardupilot": "ArduPilot",
           "elrs": "ExpressLRS (ELRS)", "edgetx": "EdgeTX", "hdzero": "HDZero",
           "bluejay": "Bluejay", "am32": "AM32"}

HEADING_MD = re.compile(r"^(#{1,4})\s+(.+?)\s*#*\s*$")
RST_UNDERLINE = re.compile(r"^([=\-~^\"'`#*+])\1{2,}\s*$")
FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n", re.S)


def _split_long(body: str) -> list[str]:
    if len(body) <= MAX_CHARS:
        return [body]
    parts, cur = [], ""
    for para in re.split(r"\n\s*\n", body):
        if cur and len(cur) + len(para) > MAX_CHARS:
            parts.append(cur)
            cur = ""
        while len(para) > MAX_CHARS:  # a single enormous paragraph/table
            parts.append(para[:MAX_CHARS])
            para = para[MAX_CHARS:]
        cur = f"{cur}\n\n{para}" if cur else para
    if cur.strip():
        parts.append(cur)
    return parts


def _sections_md(text: str) -> Iterator[tuple[str, str]]:
    """Yield (heading path, body) for markdown, ignoring '#' inside code fences."""
    path: list[str] = []
    buf: list[str] = []
    in_code = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_code = not in_code
        m = None if in_code else HEADING_MD.match(line)
        if m:
            if buf and "".join(buf).strip():
                yield " > ".join(path), "\n".join(buf).strip()
            level = len(m.group(1))
            path = path[: level - 1] + [m.group(2).strip()]
            buf = []
        else:
            buf.append(line)
    if buf and "".join(buf).strip():
        yield " > ".join(path), "\n".join(buf).strip()


def _sections_rst(text: str) -> Iterator[tuple[str, str]]:
    lines = text.splitlines()
    levels: list[str] = []  # underline chars in order of first appearance
    path: list[str] = []
    buf: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        over = RST_UNDERLINE.match(line) and i + 2 < len(lines) and RST_UNDERLINE.match(lines[i + 2])
        if over:  # overlined title
            title, char = lines[i + 1].strip(), line.strip()[0] + "o"
            i += 3
        elif line.strip() and RST_UNDERLINE.match(nxt) and len(nxt.strip()) >= len(line.strip()) - 2:
            title, char = line.strip(), nxt.strip()[0]
            i += 2
        else:
            buf.append(line)
            i += 1
            continue
        if buf and "".join(buf).strip():
            yield " > ".join(path), "\n".join(buf).strip()
        buf = []
        if char not in levels:
            levels.append(char)
        depth = levels.index(char)
        path = path[:depth] + [title]
    if buf and "".join(buf).strip():
        yield " > ".join(path), "\n".join(buf).strip()


def _clean_rst(body: str) -> str:
    body = re.sub(r"^\.\. (image|figure|toctree|include)::.*$", "", body, flags=re.M)
    body = re.sub(r"^\s+:(target|width|height|alt|align|scale|maxdepth):.*$", "", body, flags=re.M)
    body = re.sub(r":ref:`([^<`]+?)\s*<[^>]+>`", r"\1", body)
    body = re.sub(r":ref:`([^`]+)`", r"\1", body)
    body = re.sub(r"`([^<`]+?)\s*<[^>]+>`_+", r"\1", body)
    return re.sub(r"\n{3,}", "\n\n", body).strip()


def _clean_md(body: str) -> str:
    body = re.sub(r"<img[^>]*>", "", body)
    body = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", body)
    body = re.sub(r"^import .* from .*$", "", body, flags=re.M)  # mdx imports
    return re.sub(r"\n{3,}", "\n\n", body).strip()


def _doc_chunks(path: Path, title_fallback: str, kind: str, firmware: str, version: str,
                url: str, rst: bool = False) -> list[dict]:
    text = path.read_text(errors="replace")
    fm = FRONTMATTER.match(text)
    front = fm.group(1) if fm else ""
    if fm:
        text = text[fm.end():]
    m = re.search(r"^title:\s*[\"']?(.+?)[\"']?\s*$", front, re.M)
    doc_title = m.group(1) if m else None
    sections = list(_sections_rst(text) if rst else _sections_md(text))
    if not doc_title:
        doc_title = next((s.split(" > ")[0] for s, _ in sections if s), title_fallback)
    # Pages rarely repeat the product name, so "ELRS binding phrase" would miss
    # the ExpressLRS page titled just "Binding" without this.
    product = PRODUCT.get(firmware)
    if product and product.split()[0].lower() not in doc_title.lower():
        doc_title = f"{product}: {doc_title}"
    out = []
    for section, body in sections:
        body = _clean_rst(body) if rst else _clean_md(body)
        if len(body) < 40:
            continue
        for part in _split_long(body):
            out.append({"title": doc_title, "section": section, "body": part, "kind": kind,
                        "firmware": firmware, "version": version, "url": url,
                        "source": str(path.relative_to(SOURCES))})
    return out


def _betaflight_docs() -> list[dict]:
    root = SOURCES / "betaflight-docs"
    out = []
    for p in sorted((root / "docs").rglob("*.md*")):
        rel = p.relative_to(root / "docs").with_suffix("")
        slug = re.sub(r"(^|/)\d+-", r"\1", str(rel))  # docusaurus strips numeric prefixes
        if slug.endswith("/index") or slug == "index":
            slug = slug.removesuffix("index").rstrip("/")
        out += _doc_chunks(p, rel.name, "doc", "betaflight", "",
                           f"https://betaflight.com/docs/{slug}")
    return out


def _gh_wiki(key: str, repo: str, firmware: str) -> list[dict]:
    out = []
    for p in sorted((SOURCES / key).glob("*.md")):
        if p.name.startswith("_"):
            continue
        out += _doc_chunks(p, p.stem.replace("-", " "), "wiki", firmware, "",
                           f"https://github.com/{repo}/wiki/{p.stem}")
    return out


def _inav_docs() -> list[dict]:
    root = SOURCES / f"inav-{LATEST_INAV}"
    out = []
    for p in sorted((root / "docs").rglob("*.md")):
        rel = p.relative_to(root)
        out += _doc_chunks(p, p.stem.replace("-", " "), "doc", "inav", LATEST_INAV,
                           f"https://github.com/iNavFlight/inav/blob/{LATEST_INAV}/{rel}")
    return out


def _ardupilot_wiki() -> list[dict]:
    root = SOURCES / "ardupilot-wiki"
    out = []
    for p in sorted(root.glob("*/source/docs/*.rst")):
        site = p.parts[-4]
        vehicle = "copter" if site == "common" else site
        out += _doc_chunks(p, p.stem.replace("-", " "), "doc", "ardupilot", site,
                           f"https://ardupilot.org/{vehicle}/docs/{p.stem}.html", rst=True)
    return out


def _simple_md_tree(key: str, firmware: str, url_for) -> list[dict]:
    root = SOURCES / key
    out = []
    for p in sorted(root.rglob("*.md")):
        if ".git" in p.parts or p.name.lower() in {"summary.md", "code_of_conduct.md"}:
            continue
        rel = p.relative_to(root)
        out += _doc_chunks(p, p.stem.replace("-", " "), "doc", firmware, "", url_for(rel))
    return out


def _elrs_url(rel: Path) -> str:
    slug = str(rel.with_suffix("")).removeprefix("docs/")
    slug = slug.removesuffix("index").rstrip("/")
    return f"https://www.expresslrs.org/{slug}/" if slug else "https://www.expresslrs.org/"


def releases() -> list[dict]:
    out = []
    labels = {"betaflight__betaflight": "betaflight", "iNavFlight__inav": "inav",
              "ExpressLRS__ExpressLRS": "elrs", "EdgeTX__edgetx": "edgetx",
              "ArduPilot__ardupilot": "ardupilot"}
    for path in sorted((DOWNLOADS / "releases").glob("*.json")):
        fw = labels.get(path.stem, path.stem)
        for rel in json.loads(path.read_text()):
            body = (rel.get("body") or "").replace("\r\n", "\n")
            if len(body) < 40:
                continue
            title = f"{fw} {rel['name']} release notes"
            for section, sbody in _sections_md(body) or [("", body)]:
                for part in _split_long(sbody):
                    out.append({"title": title, "section": section, "body": part,
                                "kind": "release", "firmware": fw, "version": rel["tag"],
                                "url": rel.get("url") or "", "date": (rel.get("date") or "")[:10],
                                "source": f"github releases {path.stem.replace('__', '/')}"})
    return out


def presets() -> list[dict]:
    """Betaflight presets: pilot/manufacturer-published CLI snippets with metadata."""
    root = SOURCES / "betaflight-presets" / "presets"
    out = []
    for p in sorted(root.rglob("*.txt")):
        text = p.read_text(errors="replace")
        meta: dict[str, list[str]] = {}
        cli = []
        for line in text.splitlines():
            m = re.match(r"#\$\s*([A-Z_]+):\s*(.*)$", line)
            if m:
                meta.setdefault(m.group(1), []).append(m.group(2).strip())
            elif line.strip() and not line.startswith("#"):
                cli.append(line.strip())
        title = (meta.get("TITLE") or [p.stem])[0]
        rel = p.relative_to(SOURCES / "betaflight-presets")
        body = "\n".join([
            f"Firmware: {', '.join(meta.get('FIRMWARE_VERSION', []))}",
            f"Category: {', '.join(meta.get('CATEGORY', []))}  Status: {', '.join(meta.get('STATUS', []))}",
            f"Author: {', '.join(meta.get('AUTHOR', []))}",
            f"Keywords: {', '.join(meta.get('KEYWORDS', []))}",
            " ".join(meta.get("DESCRIPTION", [])),
            "CLI:", *cli,
        ])
        for part in _split_long(body):
            out.append({"title": f"Betaflight preset: {title}", "section": str(rel.parent),
                        "body": part, "kind": "preset", "firmware": "betaflight",
                        "version": rel.parts[1] if len(rel.parts) > 1 else "",
                        "source": str(rel),
                        "url": f"https://github.com/betaflight/firmware-presets/blob/master/{rel}"})
    return out


def all_doc_chunks() -> dict[str, list[dict]]:
    """Grouped by a label so each group can be rebuilt independently."""
    gh = lambda repo, ref: (lambda rel: f"https://github.com/{repo}/blob/{ref}/{rel}")  # noqa: E731
    return {
        "betaflight-docs": _betaflight_docs(),
        "betaflight-wiki": _gh_wiki("betaflight-wiki", "betaflight/betaflight", "betaflight"),
        "inav-docs": _inav_docs(),
        "inav-wiki": _gh_wiki("inav-wiki", "iNavFlight/inav", "inav"),
        "ardupilot-wiki": _ardupilot_wiki(),
        "elrs-docs": _simple_md_tree("elrs-docs", "elrs", _elrs_url),
        "edgetx-manual": _simple_md_tree("edgetx-manual", "edgetx", gh("EdgeTX/edgetx-user-manual", "2.12")),
        "hdzero-docs": _simple_md_tree("hdzero-docs", "hdzero", gh("hd-zero/hdzero-docs", "main")),
        "bluejay": _simple_md_tree("bluejay", "bluejay", gh("bird-sanctuary/bluejay", "main")),
        "am32": _simple_md_tree("am32", "am32", gh("am32-firmware/AM32", "main")),
        "releases": releases(),
        "presets": presets(),
    }
