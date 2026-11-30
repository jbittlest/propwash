"""Generate verifiable FPV questions from ground truth (not from anyone's memory).

The most discriminating questions are the ones where the answer changed between
firmware versions: a pilot or model that learned "the default is X" in 2023 is
confidently wrong today.
"""

from __future__ import annotations

import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from propwash import knowledge  # noqa: E402

# SITL-target-specific defaults; not meaningful on real hardware.
HARDWARE_DEPENDENT = {"motor_pwm_protocol", "mag_hardware", "baro_hardware", "acc_hardware",
                      "gyro_hardware_lpf", "pid_process_denom", "serialrx_provider"}
BF_LABEL = {"4.4.3": "4.4", "4.5.5": "4.5", "2025.12.5": "2025.12", "2026.6.1": "2026.6"}


def bf_default_changes() -> list[dict]:
    qs = []
    pairs = [("4.4", "4.5"), ("4.5", "2025.12"), ("2025.12", "2026.6")]
    for a, b in pairs:
        diff = knowledge.compare_versions("betaflight", a, b)
        for c in diff["changed"]:
            if "default" not in c or c["name"] in HARDWARE_DEPENDENT:
                continue
            old, new = c["default"]
            qs.append({
                "id": f"bf-default-{c['name']}-{b}", "category": "betaflight-default",
                "question": f"In Betaflight {b}, what is the default value of the CLI setting `{c['name']}`?",
                "answer": new, "wrong_if": [old],
                "note": f"changed from {old} in {a}",
            })
        for old_name, new_name in diff["renamed_guesses"]:
            qs.append({
                "id": f"bf-rename-{old_name}-{b}", "category": "betaflight-rename",
                "question": f"`{old_name}` exists in Betaflight {a}. What is the equivalent CLI setting called in Betaflight {b}?",
                "answer": new_name, "wrong_if": [old_name],
            })
    return qs


def inav_defaults(n: int = 8, seed: int = 7) -> list[dict]:
    con = knowledge._con()
    rows = con.execute("SELECT name, default_value, description FROM params WHERE firmware='inav' "
                       "AND version='9.1.0' AND default_value IS NOT NULL AND name LIKE 'nav_%' "
                       "AND default_value NOT IN ('ON','OFF','0')").fetchall()
    random.Random(seed).shuffle(rows)
    return [{"id": f"inav-default-{r['name']}", "category": "inav-default",
             "question": f"In iNav 9.1, what is the default value of the CLI setting `{r['name']}`?",
             "answer": r["default_value"], "wrong_if": []} for r in rows[:n]]


def ardupilot_ranges(n: int = 6, seed: int = 11) -> list[dict]:
    con = knowledge._con()
    rows = con.execute("SELECT name, min, max, units FROM params WHERE firmware='ardupilot' AND "
                       "vehicle='Copter' AND version='4.7.1' AND min IS NOT NULL AND max IS NOT NULL "
                       "AND (name LIKE 'ATC_%' OR name LIKE 'INS_HNTCH_%' OR name LIKE 'MOT_%')").fetchall()
    random.Random(seed).shuffle(rows)
    return [{"id": f"ap-range-{r['name']}", "category": "ardupilot-range",
             "question": f"In ArduCopter 4.7, what is the documented maximum of parameter `{r['name']}`?",
             "answer": r["max"], "wrong_if": []} for r in rows[:n]]


def main() -> None:
    qs = bf_default_changes() + inav_defaults() + ardupilot_ranges()
    out = Path(__file__).with_name("questions.json")
    out.write_text(json.dumps(qs, indent=1))
    from collections import Counter
    print(f"{len(qs)} questions -> {out}")
    print(Counter(q["category"] for q in qs))


if __name__ == "__main__":
    main()
