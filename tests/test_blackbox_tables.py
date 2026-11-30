"""The blackbox analyzer's name tables against Betaflight's own enums, per fetched release.

Log headers and frames carry indices (debug_mode, flight-mode bits, failsafe phase, disarm
reason), so a table that is off by one entry mislabels everything after it. Skipped for a
release whose sources aren't fetched (`propwash fetch`).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from propwash.fetch import BF_VERSIONS
from propwash.paths import SOURCES
from propwash.tools import blackbox


def enum_names(header: Path, enum: str, prefix: str) -> list[str]:
    """Members of `typedef enum {...} enum;` in index order, prefix dropped. Aliases
    (`X = OTHER`), the trailing count and unit-test-only members are not members."""
    m = re.search(r"typedef enum\s*\{([^{}]*)\}\s*" + enum + r"\s*;", header.read_text())
    assert m, f"{enum} not found in {header}"
    body = re.sub(r"//[^\n]*|/\*.*?\*/|#ifdef UNIT_TEST\b.*?#endif", "", m[1], flags=re.DOTALL)
    assert "#" not in body, f"{enum} has conditional members; teach this test about them"
    names, index, values = [], 0, {}
    for item in filter(None, (x.strip() for x in body.split(","))):
        name, _, value = (p.strip() for p in item.partition("="))
        if value and not value.isdigit():
            values[name] = values[value]  # an alias of an earlier member
            continue
        index = int(value) if value else index
        assert index == len(names), f"{enum}: gap before {name}"
        values[name] = index
        names.append(name.removeprefix(prefix))
        index += 1
    return names[:-1] if names[-1] in ("COUNT", "CHECKBOX_ITEM_COUNT") else names


def sources(version: str) -> Path:
    root = SOURCES / f"betaflight-{version}" / "src" / "main"
    if not root.is_dir():
        pytest.skip(f"betaflight-{version} sources not fetched")
    return root


def ver(version: str) -> tuple[int, int, int]:
    a, b, c = (int(x) for x in version.split("."))
    return a, b, c


@pytest.mark.parametrize("version", BF_VERSIONS)
def test_debug_modes_match_debug_h(version):
    assert blackbox._debug_names(ver(version)) == enum_names(sources(version) / "build/debug.h",
                                                             "debugType_e", "DEBUG_")


@pytest.mark.parametrize("version", BF_VERSIONS)
def test_flight_mode_bits_match_rc_modes_h(version):
    """flightModeFlags in the log is the first 32 bits of rcModeActivationMask, one per boxId_e."""
    boxes = enum_names(sources(version) / "fc/rc_modes.h", "boxId_e", "BOX")
    table = blackbox._box_names(ver(version))
    assert table[:32] == boxes[:32] and table == boxes[:len(table)]


@pytest.mark.parametrize("version", BF_VERSIONS)
def test_failsafe_phases_and_disarm_reasons_match(version):
    """One list each for every version: releases only ever appended to these enums."""
    root = sources(version)
    phases = enum_names(root / "flight/failsafe.h", "failsafePhase_e", "FAILSAFE_")
    reasons = enum_names(root / "fc/core.h", "flightLogDisarmReason_e", "DISARM_REASON_")
    assert blackbox._FAILSAFE_PHASE[:len(phases)] == phases
    assert blackbox._DISARM_REASON[:len(reasons)] == reasons
