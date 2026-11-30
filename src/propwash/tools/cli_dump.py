"""Analyze a Betaflight or iNav `diff all` / `dump` against the exact firmware.

A diff only lists what differs from defaults, so on its own it says nothing
about the settings a pilot never touched. We resolve every setting against the
settings table for that firmware version (SITL-harvested or source-derived),
which lets us (a) catch settings that don't exist in that version or are out
of range, and (b) reason about the *effective* configuration, then run a set
of conservative, well-established checks.

Box (mode) ids, serial function bits and port identifiers are read from the
same version's source, because they change between releases (2025.12
renumbered the UARTs, for one).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache

from .. import knowledge
from ..paths import SOURCES

HEADER = re.compile(
    r"^#\s*(?P<fw>Betaflight|INAV|Cleanflight|Emuflight)\s*/\s*(?P<target>\S+)(?:\s*\((?P<code>\w+)\))?\s+"
    r"(?P<version>\d+\.\d+\.\d+)(?P<rest>.*)$", re.I | re.M)


@dataclass
class Dump:
    firmware: str | None = None
    version: str | None = None
    target: str | None = None
    build: str | None = None
    board_name: str | None = None
    manufacturer_id: str | None = None
    features: dict[str, bool] = field(default_factory=dict)
    serial: list[dict] = field(default_factory=list)
    aux: list[dict] = field(default_factory=list)
    sets: dict[str, dict[str, str]] = field(default_factory=dict)  # scope -> name -> value
    active: dict[str, int] = field(default_factory=dict)            # profile kind -> index
    commands: dict[str, list[str]] = field(default_factory=dict)    # other commands, raw
    is_full_dump: bool = False


def parse(text: str) -> Dump:
    d = Dump()
    m = HEADER.search(text)
    if m:
        d.firmware = {"inav": "inav"}.get(m["fw"].lower(), m["fw"].lower())
        d.version, d.target = m["version"], m["target"]
        d.build = m["rest"].strip()
    scope = "master"
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        cmd = parts[0].lower()
        if cmd == "set" and "=" in line:
            name, _, value = line[4:].partition("=")
            d.sets.setdefault(scope, {})[name.strip().lower()] = value.strip()
        elif cmd in ("profile", "rateprofile", "control_profile", "battery_profile", "mixer_profile") \
                and len(parts) == 2 and parts[1].isdigit():
            kind = {"profile": "pid_profile", "rateprofile": "rate_profile"}.get(cmd, cmd)
            scope = f"{kind}{parts[1]}"
            d.active[kind] = int(parts[1])  # the last selection in the file is the active one
        elif cmd == "feature" and len(parts) == 2:
            name = parts[1]
            d.features[name.lstrip("-").upper()] = not name.startswith("-")
        elif cmd == "serial" and len(parts) >= 3:
            d.serial.append({"id": parts[1], "mask": int(parts[2]) if parts[2].isdigit() else 0,
                             "bauds": parts[3:]})
        elif cmd == "aux" and len(parts) >= 6:
            d.aux.append({"index": int(parts[1]), "box": int(parts[2]), "channel": int(parts[3]),
                          "range": [int(parts[4]), int(parts[5])]})
        elif cmd == "board_name" and len(parts) > 1:
            d.board_name = parts[1]
        elif cmd == "manufacturer_id" and len(parts) > 1:
            d.manufacturer_id = parts[1]
        else:
            if cmd == "dump" or line.startswith("# dump"):
                d.is_full_dump = True
            d.commands.setdefault(cmd, []).append(line)
    if "# dump" in text[:4000]:
        d.is_full_dump = True
    if not d.firmware:
        d.firmware = "inav" if any(k.startswith(("nav_", "fw_", "platform_type"))
                                    for s in d.sets.values() for k in s) else "betaflight"
    return d


# ------------------------------------------------------------ source-derived tables

def _source_root(firmware: str, version: str) -> str:
    key, _ = knowledge._source_dir(firmware, version)
    return str(SOURCES / key / "src/main")


@lru_cache(maxsize=16)
def box_names(firmware: str, version: str) -> dict[int, str]:
    rel = "msp/msp_box.c" if firmware == "betaflight" else "fc/fc_msp_box.c"
    try:
        text = open(f"{_source_root(firmware, version)}/{rel}").read()
    except OSError:
        return {}
    out = {}
    for line in text.splitlines():
        if line.lstrip().startswith("//"):
            continue
        m = re.search(r'\.boxName\s*=\s*"([^"]+)"\s*,\s*\.permanentId\s*=\s*(\d+)', line)
        if m:
            out[int(m.group(2))] = m.group(1)
    return out


@lru_cache(maxsize=16)
def serial_functions(firmware: str, version: str) -> dict[int, str]:
    try:
        text = open(f"{_source_root(firmware, version)}/io/serial.h").read()
    except OSError:
        return {}
    return {1 << int(b): n for n, b in re.findall(r"FUNCTION_(\w+)\s*=\s*\(1\s*<<\s*(\d+)\)", text)}


def port_name(firmware: str, version: str, ident: str) -> str:
    try:
        i = int(ident)
    except ValueError:
        return ident  # 2025.12+ also accepts names like UART1
    if i == 20:
        return "USB VCP"
    if 30 <= i < 40:
        return f"SOFTSERIAL{i - 29}"
    if 40 <= i < 50:
        return f"LPUART{i - 39}"
    if firmware == "betaflight" and version[:4].isdigit() and int(version.split(".")[0]) >= 2025 and i >= 50:
        return f"UART{i - 50}"  # 2025.12 renumbered: 51 = UART1 (legacy 0.. still accepted)
    return f"UART{i + 1}"


# ------------------------------------------------------------ analysis

def _table(firmware: str, version: str) -> dict[str, dict]:
    con = knowledge._con()
    rows = con.execute("SELECT * FROM params WHERE firmware=? AND version=? AND vehicle=''",
                       (firmware, version)).fetchall()
    return {r["name"]: knowledge._row(r) for r in rows}


def _check_value(p: dict, value: str) -> str | None:
    allowed = p.get("allowed")
    if isinstance(allowed, list) and allowed and p.get("type") not in ("array", "string"):
        if value.upper() not in {str(a).upper() for a in allowed}:
            return f"'{value}' is not one of: {', '.join(map(str, allowed[:25]))}"
        return None
    try:
        v = float(value)
    except ValueError:
        return None
    lo, hi = p.get("min"), p.get("max")
    try:
        if lo is not None and v < float(lo):
            return f"{value} is below the minimum {lo}"
        if hi is not None and v > float(hi):
            return f"{value} is above the maximum {hi}"
    except ValueError:
        return None
    return None


class Effective:
    """Setting lookup that falls back from the dump to the version's defaults."""

    def __init__(self, dump: Dump, table: dict[str, dict]):
        self.dump, self.table = dump, table

    def scope_key(self, name: str) -> str:
        scope = self.table.get(name, {}).get("scope", "master")
        if scope in ("master", "hardware"):
            return "master"
        return f"{scope}{self.dump.active.get(scope, 0)}"

    def get(self, name: str) -> str | None:
        val = self.dump.sets.get(self.scope_key(name), {}).get(name)
        if val is None and self.scope_key(name) == "master":
            val = self.dump.sets.get("master", {}).get(name)
        if val is None:
            val = self.table.get(name, {}).get("default_value")
        return val

    def num(self, name: str) -> float | None:
        v = self.get(name)
        try:
            return float(v) if v is not None else None
        except ValueError:
            return None

    def changed(self, name: str) -> bool:
        return name in self.dump.sets.get(self.scope_key(name), {})

    def board_dependent(self, name: str) -> bool:
        """The default varies with the board or with build options (e.g.
        osd_displayport_device is MSP only in builds with USE_OSD_HD)."""
        extra = self.table.get(name, {}).get("extra") or {}
        return isinstance(extra, dict) and bool(extra.get("board_dependent") or extra.get("target_dependent")
                                                or extra.get("default_depends_on"))

    def known(self, name: str) -> bool:
        """True when the value is certain: set in the dump, a full dump, or a default
        that doesn't vary by board or build (a diff omits those, like blackbox_device)."""
        return self.changed(name) or self.dump.is_full_dump or not self.board_dependent(name)


