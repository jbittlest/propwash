"""iNav: settings.yaml is the single machine-readable source for every setting."""

from __future__ import annotations

import re

import yaml

from ..fetch import INAV_VERSIONS
from ..paths import SOURCES

# iNav profile groups: anything stored per-profile shows up under these PGs.
PROFILE_GROUPS = {"PG_PID_PROFILE": "pid_profile", "PG_CONTROL_RATE_PROFILES": "control_profile",
                  "PG_BATTERY_PROFILES": "battery_profile", "PG_MIXER_PROFILE": "mixer_profile"}


def _type(member: dict) -> str:
    if member.get("type"):
        return member["type"]
    if member.get("table"):
        return "lookup"
    return "number"


def parse_version(version: str) -> list[dict]:
    root = SOURCES / f"inav-{version}"
    path = root / "src/main/fc/settings.yaml"
    text = path.read_text()
    doc = yaml.safe_load(text)
    tables = {t["name"]: t.get("values", []) for t in doc.get("tables", [])}
    lines = text.splitlines()
    line_of = {}
    for i, line in enumerate(lines, 1):
        m = re.match(r"\s*- name: (\w+)\s*$", line)
        if m and m.group(1) not in line_of:
            line_of[m.group(1)] = i
    rows = []
    for group in doc.get("groups", []):
        pg = group.get("name", "")
        scope = PROFILE_GROUPS.get(pg, "master")
        gcond = group.get("condition")
        for m in group.get("members", []):
            name = m["name"]
            cond = " && ".join(c for c in (gcond, m.get("condition")) if c) or None
            default = m.get("default_value")
            if isinstance(default, bool):
                default = "ON" if default else "OFF"
            allowed = tables.get(m["table"]) if m.get("table") else (
                ["OFF", "ON"] if m.get("type") == "bool" else None)
            rows.append({
                "firmware": "inav", "version": version, "name": name, "scope": scope,
                "type": _type(m), "default_value": None if default is None else str(default),
                "min": None if m.get("min") is None else str(m["min"]),
                "max": None if m.get("max") is None else str(m["max"]),
                "allowed": allowed, "description": m.get("description"),
                "condition": cond, "default_source": "settings.yaml",
                "source": f"inav-{version}/src/main/fc/settings.yaml:{line_of.get(name, 0)}",
                "extra": {"pg": pg, "field": m.get("field")},
            })
    return rows


def all_params() -> list[dict]:
    rows = []
    for v in INAV_VERSIONS:
        if (SOURCES / f"inav-{v}").exists():
            rows.extend(parse_version(v))
    return rows
