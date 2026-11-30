"""Blackbox doctor: turns analyze_blackbox() measurements into a diagnosis a pilot can act on.

The analyzer measures; this decides. It ranks what it found (what can bring the quad down
first, then what makes it fly badly, then polish), merges measurements that describe one
problem (overshoot and ringing on roll and pitch are one "bounces after flips" problem; a gyro
clip, a >500 deg/s spin and a pinned motor in the same second are one loss-of-control event),
says what each means in plain words, and writes the fixes as CLI for the firmware the log came
from: that version's setting names, the values the log header says the quad flew with, and
the ranges from the settings table for that release.

Pure apart from an optional read-only look at the knowledge index to check setting names and
ranges, so it works on a saved analysis as well as straight after the analyzer.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict, dataclass, field
from typing import Any

# Betaflight's settings tables in the index; a log is checked against its own major.minor release's
from ..fetch import BF_VERSIONS

CLI_FROM = (4, 3)  # the oldest Betaflight the doctor writes CLI for

SEVERITY_ORDER = {"critical": 0, "problem": 1, "minor": 2}

# Within a severity, the order a tuner works in: what can bring it down, then safety config, then
# hardware and noise (no PID change fixes a bent prop), then the tune, then power and balance.
PRIORITY = {"failsafe": 100, "log_cut": 98, "flash_full": 12, "auto_disarm": 97, "loss": 95, "rx_loss": 90, "rescue_sanity": 85,
            "noise": 60, "rpm_telemetry": 58, "overshoot": 50, "propwash": 48, "saturation": 40, "battery": 35,
            "sluggish": 30, "motor_odd": 20, "balance": 18, "roll_pitch": 15, "crash": 10, "old_firmware": 5}


AXES = ("roll", "pitch")


def _priority(issue_id: str) -> int:
    """'loss_0' and 'crash_1' rank as their category."""
    return PRIORITY.get(issue_id, PRIORITY.get(issue_id.rsplit("_", 1)[0], 0))


# ---------------------------------------------------------------------------- model

@dataclass
class Change:
    setting: str
    old: Any
    new: Any


@dataclass
class Fix:
    text: str
    changes: list[Change] = field(default_factory=list)
    after: list[str] = field(default_factory=list)   # CLI lines after the sets (simplified_tuning apply)
    note: str = ""                                    # caution shown after the CLI
    in_plan: bool = True     # False: an alternative, or a change that needs checking first (ESC support)
    cli: list[str] = field(default_factory=list)      # filled in by _finish

    def lines(self) -> list[str]:
        sets = [f"set {c.setting} = {c.new}" for c in self.changes]
        return sets + self.after + ["save"] if sets else []


@dataclass
class Issue:
    id: str
    severity: str           # critical | problem | minor
    title: str
    what: str               # what the log shows, with numbers
    why: str                # what it means for the quad
    causes: list[str] = field(default_factory=list)
    fixes: list[Fix] = field(default_factory=list)
    times_s: list[float] = field(default_factory=list)
    plot: str | None = None  # step_response | spectra | noise_vs_throttle
    confidence: str = "high"
    rank: float = 0.0        # tiebreak within a category, larger first


# ---------------------------------------------------------------------------- firmware

def _vtuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v or "")[:3])


class Firmware:
    """Setting names and the settings table for the firmware a log came from."""

    def __init__(self, meta: dict[str, Any]):
        name = str(meta.get("firmware_name") or meta.get("firmware") or "")
        self.name = name
        self.kind = "betaflight" if "betaflight" in name.lower() else "inav" if "inav" in name.lower() else "other"
        self.version = str(meta.get("firmware_version") or "")
        self.v = _vtuple(self.version)
        self.table = self._table()

    def _table(self) -> str | None:
        # The fixes are written in 4.3+ terms (simplified-tuning sliders, d_min/d_max, the
        # gyro_lpf names); older lines are indexed for lookups but get their values in words.
        if self.kind != "betaflight" or len(self.v) < 2 or self.v[:2] < CLI_FROM:
            return None
        same = [t for t in BF_VERSIONS if _vtuple(t)[:2] == self.v[:2]]
        exact = [t for t in same if _vtuple(t) == self.v[:3]]  # 2026.6.1 has its own table beside 2026.6.2
        return (exact or same or [None])[-1]

    @property
    def label(self) -> str:
        return f"{self.name} {self.version}".strip()

    @property
    def cli(self) -> bool:
        """Whether propwash can write checked CLI for this firmware."""
        return self.table is not None

    @property
    def new_d_names(self) -> bool:
        # 2025.12 renamed D: d_<axis> is now the base and d_max_<axis> the peak (4.3-4.5: d is the peak, d_min the base)
        return self.v >= (2025, 12)

    def d_partner(self, axis: str) -> str:
        return f"d_max_{axis}" if self.new_d_names else f"d_min_{axis}"


class SettingsTable:
    """Read-only lookups in the knowledge index; absent index means unchecked (not refused)."""

    def __init__(self, version: str | None):
        self.version = version
        self.con: sqlite3.Connection | None = None
        if not version:
            return
        try:
            from ..db import DB_PATH
            if DB_PATH.is_file():
                self.con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)
                if not self.con.execute("SELECT 1 FROM params WHERE firmware='betaflight' AND version=? LIMIT 1",
                                        (version,)).fetchone():
                    self.con.close()
                    self.con = None
        except Exception:  # noqa: BLE001 - no index, no checking
            self.con = None

    @property
    def available(self) -> bool:
        return self.con is not None

    def check(self, setting: str, value: Any) -> str | None:
        """None if the setting exists in this release and the value is allowed, else why not."""
        if self.con is None:
            return None
        row = self.con.execute("SELECT min, max, allowed FROM params WHERE firmware='betaflight' AND version=? "
                               "AND name=?", (self.version, setting)).fetchone()
        if row is None:
            return f"{setting} doesn't exist in Betaflight {self.version}"
        lo, hi, allowed = row
        try:
            allowed = json.loads(allowed) if allowed else None
        except (TypeError, ValueError):
            allowed = None
        if isinstance(allowed, list) and isinstance(value, str) and value not in allowed:
            return f"{value} isn't an allowed value of {setting}"
        if isinstance(value, (int, float)) and lo is not None and hi is not None and not float(lo) <= value <= float(hi):
            return f"{setting} = {value} is outside {lo}..{hi}"
        return None

    def default(self, setting: str) -> float | None:
        if self.con is None:
            return None
        row = self.con.execute("SELECT default_value FROM params WHERE firmware='betaflight' AND version=? AND name=?",
                               (self.version, setting)).fetchone()
        try:
            return float(row[0]) if row and row[0] is not None else None
        except ValueError:
            return None

    def close(self) -> None:
        if self.con is not None:
            self.con.close()


# ---------------------------------------------------------------------------- helpers

def _flat(settings: dict[str, Any]) -> dict[str, Any]:
    return {k: v for g in (settings or {}).values() if isinstance(g, dict) for k, v in g.items()}


def mmss(t: float | None) -> str:
    if t is None:
        return "?"
    t = max(0.0, float(t))
    return f"{int(t // 60)}:{int(t % 60):02d}"


def _num(x: Any) -> float | None:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _scale(v: Any, pct: float, lo: int = 0, hi: int = 250) -> int | None:
    n = _num(v)
    return None if n is None else int(max(lo, min(hi, round(n * (1 + pct / 100)))))


def _clip(v: float, lo: int, hi: int) -> int:
    return int(max(lo, min(hi, round(v))))


def _axes_text(axes: list[str]) -> str:
    return " and ".join(axes)


def _pid(S: dict, axis: str, term: int) -> float | None:
    v = S.get(f"{axis}PID")
    return _num(v[term]) if isinstance(v, list) and len(v) > term else None


def _per_axis(S: dict, key: str, axis: str) -> float | None:
    v = S.get(key)
    i = {"roll": 0, "pitch": 1, "yaw": 2}[axis]
    return _num(v[i]) if isinstance(v, list) and len(v) > i else None


def _sliders_on(S: dict) -> bool:
    return (_num(S.get("simplified_pids_mode")) or 0) > 0 and "simplified_d_gain" in S


def sliders_drive_pids(S: dict, table: SettingsTable) -> bool:
    """Whether the logged PIDs are what the sliders compute (simplified_tuning.c). If the pilot typed PIDs in
    by hand since, `simplified_tuning apply` would throw those away, so fixes then go to the gains directly."""
    if not _sliders_on(S):
        return False

    def g(k: str) -> float:
        return (_num(S.get(k)) or 100) / 100

    for ax in AXES:
        pitch = ax == "pitch"
        for term, name, gain in (
                (0, f"p_{ax}", g("simplified_pi_gain") * (g("simplified_pitch_pi_gain") if pitch else 1)),
                (2, f"d_{ax}", g("simplified_d_gain") * (g("simplified_pitch_d_gain") if pitch else 1))):
            dflt, have = table.default(name), _pid(S, ax, term)
            if dflt is None or have is None:
                continue
            if abs(int(dflt * g("simplified_master_multiplier") * gain) - have) > 1:
                return False
    return True


# ---------------------------------------------------------------------------- the doctor

class _Doctor:
    def __init__(self, r: dict[str, Any]):
        self.r = r
        self.m = r.get("metadata") or {}
        self.S = _flat(self.m.get("settings") or {})
        self.fw = Firmware(self.m)
        self.issues: list[Issue] = []
        self.healthy: list[str] = []
        self.tips: list[dict[str, Any]] = []   # better logs next time
        self.table = SettingsTable(self.fw.table)
        self.sliders = sliders_drive_pids(self.S, self.table)
        self.fly = _num(self.m.get("in_flight_s")) or 0.0
        self.flew = not any(f.get("area") == "flight" for f in r.get("findings") or []) and self.fly >= 5
        self.an = r.get("anomalies") or {}
        self.avail = r.get("availability") or {}

    # -- shared fix builders ----------------------------------------------------------------

    def _bidir_on(self) -> bool | None:
        v = self.S.get("dshot_bidir")
        return None if v is None else bool(v)

    def more_d(self, axes: list[str], pct: int, why: str) -> Fix:
        """Raise D on the axes by pct: the Damping slider(s) when sliders drive the PIDs, else the raw gains."""
        S, fw = self.S, self.fw
        txt = f"Add about {pct}% more D (damping) on {_axes_text(axes)}{why}."
        if not fw.cli:
            parts = []
            for ax in axes:
                d = _pid(S, ax, 2)
                if d:
                    parts.append(f"{ax} D {d:.0f} → {_scale(d, pct)}")
            return Fix(txt + (f" ({', '.join(parts)})" if parts else ""))
        if self.sliders:
            dg = _num(S.get("simplified_d_gain")) or 100
            pg = _num(S.get("simplified_pitch_d_gain")) or 100
            if set(axes) == {"roll", "pitch"}:
                ch = [Change("simplified_d_gain", int(dg), _clip(dg * (1 + pct / 100), 0, 200))]
            elif axes == ["pitch"]:
                ch = [Change("simplified_pitch_d_gain", int(pg), _clip(pg * (1 + pct / 100), 0, 200))]
            else:  # roll only: raise the Damping slider and give pitch the same back through its ratio slider
                ch = [Change("simplified_d_gain", int(dg), _clip(dg * (1 + pct / 100), 0, 200)),
                      Change("simplified_pitch_d_gain", int(pg), _clip(pg / (1 + pct / 100), 0, 200))]
            return Fix(txt + " In the Configurator that's the Damping slider"
                       + (" (and Pitch Damping down so pitch stays put)" if axes == ["roll"] else "")
                       + "; in the CLI:", ch, ["simplified_tuning apply"])
        ch = []
        for ax in axes:
            for name, val in ((f"d_{ax}", _pid(S, ax, 2)), (fw.d_partner(ax), _per_axis(S, "d_max" if fw.new_d_names
                                                                                         else "d_min", ax))):
                new = _scale(val, pct)
                if val is not None and new is not None and new != val:
                    ch.append(Change(name, int(val), new))
        return Fix(txt + (" The PIDs on this quad aren't the slider values, so raise the gains directly:"
                          if _sliders_on(S) else " Raise the gains directly:"), ch)

    def less_p(self, axes: list[str], pct: int, why: str) -> Fix:
        S, fw = self.S, self.fw
        txt = f"Lower P about {pct}% on {_axes_text(axes)}{why}."
        if not fw.cli:
            parts = [f"{ax} P {p:.0f} → {_scale(p, -pct)}" for ax in axes if (p := _pid(S, ax, 0))]
            return Fix(txt + (f" ({', '.join(parts)})" if parts else ""))
        if self.sliders:
            key = "simplified_pitch_pi_gain" if axes == ["pitch"] else "simplified_pi_gain"
            cur = _num(S.get(key)) or 100
            return Fix(txt + " That's the Tracking slider (P and I together); in the CLI:",
                       [Change(key, int(cur), _clip(cur * (1 - pct / 100), 0, 200))], ["simplified_tuning apply"])
        ch = [Change(f"p_{ax}", int(p), _scale(p, -pct)) for ax in axes if (p := _pid(S, ax, 0))]
        return Fix(txt, ch)

    def enable_rpm_filter(self) -> Fix:
        f = Fix("Turn on bidirectional DShot so the RPM filter can run. It removes motor noise at the exact motor "
                "frequencies, which lets every other filter be lighter (less delay, better prop wash). Needs ESC "
                "firmware with RPM telemetry (Bluejay, AM32 or BLHeli_32) and motor_poles set to the magnet count "
                "of your motors (14 on most 22xx/23xx).", in_plan=False,
                note="If the ESCs can't send telemetry, Betaflight refuses to arm (RPMFILTER) until it's back OFF.")
        if self.fw.cli and self.S.get("dshot_bidir") is not None:
            f.changes = [Change("dshot_bidir", "OFF", "ON")]
        return f

    # -- health: things that can bring it down -------------------------------------------------

    def health(self) -> None:
        an = self.an
        fs = an.get("failsafe")
        if isinstance(fs, list) and fs:
            rescue = any(str(x.get("phase")) in ("GPS_RESCUE", "AUTOPILOT") for x in fs)
            self.issues.append(Issue(
                "failsafe", "critical", f"Radio failsafe {len(fs)} time{'s' if len(fs) > 1 else ''}",
                "Betaflight lost the radio link long enough to go into failsafe "
                + ", ".join(f"at {mmss(x.get('t_s'))} for {x.get('duration_s', 0):.1f} s ({x.get('phase')})"
                            for x in fs[:4]) + ".",
                "In failsafe the quad either drops, lands or flies home on its own" +
                (" (here GPS Rescue took over)" if rescue else "") + ". Unless you switched the radio off on purpose, "
                "the link isn't reliable at the range or in the spot you were flying.",
                ["Receiver antennas: damaged, shielded by carbon or the battery, or both pointing the same way",
                 "Flying behind obstacles or past the link's range (check the RSSI/LQ in your OSD)",
                 "Receiver wiring or a brownout of the receiver's power",
                 "Low transmit power or a wrong packet rate on the radio side"],
                [Fix("Check the receiver antennas: undamaged, out in the clear, mounted at 90° to each other (diversity) "
                     "and away from carbon and the battery."),
                 Fix("Show link quality (LQ) and RSSI on the OSD and add a warning so you see the link fading before it "
                     "drops."),
                 Fix("Bench-test failsafe: props off, arm, switch the radio off and confirm the quad does what you expect "
                     "(Failsafe tab, Stage 2 procedure).")],
                times_s=[x.get("t_s") for x in fs[:8]], rank=10))
        rx = an.get("rx_signal_lost")
        if isinstance(rx, dict) and rx.get("episodes") and not fs:
            self.issues.append(Issue(
                "rx_loss", "problem", f"Radio link dropped out {rx['episodes']} time{'s' if rx['episodes'] > 1 else ''}",
                f"No valid radio packets for {rx.get('total_s', 0):.2f} s in total "
                f"(first at {', '.join(mmss(t) for t in rx.get('first_times_s', [])[:3])}). Short enough that failsafe "
                "stage 1 held the last stick positions.",
                "Each drop is a moment with no control; longer ones become failsafes.",
                ["Antenna placement or damage", "Range or obstacles", "Receiver power or wiring"],
                [Fix("Check the receiver antennas and their placement, and watch LQ/RSSI on the OSD.")],
                times_s=rx.get("first_times_s", [])[:5], rank=5))
        self._log_end()
        self._events()
        if not fs and not (isinstance(rx, dict) and rx.get("episodes")) and self.flew and "failsafe" not in an \
                and isinstance(an.get("modes_pct_time"), dict):
            self.healthy.append("Radio link held the whole flight: no dropouts or failsafes.")

    def _log_end(self) -> None:
        le = self.an.get("log_end") or {}
        if not le:
            return
        in_air = (le.get("motors_above_idle_pct_at_end") or 0) > 15
        reason = le.get("disarm_reason")
        modes = set(le.get("modes_at_end") or ())
        autoland = modes & {"GPSRESCUE", "ALTHOLD", "POSHOLD", "AUTOPILOT"} or (
            le.get("failsafe_phase_at_end") in ("GPS_RESCUE", "AUTOPILOT", "LANDING", "LANDED"))
        end_t = self.m.get("duration_s")
        fb = _num(self.m.get("file_bytes"))
        # a flash dump the size of a flash chip whose last log just stops: the chip filled up mid-flight
        flash_full = bool(self.m.get("last_log_in_file")) and fb is not None and any(
            0.97 * 2 ** k <= fb <= 2 ** k for k in range(20, 28))
        if le.get("clean") is False and in_air and self.flew and flash_full:
            f = Fix("Erase the flash before each session (Blackbox tab → Erase flash), or log at a lower rate to fit "
                    "more flight in.")
            self.issues.append(Issue(
                "flash_full", "minor", "Logging stopped: the flash chip filled up",
                f"The log ends mid-flight, and the file is the size of a full {round(fb / 2 ** 20)} MB flash chip.",
                "The quad kept flying; only the recording stopped, so the end of this flight isn't in the log.",
                ["Flash not erased since earlier flights", "High logging rate for the chip size"], [f],
                times_s=[end_t] if end_t else [], rank=1))
            return
        if le.get("clean") is False and in_air and self.flew:
            self.issues.append(Issue(
                "log_cut", "critical", "The log stops mid-flight",
                "Logging ended without the normal end-of-log marker while the motors were still well above idle.",
                "The flight controller lost power or stopped while flying. If the quad didn't simply crash at that "
                "moment, it browned out or the battery came loose.",
                ["Battery connector or lead came loose / XT60 worn (check for a loose or hot plug)",
                 "Brownout: a short or a weak BEC dragged the FC's supply down",
                 "A crash hard enough to pull the battery",
                 "SD card or flash stopped accepting data (then only the recording stopped)"],
                [Fix("Check the XT60 and battery lead for looseness or melted plastic, and the strap holds the pack."),
                 Fix("Look for frayed or pinched wires and loose solder joints at the FC and ESC power pads."),
                 Fix("If the quad actually flew on after this, it was the recording: erase the flash or try another SD "
                     "card.")],
                times_s=[end_t] if end_t else [], rank=9))
            return
        if reason in ("SWITCH", "STICKS") and le.get("clean"):
            self.healthy.append("Clean end: you disarmed it yourself.")
            return
        if reason in ("LANDING", "GPS_RESCUE") and autoland:
            self.healthy.append(f"Automatic landing worked: it disarmed on touchdown ({reason}).")
            return
        if reason in ("FAILSAFE", "RUNAWAY_TAKEOFF", "CRASH_PROTECTION", "CRASHFLIP", "LANDING", "GPS_RESCUE") and (
                in_air or reason in ("FAILSAFE", "RUNAWAY_TAKEOFF")):
            causes = {
                "RUNAWAY_TAKEOFF": ["Motor order or spin direction wrong (Motors tab: check 1-4 and direction)",
                                    "Props on the wrong motors / wrong way round",
                                    "Board orientation set wrong for how the FC is mounted"],
                "FAILSAFE": ["The radio link was lost (see the failsafe finding)"],
                "CRASH_PROTECTION": ["crash_recovery = DISARM turned a hard knock into a disarm"],
                "LANDING": [("Landing detection fired on a bump or throttle chop while still flying "
                             "(landing_disarm_threshold too low)")],
                "GPS_RESCUE": ["GPS Rescue's sanity checks disarmed it (no progress home, lost GPS, flyaway)"],
                "CRASHFLIP": ["Disarmed from crash-flip (turtle) mode"],
            }[reason]
            fixes = []
            thr = _num(self.S.get("landing_disarm_threshold"))
            if reason == "LANDING" and thr and self.fw.cli:
                fixes.append(Fix("Make landing detection less sensitive:",
                                 [Change("landing_disarm_threshold", int(thr), _clip(thr * 1.5, 0, 250))]))
            if reason == "RUNAWAY_TAKEOFF":
                fixes.append(Fix("Props off, then check motor order and direction in the Motors tab and the board "
                                 "orientation in Configuration before flying again."))
            if reason == "FAILSAFE":
                fixes.append(Fix("Fix the radio link first (antennas, range), then confirm the failsafe procedure."))
            self.issues.append(Issue(
                "auto_disarm", "critical", f"It disarmed itself in the air ({reason})",
                f"The flight ended with an automatic disarm ({reason}) while the motors were working at "
                f"{le.get('motors_above_idle_pct_at_end', 0):.0f}% above idle"
                + (f" with {', '.join(sorted(modes))} on" if modes - {"AIRMODE"} else "") + ".",
                "A disarm in the air drops the quad out of the sky.", causes, fixes,
                times_s=[end_t] if end_t else [], rank=8))

    def _events(self) -> None:
        """Group gyro clipping, uncommanded spins and a lone pinned motor into loss-of-control events."""
        an = self.an
        marks: list[tuple[float, str, Any]] = []
        for src in ("gyro", "gyro_unf"):
            for t in ((an.get("gyro_clipping") or {}).get(src) or {}).get("first_times_s") or []:
                marks.append((t, "clip", None))
        for e in an.get("uncommanded_motion") or []:
            marks.append((e["t_s"], "spin", e))
        for e in an.get("single_motor_pinned") or []:
            marks.append((e["t_s"], "pinned", e))
        if not marks:
            return
        impacts = sorted((an.get("accel") or {}).get("impact_times_s") or [])
        marks.sort(key=lambda x: x[0])
        groups: list[list[tuple[float, str, Any]]] = []
        for mk in marks:
            if groups and mk[0] - groups[-1][-1][0] <= 1.5:
                groups[-1].append(mk)
            else:
                groups.append([mk])
        end_t = _num(self.m.get("duration_s"))
        for gi, g in enumerate(groups[:4]):
            t0, t1 = g[0][0], g[-1][0]
            hit_before = [t for t in impacts if t0 - 1.0 <= t <= t0 + 0.15]
            hit_after = [t for t in impacts if t0 + 0.15 < t <= t1 + 2.0]
            # after an impact a motor at 100% and a tumbling gyro are the crash, not its cause
            pre = [x for x in g if not hit_after or x[0] < hit_after[0]] or g[:1]
            kinds = {k for _, k, _ in pre}
            spins = [x for _, k, x in pre if k == "spin"]
            pinned = [x for _, k, x in pre if k == "pinned"]
            spin_ms = max((s["duration_ms"] for s in spins), default=0)
            near_end = end_t is not None and end_t - t1 < 6
            seen = []
            if not spins and not pinned and "clip" not in kinds:
                continue
            if spins:
                seen.append(f"rotated over 500°/s against your sticks for {spin_ms:.0f} ms")
            if "clip" in kinds:
                seen.append("maxed out the gyro (±2000°/s)")
            if pinned:
                seen.append(f"drove motor {pinned[0]['motor']} to 100% while the others were below half "
                            f"for {pinned[0]['duration_ms']:.0f} ms")
            what = f"At {mmss(t0)} the quad " + ", ".join(seen[:-1]) + (" and " if len(seen) > 1 else "") + seen[-1] + "."
            # a gyro spike with an impact right behind it is the collision itself
            if not hit_before and hit_after and hit_after[0] - t0 <= 0.5 and not pinned and spin_ms < 80:
                hit_before = hit_after[:1]
            if hit_before:
                what += f" An impact registered at {mmss(hit_before[0])}."
                self.issues.append(Issue(
                    f"crash_{gi}", "minor", f"Crash at {mmss(t0)}" + (" (ended the flight)" if near_end else ""),
                    what, "It hit something first and the tumble followed: a collision, not a fault in the quad.",
                    ["Gate, branch or ground strike"],
                    [Fix("After a crash, check props for chips and the motors for grit or a bent shaft before the "
                         "next pack: damage there shows up as noise and vibration in the next log.")],
                    times_s=[t0], rank=1))
                continue
            if hit_after:
                what += f" It hit something {hit_after[0] - t0:.1f} s later."
            if pinned:
                title, sev = f"Lost control at {mmss(t0)}: motor {pinned[0]['motor']} pinned", "critical"
                why = ("The flight controller asked one motor for everything it had while the quad spun out. That's "
                       "the classic signature of that motor losing sync (desync), a prop coming off, or the motor/ESC "
                       "failing.")
                causes = [(f"Motor {pinned[0]['motor']} desync (ESC lost track of the motor, often on a hard "
                           "throttle punch or chop)"), f"Prop on motor {pinned[0]['motor']} broken, loose or thrown",
                          f"Motor {pinned[0]['motor']} or its ESC damaged (bad bearing, shorted winding, burnt FET)",
                          "A collision too light to register as an impact"]
                fixes = [Fix(f"Spin motor {pinned[0]['motor']} by hand (gritty, notchy or loose?), check its prop and "
                             "nut, and its three wires and solder joints."),
                         Fix("If it's a desync: update the ESC firmware (Bluejay/AM32), raise the ESC's startup/rampup "
                             "power or motor timing slightly, and avoid very low idle.")]
            elif spin_ms < 80 and "clip" not in kinds:
                title, sev = f"Brief uncommanded flick at {mmss(t0)}", "minor"
                why = ("For a split second the quad rotated somewhere you didn't steer it. Once is usually a light "
                       "touch on something; if it repeats, look at the hardware.")
                causes = ["Brushed a branch, gate or flag", "Momentary motor desync", "Hard prop wash on a dive"]
                fixes = [Fix("Check the DVR at this moment. If it repeats without contact, check props and motors.")]
            else:
                title = f"Lost control at {mmss(t0)}" + (" (ended the flight)" if near_end and hit_after else "")
                sev = "critical"
                why = ("The quad rotated hard in a direction you didn't command. If you didn't clip anything just "
                       "before this, something on the quad gave out for a moment.")
                causes = ["Clipped a gate, branch or prop strike too light to register as an impact",
                          "Momentary motor desync", "A prop loose or damaged", "Severe prop wash on a hard dive"]
                fixes = [Fix("Watch the DVR at this time: if you touched something, it was a collision. If not, check "
                             "every prop, spin each motor by hand and look at the motor wires.")]
            self.issues.append(Issue(f"loss_{gi}", sev, title, what, why, causes, fixes, times_s=[t0],
                                     rank=7 - gi * 0.1))

    # -- tune -------------------------------------------------------------------------------------

    def tune(self) -> None:
        sr = self.r.get("step_response") or {}
        S = self.S
        over, ring, low_conf = {}, {}, []
        for ax in AXES:
            a = sr.get(ax) or {}
            if "overshoot_pct" not in a or (a.get("windows_used") or 0) < 4:
                continue
            if a["windows_used"] < 10:
                low_conf.append(ax)
            if a["overshoot_pct"] > 20:
                over[ax] = a["overshoot_pct"]
            if a.get("ringing_crossings", 0) >= 3 and a["overshoot_pct"] > 5:
                ring[ax] = a["ringing_crossings"]
        axes = [ax for ax in AXES if ax in over or ax in ring]
        dterm_hf = [((self.r.get("dterm_noise") or {}).get(ax) or {}).get("rms_above_100hz") for ax in AXES]
        dterm_noisy = any((x or 0) > 1.5 for x in dterm_hf)
        self.d_pct = 0      # D raise the plan settles on, shared with prop wash
        if axes:
            worst = max(over.values(), default=20)
            pct = 10 if worst < 30 else 15 if worst < 40 else 20
            if ring:
                pct += 5
            what = "; ".join(
                f"{ax}: {over[ax]:.0f}% overshoot" + (f", rings {ring[ax]} times" if ax in ring else "")
                if ax in over else f"{ax}: rings {ring[ax]} times" for ax in axes)
            ff = S.get("ff_weight") or S.get("feedforward_weight")
            ff_hi = isinstance(ff, list) and max(ff[:2]) >= 150
            causes = ["P (and feedforward) strong relative to D: the loop is under-damped",
                      "D lowered or filtered heavily to keep motors cool"]
            if ff_hi:
                causes.append(f"Feedforward is high ({ff[0]}/{ff[1]}): it overshoots on fast stick moves on its own")
            dg = _num(S.get("simplified_d_gain"))
            hot_note = "Feel the motors after a 1-minute flight: warm is fine, too hot to touch is not."
            fixes = []
            if dterm_noisy or (dg or 0) >= 150:
                fixes.append(self.less_p(axes, 10, " (D is already " + ("noisy" if dterm_noisy else "high")
                                         + ", so take it from P instead)"))
                alt = self.more_d(axes, pct, " once the noise is sorted")
            else:
                fixes.append(self.more_d(axes, pct, ", the most direct cure for overshoot"))
                self.d_pct = pct
                alt = self.less_p(axes, 10, " instead if the motors come down hot after that")
            fixes[0].note = hot_note
            alt.in_plan = False
            fixes.append(alt)
            self.issues.append(Issue(
                "overshoot", "problem" if worst >= 25 or ring else "minor",
                "Bounces back after flips and rolls" if ring else "Overshoots after flips and rolls",
                f"Step response {what}. A clean tune lands within about 10% and settles without bouncing.",
                "After a snap move the quad goes past where you stopped the sticks and swings back. You feel it as "
                "bounce-back at the end of flips and rolls, and it shows as wobble in footage.",
                causes, fixes, plot="step_response", confidence="low" if set(axes) <= set(low_conf) else "high",
                rank=worst / 10))
        else:
            ok = [f"{ax} {sr[ax]['overshoot_pct']:.0f}%" for ax in AXES
                  if (sr.get(ax) or {}).get("overshoot_pct") is not None and (sr[ax].get("windows_used") or 0) >= 4]
            if ok:
                self.healthy.append(f"Step response is clean (overshoot {', '.join(ok)}, no ringing).")
        slow = [ax for ax in AXES if (a := sr.get(ax) or {}).get("peak") and a["peak"] < 1.0
                and (a.get("latency_ms_50pct") or 0) > 40 and ax not in axes]
        if slow:
            f = Fix("Raise the Tracking slider (P and I) about 10%, or feedforward if it feels late on stick input.")
            if self.fw.cli and self.sliders:
                cur = _num(S.get("simplified_pi_gain")) or 100
                f.changes = [Change("simplified_pi_gain", int(cur), _clip(cur * 1.1, 0, 200))]
                f.after = ["simplified_tuning apply"]
            self.issues.append(Issue(
                "sluggish", "minor", "Sluggish response",
                f"{_axes_text(slow).capitalize()} takes {max(sr[a]['latency_ms_50pct'] for a in slow):.0f} ms to get "
                "halfway to where the sticks asked and never overshoots.",
                "It feels soft or late. Normal on heavy cinematic builds; on a 5-inch freestyle quad it's under-tuned.",
                ["P and feedforward low for this build", "D high relative to P"], [f], plot="step_response", rank=1))
        rp = [((sr.get(ax) or {}).get("peak")) for ax in AXES]
        if all(rp) and abs(rp[0] - rp[1]) > 0.15 and not axes:
            self.issues.append(Issue(
                "roll_pitch", "minor", "Roll and pitch feel different",
                f"Step response peaks: roll {rp[0]:.2f}, pitch {rp[1]:.2f}.",
                "Pitch carries more inertia on most frames, so a small gap is normal; a big one means the pitch "
                "ratio sliders don't suit this frame.", ["Pitch:roll ratio not matched to the frame"],
                [Fix("Adjust Pitch Damping / Pitch Tracking (simplified_pitch_d_gain / simplified_pitch_pi_gain) until "
                     "both axes look alike.")], plot="step_response", rank=0.5))
        self._propwash()

    def _propwash(self) -> None:
        pw = self.r.get("propwash") or {}
        ratio, rms = _num(pw.get("ratio")), _num(pw.get("rms_after_chops"))
        if ratio is None or rms is None:
            return
        if not (ratio > 2 and rms > 5):
            if (pw.get("throttle_chops") or 0) >= 3:
                self.healthy.append(f"Prop wash is under control ({ratio:.1f}x cruise after "
                                    f"{pw['throttle_chops']} throttle chops).")
            return
        S, fw = self.S, self.fw
        bidir = self._bidir_on()
        fixes: list[Fix] = []
        if bidir is False:
            fixes.append(self.enable_rpm_filter())
        pct = max(self.d_pct, 15 if ratio > 5 else 10)
        if self.d_pct:
            fixes.append(Fix(f"The extra D from the overshoot fix (+{self.d_pct}%) is also the main software cure for "
                             "prop wash, so start there."))
        else:
            fixes.append(self.more_d(list(AXES), pct, ": D is what damps the wobble in dirty air"))
            self.d_pct = pct
        dyn = _num(S.get("dyn_idle_min_rpm"))
        if bidir and dyn is not None and dyn < 25:
            f = Fix("Turn on dynamic idle so the motors keep enough RPM to grip the air when you chop throttle. "
                    "Betaflight's guide: 30-40 (3000-4000 RPM) for a typical 5-inch, less for 7-inch, more for small "
                    "quads.")
            if fw.cli:
                f.changes = [Change("dyn_idle_min_rpm", int(dyn), 30)]
            fixes.append(f)
        delays = [((self.r.get("gyro_noise") or {}).get(ax) or {}).get("filter_delay_ms") for ax in AXES]
        filt = [((((self.r.get("gyro_noise") or {}).get(ax) or {}).get("filtered") or {}).get("rms_above_50hz"))
                for ax in AXES]
        if all(delays) and all(x is not None for x in filt) and sum(delays) / 2 > 2.5 and max(filt) < 1.5:
            fixes.append(self._lighter_filters(sum(delays) / 2))
        fixes.append(Fix("Hardware helps too: stiffer props with more pitch hold the air better, and a quad that's "
                         "light for its motors recovers faster."))
        sev = "problem" if ratio > 4 or rms > 7 else "minor"
        hz = pw.get("dominant_hz")
        self.issues.append(Issue(
            "propwash", sev, "Prop wash wobble when you chop the throttle",
            f"After {pw.get('throttle_chops')} throttle chops the quad wobbles {ratio:.1f}x more than in normal "
            f"cruise ({rms:.1f} °/s RMS" + (f", around {hz:.0f} Hz" if hz else "") + ").",
            "When you drop throttle into your own turbulent air (dives, split-S, sharp turns), the props lose grip "
            "and the quad shakes. Some prop wash is physics; this much is worth tuning.",
            ["Not enough D to damp it", "Filter delay making the PID react late",
             "Motors slowing too far at low throttle" + (" (dynamic idle is off)" if not dyn else "")],
            fixes, rank=ratio))

    def _lighter_filters(self, delay: float) -> Fix:
        S = self.S
        f = Fix(f"The filters add ~{delay:.1f} ms of delay while the gyro is already clean, so there's room to "
                "filter less: move the gyro filter slider up a step (+20).",
                note="Check motor temperature after.", in_plan=False)
        if self.fw.cli and S.get("simplified_gyro_filter"):
            cur = _num(S.get("simplified_gyro_filter_multiplier")) or 100
            f.changes = [Change("simplified_gyro_filter_multiplier", int(cur), _clip(cur + 20, 10, 200))]
            f.after = ["simplified_tuning apply"]
        return f

    # -- noise ------------------------------------------------------------------------------------

    def noise(self) -> None:
        gn = self.r.get("gyro_noise") or {}
        nvt = self.r.get("noise_vs_throttle") or {}
        unf = [((gn.get(ax) or {}).get("unfiltered") or {}).get("rms_above_50hz") for ax in AXES]
        flt = [((gn.get(ax) or {}).get("filtered") or {}).get("rms_above_50hz") for ax in AXES]
        unf = [x for x in unf if x is not None]
        flt = [x for x in flt if x is not None]
        dterm = [((self.r.get("dterm_noise") or {}).get(ax) or {}).get("rms_above_100hz") for ax in AXES]
        dterm = [x for x in dterm if x is not None]
        mot_hf = (self.r.get("motors") or {}).get("hf_noise_rms_pct_above_100hz") or []
        raw_hi = bool(unf) and sum(unf) / len(unf) > 20
        filt_hi = bool(flt) and sum(flt) / len(flt) > 3
        hot = (bool(dterm) and sum(dterm) / len(dterm) > 2) or (bool(mot_hf) and max(mot_hf) > 3)
        mh = nvt.get("motor_harmonics") or {}
        frac = (mh.get("energy_fraction_near_1x_2x_3x") or {}).get("filtered")
        base = mh.get("fraction_if_noise_were_uniform")
        leaks = frac is not None and base is not None and frac > max(2 * base, 0.4) and self._bidir_on()
        fixed = [p for p in nvt.get("fixed_frequency_peaks") or []]
        one_axis = len(unf) == 2 and max(unf) > 10 and max(unf) > 3 * min(unf)
        if not (raw_hi or filt_hi or hot or leaks):
            if flt:
                self.healthy.append(f"Filtering is doing its job: {sum(flt) / len(flt):.1f} °/s of noise left after "
                                    "the filters.")
            return
        bits = []
        if unf:
            bits.append(f"{sum(unf) / len(unf):.0f} °/s RMS of vibration above 50 Hz reaches the gyro"
                        + (f" (mostly on {AXES[unf.index(max(unf))]}: {max(unf):.0f} vs {min(unf):.0f})"
                           if one_axis else ""))
        if flt:
            bits.append(f"{sum(flt) / len(flt):.1f} °/s is left after filtering")
        if dterm:
            bits.append(f"D-term noise {max(dterm):.1f}% of motor range")
        worst = nvt.get("noisiest_throttle_pct")
        what = "; ".join(bits) + (f". Worst around {worst:.0f}% throttle." if worst else ".")
        causes, fixes = [], []
        tracking = "motor" in str((nvt.get("throttle_tracking") or {}).get("verdict", ""))
        if raw_hi or one_axis:
            if one_axis:
                causes.append(f"Something loose or cracked that vibrates along the {AXES[unf.index(max(unf))]} axis: "
                              "an arm, the FC stack, the camera or a strap")
            if tracking:
                causes.append("Props or motors: chipped/bent prop, prop not balanced, bent motor shaft, worn bearings")
            for p in fixed[:2]:
                causes.append(f"A frame resonance near {p['hz']:.0f} Hz (doesn't move with throttle): a loose screw, "
                              "arm or antenna")
            if not causes:
                causes.append("Props, motors, or loose frame hardware")
            fixes.append(Fix("Mechanical first: swap in fresh props, spin each motor by hand (any grit or wobble?), "
                             "tighten the frame and stack screws, and check nothing (antenna, strap, wires) touches "
                             "the FC or props. Filters can only hide so much before their delay hurts the tune."))
        if self._bidir_on() is False:
            fixes.append(self.enable_rpm_filter())
            causes.append("The RPM filter is off (bidirectional DShot disabled)")
        if leaks:
            causes.append(f"Motor noise getting past the RPM filter ({frac * 100:.0f}% of the filtered noise sits on "
                          "motor harmonics)")
            fixes.append(Fix(f"Check motor_poles matches your motors (it's set to {self.S.get('motor_poles', '?')}; "
                             "count the magnets in the bell) and that RPM telemetry isn't dropping out."))
        if filt_hi or hot:
            f = Fix("Filter a bit more until the hardware is sorted: gyro filter slider down a step (-20)"
                    + (" and the D-term filter slider down a step" if hot else "") + ".",
                    note="More filtering adds delay; once the hardware is fixed, move it back.")
            S = self.S
            if self.fw.cli and S.get("simplified_gyro_filter"):
                cur = _num(S.get("simplified_gyro_filter_multiplier")) or 100
                f.changes.append(Change("simplified_gyro_filter_multiplier", int(cur), _clip(cur - 20, 10, 200)))
                if hot and S.get("simplified_dterm_filter"):
                    curd = _num(S.get("simplified_dterm_filter_multiplier")) or 100
                    f.changes.append(Change("simplified_dterm_filter_multiplier", int(curd), _clip(curd - 20, 10, 200)))
                f.after = ["simplified_tuning apply"]
            fixes.append(f)
        sev = "problem" if raw_hi or filt_hi or hot else "minor"
        title = ("Vibration: the quad is mechanically noisy" if raw_hi else
                 "Noise is getting through the filters" if filt_hi else
                 "Hot-motor risk: noisy D-term" if hot else "Motor noise slipping past the RPM filter")
        self.issues.append(Issue(
            "noise", sev, title, what,
            "Vibration that reaches the PID loop gets amplified by D straight into the motors: hot motors, "
            "jello/wobble in footage, and less room to tune. "
            + ("Hot motors are the first sign; feel them after a hover." if hot else ""),
            causes, fixes, plot="spectra" if not raw_hi else "noise_vs_throttle",
            rank=max(unf or [0]) / 10 + (sum(flt) if flt else 0)))

    # -- motors and power -------------------------------------------------------------------------

    def motors(self) -> None:
        mo = self.r.get("motors") or {}
        sat = _num(mo.get("pct_time_any_at_max"))
        per = mo.get("pct_time_at_max_per_motor") or []
        if sat is not None and sat > 2:
            worst = max(range(len(per)), key=lambda i: per[i]) if per else None
            lopsided = worst is not None and per[worst] > 0.6 * sum(per) and sum(per) > 0
            self.issues.append(Issue(
                "saturation", "problem" if sat > 5 else "minor", "Motors running out of headroom",
                f"At least one motor was at 100% for {sat:.1f}% of the flight"
                + (f", mostly motor {worst + 1} ({per[worst]:.1f}%)" if lopsided else "") + ".",
                "At 100% the flight controller can't correct anything else, so the quad briefly goes where physics "
                "takes it: washouts on punch-outs, wobble or drift in hard moves.",
                ([f"Motor {worst + 1}'s corner is weaker (worn motor, damaged prop) or the weight sits toward it"]
                 if lopsided else []) +
                [("Short bursts on full-throttle punches are normal; more than a few % means the build is short on "
                  "thrust (heavy, small motors, worn pack) or the PIDs are fighting noise")],
                [Fix("Check the motor and prop on the corner that saturates most, and the battery's sag (below).")]
                + ([Fix("If it's the whole quad: a fresher or higher-C pack, more aggressive props, or less weight.")]),
                rank=sat))
        imb = mo.get("imbalance") or {}
        dev = imb.get("deviation_from_avg_pct") or []
        con = imb.get("contrasts_pct") or {}
        if dev and imb.get("consistent_between_halves", True):
            names = {"rear_vs_front": ("rear", "front"), "right_vs_left": ("right", "left"),
                     "diag_m1m4_vs_m2m3": ("motors 1+4", "motors 2+3")}
            k, v = max(con.items(), key=lambda kv: abs(kv[1]), default=(None, 0))
            single = max(range(len(dev)), key=lambda i: abs(dev[i]))
            if abs(dev[single]) >= 10 and abs(dev[single]) > 1.5 * abs(v):
                self.issues.append(Issue(
                    "motor_odd", "minor", f"Motor {single + 1} works {abs(dev[single]):.0f}% "
                                          f"{'harder' if dev[single] > 0 else 'less'} than the others",
                    f"In steady flight motor {single + 1} runs {dev[single]:+.0f}% from the average.",
                    "One corner doing more of the work wears it faster and leaves less headroom on that side.",
                    ["Damaged or different prop on that motor", "That motor is weaker (bearing, magnet, winding)",
                     "Bent arm or motor mount on that corner"],
                    [Fix(f"Swap props between motor {single + 1} and its neighbour and fly again: if the difference "
                         "moves, it's the prop; if not, it's the motor or the arm.")], rank=abs(dev[single]) / 10))
            elif k and abs(v) >= 4.5:
                a, b = names[k]
                harder, easier = (a, b) if v > 0 else (b, a)
                if k == "diag_m1m4_vs_m2m3":
                    why = ("One diagonal pair working harder means the quad is fighting a constant yaw twist.")
                    causes = ["A motor mounted at a slight angle / a twisted arm",
                              "Mismatched or damaged props on one diagonal", "Uneven motor wear"]
                    fx = [Fix("Check every motor sits flat and square on its arm, and that all four props are the same "
                              "model and undamaged.")]
                else:
                    move = {"front": "back", "rear": "forward"}.get(harder, f"toward the {easier}")
                    why = "The centre of gravity sits off the middle of the frame, so those motors carry more weight."
                    causes = [f"Battery or camera shifted toward the {harder}"]
                    if harder == "rear":
                        causes.append("Mostly fast forward flight: the rear props fly in the front props' wash and "
                                      "need more power. That part is aerodynamics, not balance")
                    fx = [Fix(f"Move the battery {move} until the quad balances on its centre, then compare.")]
                self.issues.append(Issue(
                    "balance", "minor", f"{harder.capitalize()} motors work {abs(v) * 2:.0f}% harder than {easier}",
                    f"In steady flight the {harder} motors run {abs(v) * 2:.0f}% higher than the {easier} ones.",
                    why, causes, fx, rank=abs(v) / 10))
            else:
                self.healthy.append("Motors share the load evenly.")
        rpm = mo.get("rpm") or {}
        drops = rpm.get("pct_time_rpm_zero_while_commanded") or []
        if drops and max(drops) > 0.5:
            k = max(range(len(drops)), key=lambda i: drops[i])
            self.issues.append(Issue(
                "rpm_telemetry", "problem", f"RPM telemetry drops out on motor {k + 1}",
                f"Motor {k + 1} reports zero RPM for {drops[k]:.1f}% of the flight while it's clearly being driven.",
                "Each dropout blinds the RPM filter for that motor (noise gets through) and can be a real desync.",
                ["Bidirectional DShot errors: ESC firmware, DShot rate, or signal wire quality",
                 f"Real desyncs on motor {k + 1}", "A bad solder joint on that motor's signal or phase wires"],
                [Fix("Check the ESC runs current Bluejay/AM32/BLHeli_32 firmware with RPM telemetry, try DShot300 if "
                     "you're on DShot600, and reflow that motor's signal and phase joints.")], rank=max(drops)))

    def battery(self) -> None:
        b = self.r.get("battery") or {}
        pc = b.get("per_cell") or {}
        cells = b.get("cells_estimated")
        p1, sag, start = _num(pc.get("v_p1")), _num(b.get("sag_v_per_cell_at_full_throttle")), _num(pc.get("v_start_rest"))
        if p1 is None:
            return
        low, saggy = p1 < 3.3, sag is not None and sag > 0.6
        if not (low or saggy):
            self.healthy.append(f"Battery held up: lowest {p1:.2f} V/cell under load"
                                + (f", {sag:.2f} V/cell sag at full throttle" if sag is not None else "") + ".")
            return
        what = f"The pack dropped to {p1:.2f} V/cell under load"
        if sag is not None:
            what += f" and sagged {sag:.2f} V/cell at full throttle"
        what += f" ({cells}S assumed from the voltage)." if cells else "."
        if start is not None and start < 3.9:
            what += f" It started at {start:.2f} V/cell, so it wasn't a fresh charge, which makes sag look worse."
        self.issues.append(Issue(
            "battery", "problem" if p1 < 3.1 or (sag or 0) > 0.8 else "minor",
            "Battery sags hard" if saggy else "Battery run down too far",
            what,
            "Deep sag costs thrust when you need it (punch-outs, saves), shortens the pack's life, and makes the quad "
            "feel different from start to end of a flight.",
            ["Pack worn out (internal resistance goes up with age and abuse)",
             "Pack too small or low-C for this power level", "Flying it too long into the flight"],
            [Fix("Land when the pack rests around 3.5-3.6 V/cell; set an OSD voltage warning (vbat_warning_cell_voltage) "
                 "so you see it in time."),
             Fix("If a fully charged pack still sags like this, retire it or move to a higher-capacity/C pack.")],
            rank=(3.3 - p1) * 10 + (sag or 0)))

    # -- config and logging --------------------------------------------------------------------------

    def config(self) -> None:
        S, fw = self.S, self.fw
        san = S.get("gps_rescue_sanity_checks")
        if san == 0 and (self.an.get("modes_pct_time") or {}).get("GPSRESCUE"):
            f = Fix("Turn GPS Rescue's sanity checks back on. They disarm the quad if a rescue goes wrong (no progress "
                    "home, lost GPS, flyaway) instead of letting it wander off.")
            if fw.cli:
                f.changes = [Change("gps_rescue_sanity_checks", "RESCUE_SANITY_OFF", "RESCUE_SANITY_FS_ONLY")]
            self.issues.append(Issue(
                "rescue_sanity", "problem", "GPS Rescue sanity checks are off",
                "gps_rescue_sanity_checks is OFF and GPS Rescue was used on this flight.",
                "Without them a rescue that goes wrong (wrong heading estimate, GPS glitch, no progress home) keeps "
                "flying until the battery dies instead of disarming.", ["Turned off for testing and never turned back on"], [f], rank=3))
        if fw.kind == "betaflight" and fw.v and fw.v < (4, 3):
            self.issues.append(Issue(
                "old_firmware", "minor", f"Old firmware ({fw.label})",
                f"This quad runs {fw.label}.",
                "Betaflight 4.3 and later added the simplified tuning sliders, better dynamic notch, dynamic idle "
                "improvements and much better RPM filtering; tunes and fixes here are given as values, not CLI.",
                [], [Fix("Back up with `diff all`, then flash a current release (2026.6) and re-apply your setup "
                         "rather than pasting the old diff.")], rank=0))

    def logging(self) -> None:
        m, an = self.m, self.an
        rate = _num(m.get("log_rate_hz"))
        pid = _num(m.get("pid_rate_hz"))
        gaps = (an.get("timing") or {}).get("gaps_over_4x") or 0
        if rate and rate < 1400 and gaps <= 5 and self.fw.cli and pid:
            denom = max([d for d in (1, 2, 4, 8, 16) if pid / d >= 1500] or [1])  # ~2 kHz from the PID loop
            if rate < pid / denom * 0.9:
                self.tips.append({"text": f"Log faster: this log is {rate:.0f} Hz, so noise above {rate / 2:.0f} Hz "
                                          "can't be seen and folds back into the spectrum. About 2 kHz shows motor "
                                          "noise where it really is (needs a fast SD card or flash).",
                                  "cli": [f"set blackbox_sample_rate = 1/{denom}"]})
        elif rate and rate < 1400 and not self.fw.cli:
            self.tips.append({"text": f"Log faster than {rate:.0f} Hz (about 2 kHz) so motor noise shows up where it "
                                      "really is.", "cli": []})
        if gaps > 5:
            self.tips.append({"text": f"The log has {gaps} gaps: the flash or SD card couldn't keep up. Use a faster card "
                                      "or log at a lower rate (blackbox_sample_rate).", "cli": []})
        if not self.avail.get("gyro_unfiltered"):
            if self.fw.cli:
                self.tips.append({"text": "Log the unfiltered gyro too, so the doctor can tell vibration from "
                                          "filtering problems.", "cli": ["set blackbox_disable_gyrounfilt = OFF"]
                                  if self.fw.v >= (4, 5) else ["set debug_mode = GYRO_SCALED"]})
            else:
                self.tips.append({"text": "Set debug_mode = GYRO_SCALED before logging so the raw gyro is recorded.",
                                  "cli": []})
        if not self.flew:
            self.tips.append({"text": "Fly 1-2 minutes with the moves you want judged: flips and rolls (step "
                                      "response), throttle punches, and chops into dives or split-S (prop wash).",
                              "cli": []})
        elif not (self.r.get("propwash") or {}).get("throttle_chops"):
            self.tips.append({"text": "Add a few hard throttle chops (dives, split-S) next flight so prop wash can be "
                                      "measured.", "cli": []})

    # -- assemble -------------------------------------------------------------------------------

    def run(self) -> dict[str, Any]:
        self.health()
        if self.flew:
            self.tune()
            self.noise()
            self.motors()
            self.battery()
        self.config()
        self.logging()
        return self._finish()

    def _finish(self) -> dict[str, Any]:
        table = self.table
        dropped: list[str] = []
        try:
            for i in self.issues:
                for f in i.fixes:
                    keep = []
                    for c in f.changes:
                        if c.new == c.old:
                            continue
                        problem = table.check(c.setting, c.new)
                        if problem:
                            dropped.append(problem)
                        else:
                            keep.append(c)
                    f.changes = keep
                    if not f.changes:
                        f.after = []
                    f.cli = f.lines()
            for t in self.tips:
                t["cli"] = [ln for ln in t["cli"] if not (ln.startswith("set ") and table.check(
                    ln.split()[1], ln.split("=", 1)[1].strip()))]
            self.issues.sort(key=lambda i: (SEVERITY_ORDER[i.severity], -_priority(i.id), -i.rank))
            plan = self._plan(table, dropped)
        finally:
            table.close()
        return {
            "verdict": self._verdict(),
            "firmware": {"label": self.fw.label, "kind": self.fw.kind, "version": self.fw.version,
                         "settings_table": self.fw.table, "checked": table.available,
                         "cli": self.fw.cli},
            "issues": [{k: v for k, v in asdict(i).items() if k != "rank"} for i in self.issues],
            "healthy": self.healthy,
            "plan": plan,
            "next_log": self.tips,
            "flight": {"in_flight_s": self.fly, "duration_s": self.m.get("duration_s"),
                       "flew": self.flew},
        }

    def _verdict(self) -> dict[str, str]:
        crit = [i for i in self.issues if i.severity == "critical"]
        prob = [i for i in self.issues if i.severity == "problem"]
        minor = [i for i in self.issues if i.severity == "minor"]
        if not self.flew and not crit:
            return {"level": "no_flight", "title": "Not enough flying in this log to judge the tune",
                    "summary": f"Only {self.fly:.0f} s with the throttle up and motors working. "
                               "Fly a minute or two and upload that log."}
        if crit:
            lvl, title = "critical", "Something went wrong on this flight"
        elif prob:
            lvl, title = "problems", "It flies, but it needs work"
        elif minor:
            lvl, title = "minor", "Flying well, with a few things to polish"
        else:
            lvl, title = "healthy", "Healthy: nothing here needs fixing"
        top = crit + prob + minor
        if top:
            summary = f"Fix first: {top[0].title}."
            if len(top) > 1:
                summary += " Then: " + "; ".join(i.title for i in top[1:3]) + "."
        else:
            summary = "Step response, noise, motors and battery all look good in this flight."
        return {"level": lvl, "title": title, "summary": summary}

    def _plan(self, table: SettingsTable, dropped: list[str]) -> dict[str, Any] | None:
        """The CLI of every fix that belongs in a paste-in plan (not alternatives, not changes that need checking
        first), most important issue first; a setting an earlier issue already set keeps that value."""
        if not self.fw.cli:
            return None
        seen: dict[str, Change] = {}
        blocks = []
        for i in self.issues:
            new = [c for f in i.fixes if f.in_plan for c in f.changes if c.setting not in seen]
            if not new:
                continue
            for c in new:
                seen[c.setting] = c
            blocks.append({"issue": i.id, "title": i.title, "changes": [asdict(c) for c in new]})
        if not blocks:
            return None
        lines = [f"# propwash doctor: suggested changes for {self.fw.label}"]
        for b in blocks:
            lines.append(f"# {b['title']}")
            lines += [f"set {c['setting']} = {c['new']}" for c in b["changes"]]
        # sliders only reach the PIDs and filter cutoffs when applied (simplified_tuning.c)
        if any(c.startswith("simplified_") for c in seen):
            lines.append("simplified_tuning apply")
        lines.append("save")
        return {"cli": lines, "blocks": blocks,
                "note": ("Paste into the CLI tab of the Configurator; `save` reboots the FC. "
                         + (f"Names and ranges checked against Betaflight {self.fw.table}'s settings table. "
                            if table.available else "")
                         + "Then fly the same moves and upload the new log to compare."),
                "skipped": dropped}


def diagnose(result: dict[str, Any]) -> dict[str, Any]:
    """Diagnosis of one analyze_blackbox() result (a log, not a multi-log listing)."""
    if not isinstance(result, dict) or "metadata" not in result:
        return {"verdict": {"level": "error", "title": "Nothing to diagnose",
                            "summary": str(result.get("error") if isinstance(result, dict) else result)}}
    return _Doctor(result).run()