def analyze(text: str, version: str | None = None) -> dict:
    d = parse(text)
    fw = d.firmware or "betaflight"
    if fw not in ("betaflight", "inav"):
        return {"error": f"{fw} dumps aren't supported yet (Betaflight and iNav are)."}
    declared = version or d.version
    if not declared:
        return {"error": "No firmware version found. Paste the whole `diff all` including the "
                         "'# version' header, or pass version explicitly."}
    major_minor = ".".join(declared.split(".")[:2])
    table_version = knowledge.normalize_version(fw, major_minor)
    table = _table(fw, table_version)
    if not table:
        return {"error": f"No settings table for {fw} {declared}. Known versions: "
                         f"{[r[0] for r in knowledge._con().execute('SELECT DISTINCT version FROM params WHERE firmware=?', (fw,))]}"}

    issues, unknown = [], []
    for scope, values in d.sets.items():
        for name, value in values.items():
            p = table.get(name)
            if p is None:
                unknown.append({"setting": name, "scope": scope,
                                "did_you_mean": knowledge.suggest_settings(name, fw, 3)})
                continue
            if problem := _check_value(p, value):
                issues.append({"setting": name, "scope": scope, "value": value, "problem": problem})

    eff = Effective(d, table)
    boxes = box_names(fw, table_version)
    funcs = serial_functions(fw, table_version)
    ports = []
    for s in d.serial:
        names = [n for bit, n in funcs.items() if s["mask"] & bit]
        ports.append({"port": port_name(fw, d.version or table_version, s["id"]), "id": s["id"],
                      "functions": names or ["NONE"]})
    modes = []
    for a in d.aux:
        if a["range"][0] < a["range"][1] and not (a["range"] == [900, 900]):
            modes.append({"mode": boxes.get(a["box"], f"box {a['box']}"),
                          "switch": f"AUX{a['channel'] + 1} (ch{a['channel'] + 5})",
                          "range": a["range"]})

    findings = (_betaflight_rules if fw == "betaflight" else _inav_rules)(d, eff, ports, modes)
    if unknown:
        findings.insert(0, _f("error", "settings", f"{len(unknown)} setting(s) don't exist in {fw} "
                              f"{table_version}; the FC will reject these lines (usually a preset or diff "
                              f"from a different version).", [u["setting"] for u in unknown][:15]))
    if issues:
        findings.insert(0, _f("error", "settings", "Values outside the allowed range/options.", issues[:15]))

    return {
        "firmware": fw, "declared_version": d.version, "validated_against": table_version,
        "board": d.board_name or d.target, "manufacturer_id": d.manufacturer_id, "build": d.build,
        "dump_type": "dump" if d.is_full_dump else "diff",
        "active_profiles": d.active or {"pid_profile": 0, "rate_profile": 0},
        "changed_settings": sum(len(v) for v in d.sets.values()),
        "serial_ports": ports, "modes": modes,
        "features_changed": d.features,
        "key_settings": _key_settings(fw, eff),
        "findings": findings,
        "unknown_settings": unknown, "invalid_values": issues,
        "other_commands": {k: len(v) for k, v in d.commands.items()
                           if k not in ("batch", "defaults", "save", "diff", "dump", "version")},
        "note": ("Defaults come from the settings table for the validated version; a diff omits "
                 "anything left at default, so 'effective' values assume untouched = default."),
    }


