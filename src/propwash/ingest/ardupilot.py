"""ArduPilot: versioned parameter metadata (apm.pdef.xml) and log message docs."""

from __future__ import annotations

import xml.etree.ElementTree as ET

from ..paths import DOWNLOADS

WIKI = {"Copter": "copter", "Plane": "plane", "Rover": "rover"}


def _param_row(p: ET.Element, vehicle: str, version: str, group: str) -> dict:
    name = p.get("name", "")
    if ":" in name:  # vehicle-level params are namespaced "ArduCopter:NAME"
        name = name.split(":", 1)[1]
    fields = {f.get("name"): (f.text or "").strip() for f in p.findall("field")}
    values = {v.get("code"): (v.text or "").strip() for v in p.iter("value")}
    bits = {b.get("code"): (b.text or "").strip() for b in p.iter("bit")}
    lo = hi = None
    if "Range" in fields:
        parts = fields["Range"].split()
        if len(parts) == 2:
            lo, hi = parts
    extra = {k: v for k, v in fields.items() if k not in ("Range", "Units", "UnitText")}
    if bits:
        extra["bitmask"] = bits
    anchor = name.lower().replace("_", "-")
    return {
        "firmware": "ardupilot", "version": version, "vehicle": vehicle, "name": name,
        "scope": group, "type": "bitmask" if bits else ("enum" if values else "number"),
        "default_value": None, "min": lo, "max": hi, "allowed": values or None,
        "units": fields.get("Units"), "description": " ".join(
            x for x in ((p.get("humanName") or "").strip() + ".",
                        (p.get("documentation") or "").strip()) if x.strip(". ")),
        "condition": p.get("user"), "default_source": "none",
        "source": f"https://ardupilot.org/{WIKI.get(vehicle, 'copter')}/docs/parameters.html#{anchor}",
        "extra": extra or None,
    }


def parse_params(vehicle: str, version: str) -> list[dict]:
    path = DOWNLOADS / "ardupilot-params" / f"{vehicle}-{version}.xml"
    root = ET.parse(path).getroot()
    rows = []
    for section in root:
        for pf in section:
            group = pf.get("name", "")
            for p in pf.iter("param"):
                rows.append(_param_row(p, vehicle, version, group))
    return rows


def all_params() -> list[dict]:
    rows = []
    for path in sorted((DOWNLOADS / "ardupilot-params").glob("*.xml")):
        vehicle, version = path.stem.split("-", 1)
        rows.extend(parse_params(vehicle, version))
    return rows


def log_message_chunks() -> list[dict]:
    """One searchable chunk per DataFlash log message (VIBE, RATE, PIDR, BAT...)."""
    chunks = []
    for path in sorted((DOWNLOADS / "ardupilot-logmessages").glob("*.xml")):
        vehicle = path.stem
        root = ET.parse(path).getroot()
        for msg in root.iter("logformat"):
            name = msg.get("name", "")
            desc = (msg.findtext("description") or "").strip()
            fields = []
            for f in msg.iter("field"):
                units = f.get("units") or ""
                fields.append(f"{f.get('name')}{f' [{units}]' if units else ''}: "
                              f"{(f.findtext('description') or '').strip()}")
            chunks.append({
                "title": f"ArduPilot {vehicle} log message {name}",
                "section": name, "body": desc + "\n" + "\n".join(fields),
                "kind": "logmessage", "firmware": "ardupilot", "version": vehicle,
                "source": f"autotest LogMessages/{vehicle}",
                "url": f"https://ardupilot.org/{WIKI.get(vehicle, 'copter')}/docs/logmessages.html#{name.lower()}",
            })
    return chunks
