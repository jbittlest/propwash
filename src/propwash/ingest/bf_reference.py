"""Betaflight's own CLI reference pages, used to enrich the settings table.

Two things live in betaflight.com's docs that the firmware source lacks:
- `Cli.md`: a per-setting description table (Betaflight has no descriptions in code).
- `Betaflight-<ver>-CLI-commands.md`: a full `get` dump from a real flight
  controller. `get` prints "Default value:" only when a value differs, so each
  block yields that board's true default, including the DShot/RPM-filter/OSD/VTX
  settings SITL compiles out.

The static source parse is validated against SITL at 100% on the overlap, so it
wins; a real-FC dump only fills settings the parse has no default for, and
disagreements are reported (the dump's board may carry its own values).
"""

from __future__ import annotations

import re

from ..paths import SOURCES
from .bf_sitl import parse_get

GUIDES = SOURCES / "betaflight-docs" / "docs" / "wiki" / "guides"
DUMP_VERSION = {"4.5": "4.5.5", "2025.12": "2025.12.5", "2026.6": "2026.6.1"}
# Values that depend on the board the dump was taken from, not on the firmware.
BOARD_SPECIFIC = re.compile(r"^(gyro_\d_|mag_|baro_|acc_hardware|gyro_hardware|motor_pwm_protocol|"
                            r"serialrx_provider|vbat_|ibata_|ibatv_|current_meter|battery_meter|"
                            r"dshot_bitbang|pinio_|beeper_|led_inversion|sdcard_|flash_|max7456_|"
                            r"system_hse|osd_displayport_device|vcd_|rx_spi_|i2c\d|adc_|"
                            r"blackbox_device|pid_process_denom|usb_|mco|timezone)")


def descriptions() -> dict[str, str]:
    out: dict[str, str] = {}
    for path in (GUIDES / "current" / "Cli.md",):
        if not path.exists():
            continue
        for line in path.read_text(errors="replace").splitlines():
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) < 4 or not cells[0].startswith("`"):
                continue
            name = cells[0].strip("`").strip()
            if re.fullmatch(r"[a-z0-9_]+", name):
                out.setdefault(name, cells[-1].replace("\\|", "|"))
    return out


def doc_get_dumps() -> dict[str, dict[str, dict]]:
    out = {}
    for path in sorted(GUIDES.glob("*/Betaflight-*-CLI-commands.md")):
        label = path.stem.removeprefix("Betaflight-").removesuffix("-CLI-commands")
        if label in DUMP_VERSION:
            out[DUMP_VERSION[label]] = parse_get(path.read_text(errors="replace"))
    return out


def enrich(rows: list[dict]) -> dict:
    """Fill descriptions and missing/static defaults in place; return stats."""
    desc = descriptions()
    dumps = doc_get_dumps()
    stats = {"descriptions": 0, "defaults_from_docs": 0, "static_agree": 0, "static_disagree": []}
    for r in rows:
        if r.get("firmware") != "betaflight":
            continue
        if not r.get("description") and r["name"] in desc:
            r["description"] = desc[r["name"]]
            stats["descriptions"] += 1
        ref = dumps.get(r["version"], {}).get(r["name"])
        if not ref or BOARD_SPECIFIC.match(r["name"]):
            continue
        doc_default = ref.get("default")
        if r.get("default_value") is None:
            r["default_value"], r["default_source"] = doc_default, "docs-get"
            stats["defaults_from_docs"] += 1
        elif str(r["default_value"]).upper() == str(doc_default).upper():
            stats["static_agree"] += 1
        else:
            stats["static_disagree"].append((r["version"], r["name"], r["default_value"], doc_default))
            if isinstance(r.get("extra"), dict):  # usually MCU/board-dependent; show both
                r["extra"]["value_on_betaflight_docs_reference_board"] = doc_default
        if not r.get("allowed") and ref.get("values"):
            r["allowed"] = ref["values"]
        if r.get("min") is None and ref.get("min") is not None:
            r["min"], r["max"] = ref["min"], ref["max"]
    return stats