def _f(severity: str, area: str, message: str, evidence=None) -> dict:
    out = {"severity": severity, "area": area, "message": message}
    if evidence is not None:
        out["evidence"] = evidence
    return out


KEY_BF = ["motor_pwm_protocol", "dshot_bidir", "motor_poles", "rpm_filter_harmonics",
          "rpm_filter_min_hz", "dyn_notch_count", "dyn_notch_q", "dyn_notch_min_hz", "dyn_notch_max_hz",
          "gyro_lpf1_type", "gyro_lpf1_static_hz", "gyro_lpf1_dyn_min_hz", "gyro_lpf1_dyn_max_hz",
          "gyro_lpf2_static_hz", "dterm_lpf1_dyn_min_hz", "dterm_lpf1_dyn_max_hz", "dterm_lpf2_static_hz",
          "simplified_pids_mode", "simplified_master_multiplier", "simplified_gyro_filter_multiplier",
          "simplified_dterm_filter_multiplier", "p_roll", "i_roll", "d_roll", "f_roll", "p_pitch",
          "i_pitch", "d_pitch", "f_pitch", "p_yaw", "i_yaw", "f_yaw", "d_max_roll", "d_min_roll",
          "d_max_pitch", "d_min_pitch", "tpa_rate", "tpa_breakpoint", "anti_gravity_gain",
          "iterm_relax_cutoff", "feedforward_jitter_factor", "dyn_idle_min_rpm", "vbat_sag_compensation",
          "thrust_linear", "rates_type", "roll_rc_rate", "roll_srate", "roll_expo", "pitch_rc_rate",
          "pitch_srate", "yaw_rc_rate", "yaw_srate", "rc_smoothing", "rc_smoothing_auto_factor",
          "failsafe_procedure", "failsafe_delay", "serialrx_provider", "osd_displayport_device",
          "blackbox_device", "blackbox_sample_rate", "debug_mode", "pid_process_denom",
          "motor_output_limit", "throttle_limit_type", "throttle_limit_percent", "small_angle"]
KEY_INAV = ["platform_type", "motor_pwm_protocol", "failsafe_procedure", "nav_rth_altitude",
            "nav_rth_alt_mode", "nav_extra_arming_safety", "gps_provider", "gps_sbas_mode",
            "mag_hardware", "baro_hardware", "osd_video_system", "receiver_type", "serialrx_provider",
            "mc_p_roll", "mc_i_roll", "mc_d_roll", "fw_p_roll", "fw_i_roll", "fw_ff_roll",
            "nav_fw_cruise_thr", "nav_mc_hover_thr", "small_angle", "blackbox_device"]


def _key_settings(fw: str, eff: Effective) -> dict:
    out = {}
    for name in KEY_BF if fw == "betaflight" else KEY_INAV:
        if name in eff.table:
            v = eff.get(name)
            if eff.changed(name) or eff.dump.is_full_dump:
                out[name] = str(v)
            elif eff.known(name):
                out[name] = f"{v} (default)"
            else:
                out[name] = f"board default (generic build: {v})"
    return out


def _has_func(ports: list[dict], func: str, exclude_vcp: bool = False) -> list[str]:
    return [p["port"] for p in ports if func in p["functions"]
            and not (exclude_vcp and p["port"] == "USB VCP")]


def _betaflight_rules(d: Dump, e: Effective, ports: list[dict], modes: list[dict]) -> list[dict]:
    out = []
    proto = (e.get("motor_pwm_protocol") or "").upper()
    bidir = (e.get("dshot_bidir") or "OFF").upper() == "ON"
    rpm_h = e.num("rpm_filter_harmonics")
    notches = e.num("dyn_notch_count")

    if proto and e.known("motor_pwm_protocol") and not proto.startswith(("DSHOT", "PROSHOT", "DISABLED")):
        out.append(_f("warn", "motors", f"motor_pwm_protocol is {proto}. Every current ESC firmware "
                      "(BLHeli_S/Bluejay, BLHeli_32, AM32) speaks DShot, which is digital (no ESC "
                      "calibration) and required for bidirectional RPM telemetry.", {"motor_pwm_protocol": proto}))
    if rpm_h and rpm_h > 0 and not bidir and "rpm_filter_harmonics" in e.table:
        out.append(_f("warn", "filters", "RPM filtering is configured (rpm_filter_harmonics > 0) but "
                      "dshot_bidir is OFF, so the FC receives no RPM telemetry and the RPM filter does "
                      "nothing. Enable bidirectional DShot if the ESC firmware supports it (Bluejay, "
                      "BLHeli_32, AM32, or BLHeli_S with JESC/Bluejay) and set motor_poles correctly.",
                      {"dshot_bidir": e.get("dshot_bidir"), "rpm_filter_harmonics": e.get("rpm_filter_harmonics")}))
    if bidir and e.known("motor_pwm_protocol") and not proto.startswith("DSHOT"):
        out.append(_f("error", "motors", "dshot_bidir is ON but the motor protocol is not DShot; "
                      "bidirectional telemetry only works with DShot.", {"motor_pwm_protocol": proto}))
    if bidir and e.changed("motor_poles"):
        out.append(_f("info", "filters", f"motor_poles was changed to {e.get('motor_poles')}. That must "
                      "match the motor's magnet count or every RPM-based feature (RPM filter, dynamic "
                      "idle, RPM OSD) is scaled wrong. Most 5\" motors are 14; many tiny motors are 12.",
                      {"motor_poles": e.get("motor_poles")}))
    no_rpm = not bidir or not rpm_h
    if no_rpm and notches == 0:
        out.append(_f("warn", "filters", "No RPM filter and dyn_notch_count = 0: nothing is tracking "
                      "motor noise. Expect hot motors or a noisy gyro unless the lowpass filters are "
                      "strong.", {"dshot_bidir": e.get("dshot_bidir"), "dyn_notch_count": e.get("dyn_notch_count")}))
    # 4.3 renamed the gyro lowpass settings (gyro_lowpass_hz -> gyro_lpf1_static_hz and so on)
    lpfs = [n for n in ("gyro_lpf1_static_hz", "gyro_lpf1_dyn_min_hz", "gyro_lpf2_static_hz",
                        "gyro_lowpass_hz", "dyn_lpf_gyro_min_hz", "gyro_lowpass2_hz") if n in e.table]
    lpf_off = bool(lpfs) and all((e.num(n) or 0) == 0 for n in lpfs)
    if lpf_off and no_rpm:
        out.append(_f("warn", "filters", "All gyro lowpass filters are disabled and there's no RPM "
                      "filter. Running with no gyro lowpass is only sane on a very clean build with "
                      "RPM filtering; check motor temperatures after a short flight.",
                      {n: e.get(n) for n in lpfs}))

    arm = [m for m in modes if m["mode"] == "ARM"]
    if d.aux and not arm:
        out.append(_f("error", "modes", "No ARM switch is assigned. Betaflight 4.x only arms from a "
                      "switch.", None))
    if not any(m["mode"] in ("BEEPER", "BEEPER MUTE") for m in modes) and d.aux:
        out.append(_f("info", "modes", "No BEEPER mode on a switch. A lost-model beeper is the "
                      "cheapest way to find a quad in tall grass.", None))

    rx_ports = _has_func(ports, "RX_SERIAL")
    provider = e.get("serialrx_provider")
    spi_rx = d.features.get("RX_SPI") or "rx_spi_protocol" in d.sets.get("master", {})
    if d.serial and not rx_ports and not spi_rx and not d.features.get("RX_PPM") and not d.features.get("RX_MSP"):
        out.append(_f("warn", "receiver", "No serial port has Serial RX enabled and no SPI/PPM receiver "
                      "is configured, so the FC has no receiver input.", None))
    if rx_ports and provider and provider.upper() == "SBUS" and not e.changed("serialrx_provider") \
            and e.known("serialrx_provider"):
        out.append(_f("info", "receiver", "serialrx_provider is still the default (SBUS). ExpressLRS "
                      "and Crossfire receivers need CRSF; FrSky needs SBUS or FPORT.", {"serialrx_provider": provider}))

    fs = (e.get("failsafe_procedure") or "").upper()
    if fs == "GPS-RESCUE":
        if not _has_func(ports, "GPS"):
            out.append(_f("error", "failsafe", "failsafe_procedure is GPS-RESCUE but no serial port has "
                          "GPS enabled, so rescue can't work and the quad will fall back to a drop.", None))
        sats = e.num("gps_rescue_min_sats")
        if sats is not None and sats < 8:
            out.append(_f("warn", "failsafe", f"gps_rescue_min_sats is {sats:g}. A home point set with "
                          "few satellites can be tens of metres off; 8+ is the usual minimum.",
                          {"gps_rescue_min_sats": e.get("gps_rescue_min_sats")}))
    if not any(m["mode"] == "GPS RESCUE" for m in modes) and _has_func(ports, "GPS"):
        out.append(_f("info", "failsafe", "A GPS is configured but no GPS RESCUE switch is assigned. "
                      "Testing rescue on a switch (in a safe field) is how you learn it works before "
                      "a real failsafe.", None))

    if (e.get("osd_displayport_device") or "").upper() == "MSP" and e.known("osd_displayport_device"):
        msp_uarts = _has_func(ports, "MSP", exclude_vcp=True)
        if not msp_uarts:
            out.append(_f("error", "osd", "osd_displayport_device is MSP (DJI O3/O4, Walksnail, HDZero "
                          "style HD OSD) but no UART has MSP enabled, so the goggles get no OSD.", None))
        elif "osd" in {k.lower() for k in d.features} and not d.features.get("OSD", True):
            out.append(_f("warn", "osd", "HD OSD over MSP is configured but feature OSD is disabled.", None))
    if (_has_func(ports, "VTX_SMARTAUDIO") or _has_func(ports, "VTX_TRAMP")) and "vtxtable" not in d.commands:
        out.append(_f("warn", "vtx", "A VTX control port (SmartAudio/Tramp) is set up but this diff "
                      "has no vtxtable. Since 4.1 Betaflight needs a vtxtable for band/channel/power "
                      "control; load the one for your VTX.", None))

    if (e.get("blackbox_device") or "").upper() == "NONE" and e.known("blackbox_device"):
        out.append(_f("info", "blackbox", "Blackbox logging is off, so there's no data to tune from. "
                      "Onboard flash or SD card logging is what tuning tools read.", None))
    dbg = (e.get("debug_mode") or "NONE").upper()
    if dbg not in ("NONE", "GYRO_SCALED") and e.changed("debug_mode"):
        out.append(_f("info", "blackbox", f"debug_mode is {dbg}. That's for specific investigations; "
                      "4.3+ logs unfiltered gyro natively, so leave it NONE unless you're chasing "
                      "something it specifically records.", {"debug_mode": dbg}))

    limit = (e.get("throttle_limit_type") or "OFF").upper()
    if limit != "OFF":
        out.append(_f("info", "throttle", f"Throttle is limited ({limit} at "
                      f"{e.get('throttle_limit_percent')}%). Fine for a lower-power setup, but remember "
                      "it's there when the quad feels underpowered.", None))
    mol = e.num("motor_output_limit")
    if mol is not None and mol < 100:
        out.append(_f("info", "motors", f"motor_output_limit is {mol:g}% (typically used to run a higher "
                      "cell count on motors wound for fewer cells).", None))
    sa = e.num("small_angle")
    if sa is not None and sa >= 180:
        out.append(_f("info", "arming", "small_angle is 180: the quad will arm upside down or at any "
                      "angle. Common for turtle-mode freestyle, but it removes a safety check.", None))
    if (e.get("runaway_takeoff_prevention") or "ON").upper() == "OFF" and e.changed("runaway_takeoff_prevention"):
        out.append(_f("info", "arming", "Runaway takeoff prevention is OFF.", None))
    fsd = e.num("failsafe_delay")
    if fsd is not None and fsd > 20:
        out.append(_f("info", "failsafe", f"failsafe_delay is {fsd:g} (x0.1 s = {fsd / 10:g} s) before "
                      "stage 2; a long delay means a longer uncontrolled flyaway on signal loss.", None))
    return out


def _inav_rules(d: Dump, e: Effective, ports: list[dict], modes: list[dict]) -> list[dict]:
    out = []
    if not [m for m in modes if m["mode"] == "ARM"] and d.aux:
        out.append(_f("error", "modes", "No ARM switch is assigned.", None))
    fs = (e.get("failsafe_procedure") or "").upper()
    if fs == "RTH" and not _has_func(ports, "GPS"):
        out.append(_f("error", "failsafe", "failsafe_procedure is RTH but no serial port has GPS "
                      "enabled; iNav will fall back to landing/drop.", None))
    if (e.get("mag_hardware") or "").upper() in ("NONE",) and (e.get("platform_type") or "").upper() == "MULTIROTOR":
        out.append(_f("info", "navigation", "No compass on a multirotor. iNav 7+ can navigate a "
                      "multirotor without a magnetometer using GPS course, but heading is only known "
                      "once it's moving; expect weaker position hold at low speed.", None))
    if not [m for m in modes if m["mode"] in ("NAV RTH",)] and _has_func(ports, "GPS"):
        out.append(_f("info", "navigation", "GPS is configured but no NAV RTH switch is assigned.", None))
    return out
