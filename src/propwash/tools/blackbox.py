"""Betaflight blackbox log analyzer: the numbers an experienced tuner reads off PIDtoolbox and Blackbox Explorer.

Design notes (the non-obvious parts):

* Decoding is delegated to the reference C decoder (betaflight/blackbox-tools `blackbox_decode`). The binary format
  (per-field predictors/encodings, P/I frame history, version-dependent field sets) is easy to get subtly wrong, and
  Blackbox Explorer is validated against the same code. It can spin forever on some corrupt files, hence the timeout.
  The `H name:value` header lines are parsed here from the raw bytes: the decoder doesn't print them, and they carry
  the tune (PIDs, filters, rates). Disarm reason and clean end-of-log are read from the raw tail for the same reason
  (the decoder drops those events).
* Where the decoder's interpretation is stale we take raw values: flag names (the slow-frame `flightModeFlags` is
  really `rcModeActivationMask`, box ids with bit 0 = ARM, whose order changed across versions), debug-mode indices
  (shift every release), and vbat (0.1 V before 4.0, 0.01 V after; the decoder switches at 4.3). The debug-mode, box,
  failsafe-phase and disarm-reason tables mirror Betaflight's own enums (debugType_e in build/debug.h, boxId_e in
  fc/rc_modes.h, failsafePhase_e, flightLogDisarmReason_e) per version: names and index order. A test compares them
  with the enums of every fetched release (4.3 to 2026.6).
* Units: gyro/setpoint in deg/s (raw * gyro_scale, /10 with blackbox_high_resolution), PID terms in mixer units
  (1000 = full motor range), eRPM field = eRPM/100. Slow-frame fields are zero-filled until the first S frame.
* Everything is resampled to a uniform grid at the log rate so windowed FFTs are valid; windows that touch a logging
  gap or ground time are skipped rather than interpolated across. "In flight" needs throttle up as well as motors
  above idle, because props-off bench sessions move the motors through the PID loop alone.
* Logging is decimated from the PID loop without an anti-alias filter, so on a 1 kHz log a 600 Hz motor line shows up
  at 400 Hz. Motor-harmonic checks therefore fold the eRPM-derived frequencies about Nyquist before comparing.
* Step response follows PIDtoolbox (PTstepcalc): 2 s Hann windows with enough stick input, Wiener deconvolution of
  gyro by setpoint, cumulative sum of the impulse response, normalise to the 200-500 ms steady state, drop windows
  whose steady state is not flat, average. Filter delay comes from cross-spectrum phase, not cross-correlation.
* Findings are deliberately conservative: each carries the evidence it rests on, thresholds are rules of thumb stated
  as such, and ambiguous evidence is reported as a possibility, not a prescription.
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from scipy import ndimage, signal

from propwash.paths import BIN, DATA
from propwash.tools import doctor

log = logging.getLogger(__name__)

BUILD_DIR = DATA / "build" / "blackbox-tools"
DECODER = BIN / "blackbox_decode"
_REPO = "https://github.com/betaflight/blackbox-tools.git"
_LOG_START = b"H Product:Blackbox flight data recorder by Nicholas Sherlock\n"
AXES = ("roll", "pitch", "yaw")
BANDS = ((0, 50), (50, 150), (150, 300), (300, 600), (600, None))
GYRO_FULL_SCALE = 2000.0  # deg/s; Betaflight configures every supported IMU for +-2000 dps

# --- version-dependent tables: Betaflight enum names in index order, prefix dropped (DEBUG_, BOX, ...) ------------
_DEBUG_ALL = """NONE CYCLETIME BATTERY GYRO ACCELEROMETER MIXER AIRMODE PIDLOOP NOTCH RC_INTERPOLATION VELOCITY
DTERM_FILTER ANGLERATE ESC_SENSOR SCHEDULER STACK ESC_SENSOR_RPM ESC_SENSOR_TMP ALTITUDE FFT FFT_TIME FFT_FREQ
RX_FRSKY_SPI GYRO_RAW DUAL_GYRO DUAL_GYRO_RAW DUAL_GYRO_COMBINED DUAL_GYRO_DIFF MAX7456_SIGNAL MAX7456_SPICLOCK SBUS
FPORT RANGEFINDER RANGEFINDER_QUALITY LIDAR_TF ADC_INTERNAL RUNAWAY_TAKEOFF SDIO CURRENT_SENSOR USB SMARTAUDIO RTH
ITERM_RELAX ACRO_TRAINER RC_SMOOTHING RX_SIGNAL_LOSS RC_SMOOTHING_RATE ANTI_GRAVITY DYN_LPF RX_SPEKTRUM_SPI
DSHOT_RPM_TELEMETRY RPM_FILTER D_MAX AC_CORRECTION AC_ERROR DUAL_GYRO_SCALED DSHOT_RPM_ERRORS
CRSF_LINK_STATISTICS_UPLINK CRSF_LINK_STATISTICS_PWR CRSF_LINK_STATISTICS_DOWN BARO GPS_RESCUE_THROTTLE_PID DYN_IDLE
FF_LIMIT FF_INTERPOLATED BLACKBOX_OUTPUT GYRO_SAMPLE RX_TIMING D_LPF VTX_TRAMP GHST GHST_MSP SCHEDULER_DETERMINISM
TIMING_ACCURACY RX_EXPRESSLRS_SPI RX_EXPRESSLRS_PHASELOCK RX_STATE_TIME GPS_RESCUE_VELOCITY GPS_RESCUE_HEADING
GPS_RESCUE_TRACKING GPS_CONNECTION ATTITUDE VTX_MSP GPS_DOP FAILSAFE GYRO_CALIBRATION ANGLE_MODE ANGLE_TARGET
CURRENT_ANGLE DSHOT_TELEMETRY_COUNTS RPM_LIMIT RC_STATS MAG_CALIB MAG_TASK_RATE EZLANDING""".split()

_BOX_PRE_3_3 = """ARM ANGLE HORIZON BARO ANTIGRAVITY MAG HEADFREE HEADADJ CAMSTAB CAMTRIG GPSHOME GPSHOLD PASSTHRU BEEPERON
LEDMAX LEDLOW LLIGHTS CALIB GOV OSD TELEMETRY GTUNE SONAR SERVO1 SERVO2 SERVO3 BLACKBOX FAILSAFE AIRMODE 3DDISABLE
FPVANGLEMIX BLACKBOXERASE CAMERA1 CAMERA2 CAMERA3 FLIPOVERAFTERCRASH PREARM""".split()
_BOX_3_3 = """ARM ANGLE HORIZON MAG BARO GPSHOME GPSHOLD HEADFREE PASSTHRU RANGEFINDER FAILSAFE GPSRESCUE ANTIGRAVITY
HEADADJ CAMSTAB CAMTRIG BEEPERON LEDMAX LEDLOW LLIGHTS CALIB GOV OSD TELEMETRY GTUNE SERVO1 SERVO2 SERVO3 BLACKBOX
AIRMODE 3D FPVANGLEMIX BLACKBOXERASE CAMERA1 CAMERA2 CAMERA3 FLIPOVERAFTERCRASH PREARM BEEPGPSCOUNT VTXPITMODE""".split()
_BOX_2025 = """ARM ANGLE HORIZON MAG ALTHOLD HEADFREE CHIRP PASSTHRU FAILSAFE POSHOLD GPSRESCUE ANTIGRAVITY HEADADJ CAMSTAB
BEEPERON LEDLOW CALIB OSD TELEMETRY SERVO1 SERVO2 SERVO3 BLACKBOX AIRMODE 3D FPVANGLEMIX BLACKBOXERASE CAMERA1 CAMERA2
CAMERA3 CRASHFLIP PREARM BEEPGPSCOUNT VTXPITMODE""".split()

# only ever appended to (AUTOPILOT in 2026.6; LANDING, CRASHFLIP in 2025.12), so one list serves every version
_FAILSAFE_PHASE = ["IDLE", "RX_LOSS_DETECTED", "LANDING", "LANDED", "RX_LOSS_MONITORING", "RX_LOSS_RECOVERED",
                   "GPS_RESCUE", "AUTOPILOT"]
_DISARM_REASON = ["ARMING_DISABLED", "FAILSAFE", "THROTTLE_TIMEOUT", "STICKS", "SWITCH", "CRASH_PROTECTION",
                  "RUNAWAY_TAKEOFF", "GPS_RESCUE", "SERIAL_COMMAND", "LANDING", "CRASHFLIP"]
# CLI lookup names (lookupTable* in cli/settings.c): 2026.6 still calls lowpass type 1 BIQUAD, though it is an SVF now
_FILTER_TYPE = ["PT1", "BIQUAD", "PT2", "PT3"]
_RATES_TYPE = ["BETAFLIGHT", "RACEFLIGHT", "KISS", "ACTUAL", "QUICK"]
_PROTOCOL = ["PWM", "ONESHOT125", "ONESHOT42", "MULTISHOT", "BRUSHED", "DSHOT150", "DSHOT300", "DSHOT600"]

Ver = tuple[int, int, int]


def _debug_names(v: Ver) -> list[str]:
    d = list(_DEBUG_ALL)
    if v < (3, 3, 0):
        return d

    def rep(old: str, new: str) -> None:
        d[d.index(old)] = new

    for x in ("MIXER", "AIRMODE", "VELOCITY", "DTERM_FILTER"):
        d.remove(x)
    if v >= (3, 4, 0):
        rep("GYRO", "GYRO_FILTERED")
        rep("NOTCH", "GYRO_SCALED")
    if v >= (4, 0, 0):
        d.insert(d.index("GYRO_RAW"), "RX_SFHSS_SPI")
    if v >= (4, 1, 0):
        d.remove("DUAL_GYRO")
        d.remove("DUAL_GYRO_COMBINED")
    if v >= (4, 3, 0):
        rep("FF_INTERPOLATED", "FEEDFORWARD")
        rep("FF_LIMIT", "FEEDFORWARD_LIMIT")
    # _DEBUG_ALL is a union across versions; these cuts make 4.3/4.4 match their debug.h exactly
    if v < (4, 5, 0):
        for x in ("GPS_CONNECTION", "GYRO_CALIBRATION", "ANGLE_MODE", "ANGLE_TARGET", "CURRENT_ANGLE"):
            d.remove(x)
        d = d[:d.index("DSHOT_TELEMETRY_COUNTS") + 1]
    if v < (4, 4, 0):
        d.remove("GHST_MSP")
        d = d[:d.index("RX_STATE_TIME") + 1]
    if v < (2025, 12, 0):
        rep("D_MAX", "D_MIN")
    else:
        rep("GPS_RESCUE_THROTTLE_PID", "AUTOPILOT_ALTITUDE")
        d.remove("GYRO_SCALED")
        d.insert(d.index("RANGEFINDER_QUALITY") + 1, "OPTICALFLOW")
        d += "TPA S_TERM SPA TASK GIMBAL WING_SETPOINT AUTOPILOT_POSITION CHIRP FLASH_TEST_PRBS MAVLINK_TELEMETRY".split()
        for x in ("RAW", "DIFF", "SCALED"):
            rep(f"DUAL_GYRO_{x}", f"MULTI_GYRO_{x}")
    if v >= (2026, 6, 0):
        d.remove("AUTOPILOT_POSITION")
        d += ["AUTOPILOT_PID", "POSITION_NAV", "AUTOPILOT_STOP"]
    return d


def _debug_label(h: dict[str, str], ver: Ver, idx: Any) -> Any:
    """Debug-mode name for display. Pre-release builds sit between release tables, so their names are hedged."""
    names = _debug_names(ver)
    if not isinstance(idx, int) or idx >= len(names):
        return idx
    pre = re.search(r"\d-(alpha|beta|rc|dev)", h.get("Firmware revision", ""), re.IGNORECASE)
    return f"{names[idx]}? (index {idx} on a pre-release build; name taken from the release table)" if pre else names[idx]


def _box_names(v: Ver) -> list[str]:
    if v >= (2025, 12, 0):
        b = list(_BOX_2025)
    elif v >= (3, 3, 0):
        b = list(_BOX_3_3)
        if v < (3, 4, 0):
            b.remove("GPSRESCUE")
        if v >= (3, 5, 0):
            for x in ("RANGEFINDER", "CAMTRIG", "LEDMAX", "LLIGHTS", "GOV", "GTUNE"):
                b.remove(x)
        if v >= (4, 0, 0):
            for x in ("BARO", "GPSHOME", "GPSHOLD"):
                b.remove(x)
    else:
        b = list(_BOX_PRE_3_3)
        if v <= (3, 1, 6):
            b.remove("ANTIGRAVITY")
    if v >= (4, 3, 0):  # the next box after VTXPITMODE; bit 31 in 4.3 to 4.5 (older enums not checked)
        b.append("PARALYZE")
    if v >= (2026, 6, 0):
        b.insert(b.index("GPSRESCUE") + 1, "AUTOPILOT")
    return b


# --- decoder ------------------------------------------------------------------------------------------------------
# The decoder parses untrusted uploads, so every install builds the same reviewed commit: this one, which must equal
# COMMIT in scripts/build-blackbox-decode.sh (the Docker image, dev container and CI build with that script; a test
# keeps the two in step). To update, read the upstream diff, then change both.
DECODER_COMMIT = "f832acf9cd9dbe5ad8220de1a5f4eb4021523d72"


def ensure_decoder() -> Path:
    """Return the blackbox_decode binary, building it on first use from the pinned betaflight/blackbox-tools commit.

    An existing executable DECODER is used as is: it may be the image's pinned build linked into the volume, or one the
    script built. A build dir left at any other commit (an older clone of upstream HEAD) is fetched afresh.
    """
    if DECODER.is_file() and os.access(DECODER, os.X_OK):
        return DECODER
    if sys.platform == "emscripten":  # in a browser there is nothing to build: see _run_decoder
        return DECODER
    env = _build_env()
    if _head(BUILD_DIR, env) != DECODER_COMMIT:
        if BUILD_DIR.exists():
            shutil.rmtree(BUILD_DIR)
        BUILD_DIR.mkdir(parents=True)
        _run(["git", "init", "-q"], BUILD_DIR, env)
        _run(["git", "fetch", "-q", "--depth", "1", _REPO, DECODER_COMMIT], BUILD_DIR, env)
        _run(["git", "-c", "advice.detachedHead=false", "checkout", "-q", "FETCH_HEAD"], BUILD_DIR, env)
        if (head := _head(BUILD_DIR, env)) != DECODER_COMMIT:
            raise RuntimeError(f"fetched blackbox-tools {head}, expected {DECODER_COMMIT}")
    # DEBUG= drops the Makefile's -O0 default. Its pkg-config/cairo calls fail harmlessly: only the renderer links cairo.
    _run(["make", "obj/blackbox_decode", "DEBUG="], BUILD_DIR, env)
    BIN.mkdir(parents=True, exist_ok=True)
    tmp = DECODER.with_name(DECODER.name + ".tmp")
    shutil.copyfile(BUILD_DIR / "obj" / "blackbox_decode", tmp)
    tmp.chmod(0o755)
    os.replace(tmp, DECODER)  # replaces a symlink rather than writing through it
    return DECODER


def _build_env() -> dict[str, str]:
    """git and upstream's Makefile run with nothing from our environment but PATH: API keys and tokens never reach
    them, and HOME away from the user's keeps their git config (credential helpers, URL rewrites) out of it."""
    return {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(BUILD_DIR.parent), "LANG": "C",
            "GIT_TERMINAL_PROMPT": "0"}


def _head(repo: Path, env: dict[str, str]) -> str | None:
    """The commit checked out in `repo`, or None when it isn't a git checkout of its own."""
    if not (repo / ".git").is_dir():
        return None
    p = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, env=env, capture_output=True, text=True, check=False)
    return p.stdout.strip() if p.returncode == 0 else None


def _run(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, check=False)
    if p.returncode:
        raise RuntimeError(f"{' '.join(cmd)} failed:\n{(p.stderr or p.stdout)[-2000:]}")


def _segments(raw: bytes) -> list[tuple[int, int]]:
    starts = [m.start() for m in re.finditer(re.escape(_LOG_START), raw)]
    return [(s, starts[i + 1] if i + 1 < len(starts) else len(raw)) for i, s in enumerate(starts)]


def _headers(raw: bytes, start: int) -> dict[str, str]:
    h: dict[str, str] = {}
    pos = start
    while raw.startswith(b"H ", pos):
        end = raw.find(b"\n", pos)
        if end < 0:
            break
        k, sep, v = raw[pos + 2:end].decode("latin-1").partition(":")
        if sep:
            h[k.strip()] = v.strip()
        pos = end + 1
    return h


def _decoder_stats(stderr: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if m := re.search(r"duration (\d+):(\d+)\.(\d+)", stderr):
        out["duration_s"] = int(m[1]) * 60 + int(m[2]) + int(m[3]) / 1000
    if m := re.search(r"^Frames\s+(\d+)", stderr, re.MULTILINE):
        out["frames"] = int(m[1])
    if m := re.search(r"(\d+) frames failed to decode", stderr):
        out["corrupt_frames"] = int(m[1])
    return out


def _decode(path: str, index: int) -> tuple[list[str], np.ndarray, dict[str, Any]]:
    # raw vbat: the decoder switches vbat scaling at 4.3, but Betaflight changed it at 4.0 (as the viewer knows)
    cmd = [str(ensure_decoder()), "--stdout", "--unit-flags", "raw", "--unit-vbat", "raw", "--index", str(index), path]
    p = _run_decoder(cmd, path)
    header, _, body = p.stdout.partition(b"\n")
    names = [re.sub(r"\s*\(.*\)$", "", c.strip()) for c in header.decode("latin-1").split(",")] if header.strip() else []
    data = np.empty((0, len(names)))
    if body.strip():
        try:
            data = np.loadtxt(io.BytesIO(body), delimiter=",", ndmin=2, dtype=np.float64)
        except ValueError:  # ragged/corrupt row: fall back to the tolerant (slower) parser
            data = np.genfromtxt(io.BytesIO(body), delimiter=",", invalid_raise=False, ndmin=2)
        # unsigned fields are printed as uint32, so a small negative (e.g. a motor predicted below minmotor) wraps
        sel = [i for i, n in enumerate(names) if n not in ("time", "loopIteration")]
        sub = data[:, sel]
        sub[sub >= 2 ** 31] -= 2 ** 32
        data[:, sel] = sub
    return names, data, _decoder_stats(p.stderr.decode("latin-1"))


def _run_decoder(cmd: list[str], path: str, keep_stdout: bool = True) -> subprocess.CompletedProcess:
    # the reference decoder can spin forever on some corrupt files; it normally does ~6 MB/s, so this is generous
    timeout = 20 + 2 * os.path.getsize(path) / 1e6
    try:
        if sys.platform == "emscripten":  # Pyodide in a browser (hosted/analyzer): the pinned decoder built for WASI
            from hosted_analyzer import run_decoder
            return run_decoder(cmd, timeout, keep_stdout)
        return subprocess.run(cmd, stdout=subprocess.PIPE if keep_stdout else subprocess.DEVNULL,
                              stderr=subprocess.PIPE, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise ValueError(f"blackbox_decode gave up after {timeout:.0f} s: log is probably corrupt") from None


def _pick_segment(path: str, log_index: int | None) -> tuple[bytes, list[tuple[int, int]], int]:
    raw = Path(path).read_bytes()
    segs = _segments(raw)
    if not segs:
        raise ValueError(f"{path}: no Betaflight/Cleanflight blackbox log header found")
    if log_index is None:
        log_index = 1 + max(range(len(segs)), key=lambda i: segs[i][1] - segs[i][0])
    if not 1 <= log_index <= len(segs):
        raise ValueError(f"log_index {log_index} out of range: file has {len(segs)} log(s), numbered from 1")
    return raw, segs, log_index


def list_logs(path: str) -> list[dict[str, Any]]:
    """Logs in a .BBL/.BFL/.TXT file (one per arm). `index` is 1-based, as in Blackbox Explorer and blackbox_decode."""
    raw = Path(path).read_bytes()
    out = []
    for i, (s, e) in enumerate(_segments(raw), 1):
        h = _headers(raw, s)
        try:
            st = _decoder_stats(_run_decoder([str(ensure_decoder()), "--stdout", "--index", str(i), path], path,
                                             keep_stdout=False).stderr.decode("latin-1"))
        except ValueError:
            st = {}
        out.append({"index": i, "offset": s, "size_bytes": e - s, "duration_s": st.get("duration_s"),
                    "frames": st.get("frames"), "firmware": h.get("Firmware revision"),
                    "craft": h.get("Craft name") or None, "start": h.get("Log start datetime")})
    return out


# --- header interpretation ------------------------------------------------------------------------------------------
def _firmware(h: dict[str, str]) -> dict[str, Any]:
    rev = h.get("Firmware revision", "")
    m = re.match(r"\s*(\S+)\s+(\d+(?:\.\d+){1,2})\s*(?:\(([^)]*)\))?\s*(.*)", rev)
    if not m:
        return {"name": rev.split(" ")[0] or h.get("Firmware type", "unknown"), "version": None, "ver": (0, 0, 0),
                "revision": rev}
    parts = [int(x) for x in m[2].split(".")] + [0]
    return {"name": m[1], "version": m[2], "ver": tuple(parts[:3]), "git": m[3], "target": m[4] or None,
            "revision": rev}


def _num(v: str) -> Any:
    items = [x.strip() for x in v.split(",")]
    try:
        vals = [int(x) if re.fullmatch(r"-?\d+", x) else float(x) for x in items]
    except ValueError:
        return v
    return vals[0] if len(vals) == 1 else vals


def _hnum(h: dict[str, str], *keys: str, default: Any = None) -> Any:
    for k in keys:
        if k in h:
            v = _num(h[k])
            return v if not isinstance(v, str) else default
    return default


_SETTING_GROUPS = {
    "pids": """rollPID pitchPID yawPID d_min d_max d_min_gain d_max_gain d_min_advance d_max_advance ff_weight
        feedforward_weight feedforward_transition feedforward_boost ff_boost feedforward_smooth_factor
        feedforward_jitter_factor feedforward_averaging feedforward_max_rate_limit iterm_relax iterm_relax_type
        iterm_relax_cutoff iterm_windup anti_gravity_gain anti_gravity_mode anti_gravity_cutoff_hz tpa_mode tpa_rate
        tpa_breakpoint tpa_low_rate tpa_low_breakpoint thrust_linear throttle_boost pidsum_limit pidsum_limit_yaw
        vbat_sag_compensation levelPID""",
    "simplified_tuning": """simplified_pids_mode simplified_master_multiplier simplified_i_gain simplified_d_gain
        simplified_pi_gain simplified_dmax_gain simplified_d_max_gain simplified_feedforward_gain
        simplified_pitch_d_gain simplified_pitch_pi_gain simplified_dterm_filter simplified_dterm_filter_multiplier
        simplified_gyro_filter simplified_gyro_filter_multiplier""",
    "rates": "rates_type rc_rates rc_expo rates rate_limits rcRate rcExpo rcYawRate rcYawExpo thr_mid thr_expo",
    "gyro_filters": """gyro_hardware_lpf gyro_lpf1_type gyro_lowpass_type gyro_lpf1_static_hz gyro_lowpass_hz
        gyro_lpf1_dyn_hz gyro_lowpass_dyn_hz gyro_lpf1_dyn_expo gyro_lpf2_type gyro_lowpass2_type gyro_lpf2_static_hz
        gyro_lowpass2_hz gyro_notch_hz gyro_notch_cutoff""",
    "dterm_filters": """dterm_lpf1_type dterm_filter_type dterm_lpf1_static_hz dterm_lowpass_hz dterm_lpf1_dyn_hz
        dterm_lowpass_dyn_hz dterm_lpf1_dyn_expo dterm_lpf2_type dterm_filter2_type dterm_lpf2_static_hz
        dterm_lowpass2_hz dterm_notch_hz dterm_notch_cutoff yaw_lowpass_hz""",
    "dyn_notch": "dyn_notch_count dyn_notch_q dyn_notch_min_hz dyn_notch_max_hz dyn_notch_width_percent dyn_notch_range",
    "rpm_filter": """dshot_bidir motor_poles rpm_filter_harmonics gyro_rpm_notch_harmonics rpm_filter_weights
        rpm_filter_q gyro_rpm_notch_q rpm_filter_min_hz gyro_rpm_notch_min rpm_filter_fade_range_hz rpm_filter_lpf_hz
        rpm_notch_lpf dterm_rpm_notch_harmonics""",
    "motors": """motor_pwm_protocol motor_pwm_rate dshot_idle_value motor_idle motorOutput motor_output_limit
        dyn_idle_min_rpm minthrottle maxthrottle motor_kv use_unsynced_pwm""",
    "logging": """looptime gyro_sync_denom pid_process_denom I_interval P_interval P_ratio debug_mode
        blackbox_high_resolution fields_disabled_mask""",
    "safety": """gps_rescue_sanity_checks gps_rescue_disarm_threshold landing_disarm_threshold
        failsafe_procedure crash_recovery runaway_takeoff_prevention""",
}


def _settings(h: dict[str, str], ver: Ver) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for group, keys in _SETTING_GROUPS.items():
        g = {}
        for k in keys.split():
            k = re.sub(r"^([IP])_", r"\1 ", k)  # "I interval", "P ratio": the only header keys with spaces
            if k not in h:
                continue
            v = _num(h[k])
            if isinstance(v, int):
                if re.search(r"(lpf\d_type|lowpass2?_type|filter2?_type)$", k):
                    v = _FILTER_TYPE[v] if v < len(_FILTER_TYPE) else v
                elif k == "rates_type":
                    v = _RATES_TYPE[v] if v < len(_RATES_TYPE) else v
                elif k == "motor_pwm_protocol":
                    v = _PROTOCOL[v] if v < len(_PROTOCOL) else v
                elif k == "debug_mode":
                    v = _debug_label(h, ver, v)
            g[k] = v
        if g:
            out[group] = g
    return out


def _filter_summary(h: dict[str, str]) -> list[str]:
    def ftype(*ks: str) -> str:
        v = _hnum(h, *ks)
        return _FILTER_TYPE[v] if isinstance(v, int) and v < len(_FILTER_TYPE) else "?"

    out = []
    for label, pre in (("gyro", "gyro"), ("dterm", "dterm")):
        dyn = _hnum(h, f"{pre}_lpf1_dyn_hz", f"{pre}_lowpass_dyn_hz")
        st = _hnum(h, f"{pre}_lpf1_static_hz", f"{pre}_lowpass_hz")
        t1 = ftype(f"{pre}_lpf1_type", f"{pre}_lowpass_type", f"{pre}_filter_type")
        if isinstance(dyn, list) and dyn and dyn[0]:
            out.append(f"{label} LPF1 {t1} dynamic {dyn[0]}-{dyn[-1]} Hz")
        elif st:
            out.append(f"{label} LPF1 {t1} {st} Hz")
        else:
            out.append(f"{label} LPF1 off")
        st2 = _hnum(h, f"{pre}_lpf2_static_hz", f"{pre}_lowpass2_hz")
        t2 = ftype(f"{pre}_lpf2_type", f"{pre}_lowpass2_type", f"{pre}_filter2_type")
        out.append(f"{label} LPF2 {t2} {st2} Hz" if st2 else f"{label} LPF2 off")
    cnt = _hnum(h, "dyn_notch_count")
    q = _hnum(h, "dyn_notch_q")
    lo, hi = _hnum(h, "dyn_notch_min_hz"), _hnum(h, "dyn_notch_max_hz")
    if cnt == 0:
        out.append("dynamic notch off")
    elif lo is not None:  # dyn_notch_q is stored as Q x 100
        qs = f" Q{q / 100:g}" if isinstance(q, (int, float)) else ""
        out.append(f"dynamic notch x{cnt if cnt is not None else '?'}{qs} {lo}-{hi} Hz")
    harm = _hnum(h, "rpm_filter_harmonics", "gyro_rpm_notch_harmonics")
    bidir = _hnum(h, "dshot_bidir")
    if bidir == 1 and harm:
        out.append(f"RPM filter {harm} harmonics, min {_hnum(h, 'rpm_filter_min_hz', 'gyro_rpm_notch_min')} Hz")
    elif bidir is not None:
        out.append("RPM filter off (dshot_bidir=0)" if bidir == 0 else "RPM filter off (harmonics=0)")
    notch = _hnum(h, "gyro_notch_hz")
    if isinstance(notch, list) and any(notch):
        out.append(f"static gyro notch {notch} Hz")
    return out


# --- prepared log ---------------------------------------------------------------------------------------------------
@dataclass
class _Log:
    h: dict[str, str]
    ver: Ver
    fs: float
    t: np.ndarray                   # s since first frame, uniform grid
    valid: np.ndarray               # sample not inside a logging gap
    flying: np.ndarray
    s: dict[str, Any]               # standardised signals (deg/s, 0-1 throttle, % motor, Hz, V, A, g)
    avail: dict[str, Any]
    idle_pct: float
    raw_t_us: np.ndarray
    notes: list[str] = field(default_factory=list)
    slow_from: int = 0              # slow-frame fields are zero-filled until the first S frame arrives


def _prepare(h: dict[str, str], ver: Ver, names: list[str], data: np.ndarray, notes: list[str]) -> _Log:
    col = {n: i for i, n in enumerate(names)}
    data = data[np.isfinite(data).all(axis=1)]  # rows the tolerant parser could only half-read
    if "time" not in col or len(data) < 50:
        raise ValueError("log has too few decodable frames to analyse")
    t_raw = data[:, col["time"]]
    keep = t_raw > np.maximum.accumulate(np.concatenate([[-np.inf], t_raw[:-1]]))  # strictly increasing time only
    data, t_raw = data[keep], t_raw[keep]
    dt = np.diff(t_raw)
    med = float(np.median(dt))
    tu = np.arange(t_raw[0], t_raw[-1], med)
    valid = np.ones(len(tu), bool)
    for g in np.where(dt > 4 * med)[0]:
        valid[np.searchsorted(tu, t_raw[g], "right"):np.searchsorted(tu, t_raw[g + 1], "left")] = False
    hold_idx = np.clip(np.searchsorted(t_raw, tu, "right") - 1, 0, len(t_raw) - 1)

    def get(name: str, hold: bool = False) -> np.ndarray | None:
        if name not in col:
            return None
        x = data[:, col[name]]
        return x[hold_idx] if hold else np.interp(tu, t_raw, x)

    def trio(base: str) -> list[np.ndarray | None]:
        return [get(f"{base}[{i}]") for i in range(3)]

    hr = 10.0 if _hnum(h, "blackbox_high_resolution") == 1 else 1.0
    gscale = 1.0
    if "gyro_scale" in h and h.get("Firmware type", "Cleanflight") == "Cleanflight":
        try:
            gscale = struct.unpack("<f", int(h["gyro_scale"], 16).to_bytes(4, "little"))[0] or 1.0
        except (ValueError, OverflowError):
            pass
    s: dict[str, Any] = {}
    avail: dict[str, Any] = {}
    g = trio("gyroADC")
    s["gyro"] = [None if x is None else x * gscale / hr for x in g]
    dbg_names = _debug_names(ver)
    dmode = _hnum(h, "debug_mode")
    dname = dbg_names[dmode] if isinstance(dmode, int) and dmode < len(dbg_names) else None
    avail["debug_mode"] = _debug_label(h, ver, dmode)
    unf = trio("gyroUnfilt")
    avail["gyro_unfiltered"] = None
    if all(x is not None and np.any(x) for x in unf):
        s["gyro_unf"] = [x * gscale / hr for x in unf]
        avail["gyro_unfiltered"] = "gyroUnfilt"
    elif dname == "GYRO_SCALED" and all(get(f"debug[{i}]") is not None for i in range(3)):
        s["gyro_unf"] = [get(f"debug[{i}]") for i in range(3)]
        avail["gyro_unfiltered"] = "debug[0-2] (debug_mode GYRO_SCALED)"

    sp = trio("setpoint")
    s["setpoint"] = [None if x is None else x / hr for x in sp] if sp[0] is not None else None
    s["rc"] = [None if x is None else x / hr for x in trio("rcCommand")]
    avail["setpoint"] = s["setpoint"] is not None
    thr = get("setpoint[3]") if ver >= (4, 0, 0) else None
    if thr is not None:
        s["throttle"] = np.clip(thr / 1000.0, 0, 1)
        avail["throttle"] = "setpoint[3] (mixer throttle)"
    elif (rc := get("rcCommand[3]")) is not None:
        s["throttle"] = np.clip((rc / hr - 1000.0) / 1000.0, 0, 1)
        avail["throttle"] = "rcCommand[3]"
    else:
        s["throttle"] = None
        avail["throttle"] = None
    for term in "PIDF":
        s[term] = trio(f"axis{term}")

    motors = [m for i in range(8) if (m := get(f"motor[{i}]")) is not None]
    mo = _hnum(h, "motorOutput")
    lo_out, hi_out = (mo if isinstance(mo, list) and len(mo) == 2 else [None, None])
    proto = _hnum(h, "motor_pwm_protocol")
    digital = (isinstance(proto, int) and proto >= 5) or hi_out == 2047
    lo_phys, hi_phys = (48.0, 2047.0) if digital else (float(_hnum(h, "minthrottle", default=lo_out or 1000)),
                                                       float(_hnum(h, "maxthrottle", default=hi_out or 2000)))
    span = max(hi_phys - lo_phys, 1.0)
    idle_pct = 100 * ((lo_out if lo_out is not None else lo_phys) - lo_phys) / span
    s["motor"] = np.array([100 * (m - lo_phys) / span for m in motors]) if motors else None
    s["motor_max_pct"] = 100 * ((hi_out if hi_out is not None else hi_phys) - lo_phys) / span
    avail["motors"] = len(motors)

    poles = _hnum(h, "motor_poles", default=14) or 14
    erpm = [e for i in range(len(motors)) if (e := get(f"eRPM[{i}]")) is not None]
    s["motor_hz"], avail["motor_rpm"] = None, None
    if erpm and len(erpm) == len(motors) and np.any(erpm[0]):
        s["motor_hz"] = np.array(erpm) * 100.0 / (poles / 2) / 60.0
        avail["motor_rpm"] = "eRPM"
    elif dname in ("RPM_FILTER", "DSHOT_RPM_TELEMETRY") and motors:
        dbg = [get(f"debug[{i}]") for i in range(min(4, len(motors)))]
        if all(x is not None for x in dbg):
            arr = np.array(dbg)
            s["motor_hz"] = arr if dname == "RPM_FILTER" else arr * 100.0 / (poles / 2) / 60.0
            avail["motor_rpm"] = f"debug (debug_mode {dname})"

    vb = get("vbatLatest")  # 0.01 V from BF 4.0, 0.1 V before
    s["vbat"] = None if vb is None else vb / (100.0 if ver >= (4, 0, 0) else 10.0)
    s["amps"] = get("amperageLatest")
    s["mah"] = get("energyCumulative")
    acc1g = _hnum(h, "acc_1G", default=None)
    acc = trio("accSmooth")
    s["acc"] = [x / acc1g for x in acc] if acc1g and acc[0] is not None else None
    slow = ("flightModeFlags", "stateFlags", "failsafePhase", "rxSignalReceived", "rxFlightChannelsValid")
    for f in slow:
        x = get(f, hold=True)
        s[f] = None if x is None else x.astype(np.int64)
    nz = [np.flatnonzero(s[f]) for f in slow if s[f] is not None]
    slow_from = min((a[0] for a in nz if len(a)), default=len(tu))
    s["rssi"] = get("rssi")
    avail.update(current=s["amps"] is not None and bool(np.nanmax(np.abs(s["amps"])) > 0.05),
                 vbat=s["vbat"] is not None and bool(np.nanmax(s["vbat"]) > 0.5),
                 dterm=[x is not None for x in s["D"]], feedforward=s["F"][0] is not None)

    fs = 1e6 / med
    one_s = max(int(fs), 1)
    act = np.ones(len(tu), bool)
    if s["motor"] is not None:
        act &= ndimage.uniform_filter1d(s["motor"].mean(axis=0) - idle_pct, one_s) > 5
    if s["throttle"] is not None:  # props-off bench tests move motors via PID alone; flight needs real throttle
        thr_up = ndimage.uniform_filter1d(s["throttle"], one_s) > 0.08
        act &= ndimage.binary_dilation(thr_up, structure=np.ones(3 * one_s))  # zero-throttle flips still count
    flying = ndimage.binary_closing(act, structure=np.ones(one_s)) & valid

    if avail["gyro_unfiltered"] and "debug" in avail["gyro_unfiltered"] and flying.sum() > 2 * fs:
        k = max(int(fs / 20), 1)  # the debug channel must track gyroADC below ~20 Hz, else the mode table is wrong
        lp = [ndimage.uniform_filter1d(x[0], k)[flying] for x in (s["gyro_unf"], s["gyro"])]
        if np.corrcoef(*lp)[0, 1] < 0.8:
            notes.append(f"{avail['gyro_unfiltered']} does not track gyroADC; not using it as unfiltered gyro")
            avail["gyro_unfiltered"] = None
            s.pop("gyro_unf")
    return _Log(h=h, ver=ver, fs=fs, t=(tu - tu[0]) / 1e6, valid=valid, flying=flying, s=s, avail=avail,
                idle_pct=idle_pct, raw_t_us=t_raw, notes=notes, slow_from=int(slow_from))


# --- spectral helpers -----------------------------------------------------------------------------------------------
def _nfft(fs: float) -> int:
    return int(2 ** round(np.log2(max(fs / 2, 64))))


def _win_starts(mask: np.ndarray, n: int, step: int) -> np.ndarray:
    bad = np.concatenate([[0], np.cumsum(~mask)])
    s = np.arange(0, len(mask) - n + 1, step)
    return s[(bad[s + n] - bad[s]) == 0]


def _window_psds(x: np.ndarray, starts: np.ndarray, n: int, fs: float, chunk: int = 256
                 ) -> Iterator[tuple[np.ndarray, np.ndarray]]:
    w = np.hanning(n)
    scale = 1.0 / (fs * (w ** 2).sum())
    off = np.arange(n)
    for i in range(0, len(starts), chunk):
        st = starts[i:i + chunk]
        seg = x[st[:, None] + off]
        seg = seg - seg.mean(axis=1, keepdims=True)
        p = np.abs(np.fft.rfft(seg * w, axis=1)) ** 2 * scale
        p[:, 1:-1] *= 2
        yield st, p


def _mean_psd(x: np.ndarray, starts: np.ndarray, n: int, fs: float) -> np.ndarray:
    acc = np.zeros(n // 2 + 1)
    for _, p in _window_psds(x, starts, n, fs):
        acc += p.sum(axis=0)
    return acc / max(len(starts), 1)


def _band_rms(f: np.ndarray, psd: np.ndarray, lo: float, hi: float | None) -> float | None:
    df = f[1] - f[0]
    hi = f[-1] + df if hi is None else hi
    if lo >= f[-1]:
        return None
    sel = (f >= lo) & (f < hi) & (f > 0)
    return float(np.sqrt(psd[sel].sum() * df))


def _bands(f: np.ndarray, psd: np.ndarray) -> dict[str, float]:
    out = {}
    for lo, hi in BANDS:
        r = _band_rms(f, psd, lo, hi)
        if r is not None:
            out[f"{lo}-{hi}" if hi else f"{lo}+"] = r
    return out


def _db(p: np.ndarray) -> np.ndarray:
    return 10 * np.log10(np.maximum(p, 1e-12))


def _peaks(f: np.ndarray, psd: np.ndarray, fmin: float = 25.0, top: int = 4, prom: float = 6.0) -> list[dict]:
    db = ndimage.uniform_filter1d(_db(psd), 3)
    df = f[1] - f[0]
    idx, props = signal.find_peaks(db, prominence=prom, distance=max(1, int(8 / df)))
    keep = f[idx] >= fmin
    idx, pr = idx[keep], props["prominences"][keep]
    order = np.argsort(db[idx])[::-1][:top]
    return [{"hz": float(f[idx[i]]), "db": float(db[idx[i]]), "prominence_db": float(pr[i])} for i in order]


def _delay_ms(x: np.ndarray, y: np.ndarray, mask: np.ndarray, fs: float) -> float | None:
    """Low-frequency group delay of y behind x: weighted median of -phase/(2*pi*f) over coherent 4-60 Hz bins.

    Cross-correlation can't resolve a 1-2 ms lag at 1 kHz (the flight-motion peak is too broad) and reads low; the
    cross-spectrum phase does (checked against PT1 filters of known delay). Below ~700 Hz log rate, aliased noise
    lands in the fit band and the estimate is garbage, so it isn't attempted."""
    n = _nfft(fs)
    starts = _win_starts(mask, n, n // 2)
    if len(starts) < 4 or fs < 700:
        return None
    f = np.fft.rfftfreq(n, 1 / fs)
    w = np.hanning(n)
    sxy = np.zeros(len(f), complex)
    sxx, syy = np.zeros(len(f)), np.zeros(len(f))
    off = np.arange(n)
    for i in range(0, len(starts), 256):
        st = starts[i:i + 256, None] + off
        X = np.fft.rfft((x[st] - x[st].mean(axis=1, keepdims=True)) * w, axis=1)
        Y = np.fft.rfft((y[st] - y[st].mean(axis=1, keepdims=True)) * w, axis=1)
        sxy += (np.conj(X) * Y).sum(axis=0)
        sxx += (np.abs(X) ** 2).sum(axis=0)
        syy += (np.abs(Y) ** 2).sum(axis=0)
    coh = np.abs(sxy) ** 2 / (sxx * syy + 1e-30)
    sel = (f >= 4) & (f <= min(60.0, 0.12 * fs)) & (coh > 0.9)
    if sel.sum() < 3:
        return None
    tau = -np.angle(sxy[sel]) / (2 * np.pi * f[sel]) * 1000
    o = np.argsort(tau)
    cw = np.cumsum((coh[sel] * sxx[sel])[o])
    return float(tau[o][np.searchsorted(cw, cw[-1] / 2)])


def _runs(mask: np.ndarray) -> list[tuple[int, int]]:
    d = np.diff(np.concatenate([[0], mask.astype(np.int8), [0]]))
    return list(zip(np.where(d == 1)[0], np.where(d == -1)[0]))


def _alias(f: np.ndarray, fs: float) -> np.ndarray:
    return np.abs((f + fs / 2) % fs - fs / 2)


# --- analyses -------------------------------------------------------------------------------------------------------
@dataclass
class _Ctx:
    L: _Log
    findings: list[dict] = field(default_factory=list)

    def add(self, severity: str, area: str, message: str, evidence: Any = None, interpretation: str | None = None):
        f: dict[str, Any] = {"severity": severity, "area": area, "message": message}
        if evidence is not None:
            f["evidence"] = evidence
        if interpretation:
            f["interpretation"] = interpretation
        self.findings.append(f)


def _gyro_noise(c: _Ctx) -> tuple[dict, dict]:
    L = c.L
    n = _nfft(L.fs)
    starts = _win_starts(L.flying, n, n // 2)
    out: dict[str, Any] = {"psd_resolution_hz": L.fs / n, "nyquist_hz": L.fs / 2, "windows": int(len(starts)),
                           "unfiltered_source": L.avail["gyro_unfiltered"],
                           "units": "band RMS in deg/s (0-50 Hz is mostly intentional flight motion); peaks in "
                                    "dB re (deg/s)^2/Hz"}
    spectra: dict[str, Any] = {"f": np.fft.rfftfreq(n, 1 / L.fs)}
    if len(starts) < 4:
        out["error"] = "not enough in-flight data for spectra"
        return out, spectra
    f = spectra["f"]
    for i, ax in enumerate(AXES):
        a: dict[str, Any] = {}
        for key, name in (("gyro_unf", "unfiltered"), ("gyro", "filtered")):
            x = L.s.get(key)
            if x is None or x[i] is None:
                continue
            psd = _mean_psd(x[i], starts, n, L.fs)
            spectra[(key, i)] = psd
            a[name] = {"rms_above_50hz": _band_rms(f, psd, 50, None), "bands": _bands(f, psd), "peaks": _peaks(f, psd)}
        if "unfiltered" in a and "filtered" in a:
            pu, pf = spectra[("gyro_unf", i)], spectra[("gyro", i)]
            a["filter_attenuation_db"] = {
                b: 20 * np.log10(max(a["filtered"]["bands"][b], 1e-9) / max(v, 1e-9))
                for b, v in a["unfiltered"]["bands"].items() if b != "0-50"}
            a["filter_delay_ms"] = _delay_ms(L.s["gyro_unf"][i], L.s["gyro"][i], L.flying, L.fs)
            a["noise_reduction_above_50hz_db"] = 20 * np.log10(
                max(_band_rms(f, pf, 50, None), 1e-9) / max(_band_rms(f, pu, 50, None), 1e-9))
        out[ax] = a
    return out, spectra


def _harmonic_mask(f0s: np.ndarray, f: np.ndarray, fs: float) -> np.ndarray:
    """Spectrum bins within +-max(1.5 bins, 3%) of each motor's 1x/2x/3x line, folded about Nyquist."""
    df = f[1] - f[0]
    m = np.zeros(len(f), bool)
    for f0 in f0s:
        for h in (1, 2, 3):
            half = max(1.5 * df, 0.03 * h * f0)
            fa = _alias(np.arange(h * f0 - half, h * f0 + half + df / 4, df / 2), fs)
            m[np.clip(np.round(fa / df).astype(int), 0, len(f) - 1)] = True
    return m


def _wcorr(x: np.ndarray, y: np.ndarray, w: np.ndarray) -> float:
    mx, my = np.average(x, weights=w), np.average(y, weights=w)
    sx, sy = np.average((x - mx) ** 2, weights=w), np.average((y - my) ** 2, weights=w)
    return float(np.average((x - mx) * (y - my), weights=w) / np.sqrt(sx * sy)) if sx > 0 and sy > 0 else 0.0


def _noise_vs_throttle(c: _Ctx) -> tuple[dict, dict]:
    """Throttle-binned spectra: a peak that moves with throttle/RPM is motor noise, one that stays put is a resonance."""
    L = c.L
    thr = L.s["throttle"]
    key = "gyro_unf" if L.avail["gyro_unfiltered"] else "gyro"
    if thr is None or L.s["gyro"][0] is None:
        return {"error": "no throttle or gyro data"}, {}
    n = _nfft(L.fs)
    starts = _win_starts(L.flying, n, n // 2)
    if len(starts) < 10:
        return {"error": "not enough in-flight data"}, {}
    f = np.fft.rfftfreq(n, 1 / L.fs)
    df = f[1] - f[0]
    nb = 20
    wbin = np.clip((np.array([thr[s:s + n].mean() for s in starts]) * nb).astype(int), 0, nb - 1)
    cnt = np.bincount(wbin, minlength=nb)
    band = f >= 50
    # motor lines per window, from RPM telemetry; only windows where every motor holds its speed (+-7.5%)
    mhz = L.s["motor_hz"]
    hsel = wmot = None
    if mhz is not None:
        q = np.array([np.percentile(mhz[:, s0:s0 + n], [10, 50, 90], axis=1) for s0 in starts])  # win x 3 x motor
        wmot = q[:, 1]
        steady = np.all((q[:, 2] - q[:, 0]) < 0.15 * np.maximum(wmot, 1), axis=1) & (wmot.min(axis=1) > 20)
        hsel = np.zeros((len(starts), len(f)), bool)
        for j in np.flatnonzero(steady):
            hsel[j] = _harmonic_mask(wmot[j], f, L.fs) & band
    grid = {k: np.zeros((nb, len(f))) for k in (("gyro_unf", "gyro") if key == "gyro_unf" else ("gyro",))}
    harm = {k: [0.0, 0.0] for k in grid}
    for k in grid:
        for ax in (0, 1):  # roll+pitch combined: same physics, twice the averaging
            for st, p in _window_psds(L.s[k][ax], starts, n, L.fs):
                j = np.searchsorted(starts, st)
                np.add.at(grid[k], wbin[j], p)
                if hsel is not None:
                    hw = hsel[j].any(axis=1)
                    harm[k][0] += p[hsel[j]].sum()
                    harm[k][1] += p[hw][:, band].sum()
    for k in grid:
        grid[k] /= np.maximum(cnt, 1)[:, None] * 2
    centers = (np.arange(nb) + 0.5) / nb * 100
    ok = cnt >= 5
    use = ok & (centers >= 15)
    g = grid[key]
    mot_bin = np.full(nb, np.nan)
    if wmot is not None:
        for b in np.flatnonzero(ok):
            mot_bin[b] = np.median(wmot[wbin == b].mean(axis=1))
    # fixed-frequency peaks first: same frequency across >=20% of throttle, and not a motor line in those bins
    pk = []
    for b in np.flatnonzero(use):
        bmask = None
        if wmot is not None:  # every motor speed seen in this bin, p10..p90
            lo, hi = np.percentile(wmot[wbin == b], [10, 90])
            bmask = _harmonic_mask(np.arange(lo, hi + 1e-9, max(df, 0.02 * lo)), f, L.fs)
        for p in _peaks(f, g[b], fmin=60, top=4, prom=8):
            k = int(round(p["hz"] / df))
            if bmask is None or not bmask[max(k - 1, 0):k + 2].any():
                pk.append((p["hz"], b))
    fixed = []
    for hz in sorted({p[0] for p in pk}):
        bins = sorted({b for fz, b in pk if abs(fz - hz) <= max(2 * df, 0.03 * hz)})
        if (len(bins) >= max(4, int(0.4 * use.sum())) and centers[bins[-1]] - centers[bins[0]] >= 20
                and not any(abs(hz - x["hz"]) <= max(2 * df, 0.03 * hz) for x in fixed)):
            fixed.append({"hz": hz, "throttle_bins_present": len(bins), "of_bins": int(use.sum()),
                          "throttle_range_pct": [float(centers[bins[0]]), float(centers[bins[-1]])]})
    # then the moving ridge, with the fixed lines masked so a resonance can't hide the throttle trend
    hf = (f >= 60) & (f <= 0.95 * L.fs / 2)
    for x in fixed:
        hf &= np.abs(f - x["hz"]) > max(3 * df, 0.04 * x["hz"])
    ridge = np.full(nb, np.nan)
    rms_hf = np.full(nb, np.nan)
    match: list[int | None] = [None] * nb
    for b in np.flatnonzero(ok):
        db = ndimage.uniform_filter1d(_db(g[b]), 5)
        ridge[b] = f[hf][np.argmax(db[hf])]
        rms_hf[b] = _band_rms(f, g[b], 50, None) / np.sqrt(2)
        if wmot is not None:  # any motor's line counts: motors on one quad often run 10% apart
            lo, hi = np.percentile(wmot[wbin == b], [5, 95])
            for h in (1, 2, 3):
                fa = _alias(np.arange(h * lo * 0.97, h * hi * 1.03 + df, df / 2), L.fs)
                if np.min(np.abs(fa - ridge[b])) <= 2 * df:
                    match[b] = h
                    break
    out: dict[str, Any] = {"signal": f"{'unfiltered' if key == 'gyro_unf' else 'filtered'} gyro, roll+pitch",
                           "throttle_bin_pct": centers[ok].round(1).tolist(),
                           "windows_per_bin": cnt[ok].tolist(),
                           "moving_peak_hz": ridge[ok].round(0).tolist(),
                           "rms_above_50hz_dps": rms_hf[ok].tolist(),
                           "noisiest_throttle_pct": float(centers[np.nanargmax(np.where(use, rms_hf, np.nan))])
                           if use.any() else None,
                           "fixed_frequency_peaks": fixed[:4]}
    if wmot is not None:
        out["motor_fundamental_hz_by_bin"] = mot_bin[ok].round(0).tolist()
        out["moving_peak_is_motor_harmonic"] = [match[b] for b in np.flatnonzero(ok)]
    if use.sum() >= 4:
        x, y, w = centers[use], ridge[use], cnt[use].astype(float)
        r = _wcorr(x, y, w)
        slope = float(np.polyfit(x, y, 1, w=np.sqrt(w))[0]) * 10
        spread = float((y.max() - y.min()) / y.mean())
        matched = np.mean([match[b] is not None for b in np.flatnonzero(use)]) if wmot is not None else 0.0
        verdict = "no clear trend"
        if matched >= 0.6:
            verdict = "moving peak sits on motor RPM harmonics: motor/prop noise"
        elif r >= 0.8 and slope > 0 and spread > 0.25:
            verdict = "moving peak rises with throttle: motor/prop noise"
        elif r <= -0.8 and spread > 0.25 and L.fs < 2000:
            verdict = "moving peak falls with throttle: likely motor noise above Nyquist, aliased down"
        out["throttle_tracking"] = {"slope_hz_per_10pct": slope, "r_weighted": r, "relative_spread": spread,
                                    "verdict": verdict}
    if hsel is not None and hsel.any():
        frac = {("unfiltered" if k == "gyro_unf" else "filtered"): v[0] / v[1] for k, v in harm.items() if v[1]}
        hw = hsel.any(axis=1)
        fm = mhz[:, L.flying]
        out["motor_harmonics"] = {
            "source": L.avail["motor_rpm"], "steady_windows": int(hw.sum()),
            "motor_fundamental_hz_p5_p50_p95": np.percentile(fm, [5, 50, 95]).round(0).tolist(),
            "energy_fraction_near_1x_2x_3x": frac,
            "fraction_if_noise_were_uniform": float(hsel[hw].sum() / (hw.sum() * band.sum())),
            "aliased": bool(np.percentile(fm, 95) * 3 > L.fs / 2)}
    return out, {"grid": grid, "f": f, "centers": centers, "cnt": cnt}


def _dterm_noise(c: _Ctx) -> tuple[dict, dict]:
    L = c.L
    n = _nfft(L.fs)
    starts = _win_starts(L.flying, n, n // 2)
    f = np.fft.rfftfreq(n, 1 / L.fs)
    out: dict[str, Any] = {"units": "% of motor range (PID units / 10)"}
    spectra = {}
    if len(starts) < 4:
        return {"error": "not enough in-flight data"}, spectra
    for i, ax in enumerate(AXES):
        d = L.s["D"][i]
        if d is None:
            continue
        psd = _mean_psd(d / 10, starts, n, L.fs)
        spectra[i] = psd
        e: dict[str, Any] = {"rms_total": float(np.std(d[L.flying]) / 10), "rms_above_100hz": _band_rms(f, psd, 100, None),
                             "bands": _bands(f, psd), "peaks": _peaks(f, psd)}
        if L.s["gyro"][i] is not None:
            dg = -np.gradient(L.s["gyro"][i]) * L.fs
            e["filter_delay_ms_vs_gyro_derivative"] = _delay_ms(dg, d, L.flying, L.fs)
        out[ax] = e
    if not any(x is not None for x in L.s["D"]):
        out["error"] = "no axisD fields"
    return out, spectra


def _step_response(c: _Ctx) -> tuple[dict, dict]:
    L = c.L
    sp, gy = L.s["setpoint"], L.s["gyro"]
    if sp is None:
        return {"error": "no setpoint fields (pre-4.0 log): step response needs setpoint"}, {}
    fs = L.fs
    n = int(round(2 * fs))
    pad = int(round(0.1 * fs))
    rlen = int(round(0.5 * fs))
    t_ms = np.arange(rlen + 1) / fs * 1000
    ss = (t_ms > 200) & (t_ms < 500)
    starts = _win_starts(L.flying, n, n // 4)
    w = np.hanning(n)
    out: dict[str, Any] = {"method": "PIDtoolbox-style Wiener deconvolution, 2 s windows, >=20 deg/s input",
                           "units": "normalised to steady state = 1"}
    if fs < 500:
        out["note"] = f"{fs:.0f} Hz log: timing resolution is {1000 / fs:.0f} ms, so latency/rise times are coarse"
    curves = {"t_ms": t_ms}
    ff = _hnum(L.h, "ff_weight", "feedforward_weight")
    for i, ax in enumerate(AXES):
        if sp[i] is None or gy[i] is None:
            continue
        use = [s0 for s0 in starts if np.max(np.abs(sp[i][s0:s0 + n])) >= 20]
        if len(use) < 3:
            out[ax] = {"windows_used": 0, "note": "not enough stick input on this axis"}
            continue
        idx = np.array(use)[:, None] + np.arange(n)
        a = np.pad(gy[i][idx] * w, ((0, 0), (pad, pad)))
        b = np.pad(sp[i][idx] * w, ((0, 0), (pad, pad)))
        G = np.fft.fft(a, axis=1) / a.shape[1]
        H = np.fft.fft(b, axis=1) / b.shape[1]
        imp = np.real(np.fft.ifft(G * np.conj(H) / (H * np.conj(H) + 1e-4), axis=1))
        resp = np.cumsum(imp, axis=1)[:, :rlen + 1]
        gain = resp[:, ss].mean(axis=1)
        good = (gain > 0.3) & (gain < 3)
        resp = resp[good] / gain[good, None]
        flat = (resp[:, ss].min(axis=1) > 0.5) & (resp[:, ss].max(axis=1) < 3)
        resp = resp[flat]
        if len(resp) < 3:
            out[ax] = {"windows_used": int(len(resp)), "windows_with_input": len(use),
                       "note": "too few clean windows for a reliable estimate"}
            continue
        r = resp.mean(axis=0)
        curves[ax] = (r, resp.std(axis=0))
        k_pk = int(np.argmax(r[t_ms <= 300]))

        def first(th: float) -> float | None:  # first crossing, linearly interpolated between samples
            j = np.flatnonzero(r >= th)
            if not len(j):
                return None
            j = int(j[0])
            if j == 0:
                return 0.0
            return float(t_ms[j - 1] + (th - r[j - 1]) / (r[j] - r[j - 1]) * (t_ms[j] - t_ms[j - 1]))

        t10, t50, t90 = first(0.1), first(0.5), first(0.9)
        outside = np.where(np.abs(r - 1) > 0.05)[0]
        after = r[k_pk:np.searchsorted(t_ms, 300)] - 1
        ring = int(np.sum(np.diff(np.sign(after[np.abs(after) > 0.02])) != 0))
        out[ax] = {"windows_used": int(len(resp)), "windows_with_input": len(use),
                   "latency_ms_50pct": t50,
                   "rise_time_ms_10_90": t90 - t10 if t10 is not None and t90 is not None else None,
                   "peak": float(r[k_pk]), "peak_time_ms": float(t_ms[k_pk]),
                   "overshoot_pct": max(0.0, float(r[k_pk] - 1) * 100),
                   "settling_ms_5pct": float(t_ms[outside[-1]]) if len(outside) else 0.0,
                   "ringing_crossings": ring, "peak_spread_std": float(resp[:, k_pk].std()),
                   "raw_steady_state_gain_median": float(np.median(gain[good]))}
    if isinstance(ff, list):
        out["feedforward_weight"] = ff
    _step_findings(c, out, ff)
    return out, curves


def _step_findings(c: _Ctx, sr: dict, ff: Any) -> None:
    ff_on = isinstance(ff, list) and any(ff[:2])
    ff_note = (" Feedforward is active (ff_weight %s), and it shapes this setpoint-to-gyro response too; to judge the "
               "P:D balance on its own, PIDtoolbox practice is a test flight with FF lowered or zeroed." % ff) if ff_on else ""
    for ax in ("roll", "pitch"):
        a = sr.get(ax)
        if not a or "peak" not in a:
            continue
        conf = "" if a["windows_used"] >= 10 else f" (only {a['windows_used']} windows, low confidence)"
        ev = {k: a[k] for k in ("peak", "peak_time_ms", "latency_ms_50pct", "overshoot_pct", "ringing_crossings",
                                "windows_used", "peak_spread_std")}
        if a["overshoot_pct"] > 20:
            c.add("warn", "tune", f"{ax}: step response overshoots {a['overshoot_pct']:.0f}%{conf}.", ev,
                  "Overshoot means the loop is under-damped: P and/or feedforward strong relative to D. The usual "
                  "moves are a little more D (damping) or a little less P/FF, one change at a time with a comparison "
                  "log." + ff_note)
        elif a["overshoot_pct"] > 10:
            c.add("info", "tune", f"{ax}: mild overshoot ({a['overshoot_pct']:.0f}%){conf}.", ev,
                  "Within the range many tuners accept; tighten only if the quad feels bouncy after flips/rolls.")
        if a["ringing_crossings"] >= 3 and a["overshoot_pct"] > 5:
            c.add("warn", "tune", f"{ax}: step response rings (crosses its final value {a['ringing_crossings']} "
                                  f"times in 300 ms){conf}.", ev,
                  "Ringing usually means too little damping (D low for the P in use) or excessive filter delay.")
        if a["peak"] < 1.0 and (a["latency_ms_50pct"] or 0) > 40:
            c.add("info", "tune", f"{ax}: response is slow/over-damped (50% at {a['latency_ms_50pct']:.0f} ms, never "
                                  f"overshoots){conf}.", ev,
                  "Over-damped responses usually come from D high relative to P, or low P/feedforward; heavy or "
                  "large-prop craft are naturally slower, so compare against the same quad rather than a 5-inch norm.")
    if all(sr.get(ax, {}).get("peak") for ax in ("roll", "pitch")):
        dr, dp = sr["roll"]["peak"], sr["pitch"]["peak"]
        if abs(dr - dp) > 0.15:
            c.add("info", "tune", f"roll and pitch step responses differ (peaks {dr:.2f} vs {dp:.2f}).",
                  {"roll_peak": dr, "pitch_peak": dp},
                  "Pitch usually carries more inertia, so a small difference is normal; a large one suggests the "
                  "pitch:roll PID ratio (simplified_pitch_d/pi_gain) doesn't match this frame.")


def _motors(c: _Ctx) -> dict:
    L = c.L
    m = L.s["motor"]
    if m is None:
        return {"error": "no motor fields"}
    fl = L.flying
    if fl.sum() < L.fs:
        return {"error": "not enough in-flight data"}
    mf = m[:, fl]
    top = L.s["motor_max_pct"]
    at_max = mf >= top - 0.5
    at_idle = mf <= L.idle_pct + 0.5
    out: dict[str, Any] = {"count": len(m), "idle_pct": L.idle_pct, "units": "% of full motor output",
                           "per_motor": [{"motor": i + 1, "mean": float(x.mean()), "p5": float(np.percentile(x, 5)),
                                          "p95": float(np.percentile(x, 95)), "max": float(x.max())}
                                         for i, x in enumerate(mf)],
                           "pct_time_any_at_max": float(at_max.any(axis=0).mean() * 100),
                           "pct_time_at_max_per_motor": (at_max.mean(axis=1) * 100).tolist(),
                           "pct_time_any_at_idle_in_flight": float(at_idle.any(axis=0).mean() * 100)}
    # the mixer moves these limits at runtime, so the fixed header endpoints can under-count
    if (_hnum(L.h, "vbat_sag_compensation", default=0) or 0) > 0:
        out["note_max"] = "vbat_sag_compensation lowers the motor ceiling while the pack is full: time-at-max may be low"
    if (_hnum(L.h, "dyn_idle_min_rpm", default=0) or 0) > 0:
        out["note_idle"] = "dynamic idle raises the motor floor above the logged idle: time-at-idle is under-counted"
    sat = out["pct_time_any_at_max"]
    if sat > 1:
        per = out["pct_time_at_max_per_motor"]
        worst = int(np.argmax(per))
        c.add("warn" if sat > 5 else "info", "motors",
              f"motors at 100% for {sat:.1f}% of flight time (motor {worst + 1} most: {per[worst]:.1f}%).",
              {"pct_time_any_at_max": sat, "per_motor": per},
              "Saturation means the mixer ran out of authority: the PID wanted more than the motors can give, "
              "typically on punch-outs, or with high rates/very aggressive tune, a heavy or underpowered build, or a "
              "sagging pack. If one motor dominates, look at that corner (motor, prop, CG).")
    idle = out["pct_time_any_at_idle_in_flight"]
    if idle > 20:
        c.add("info", "motors", f"at least one motor sits at idle {idle:.0f}% of in-flight time.", {"pct": idle},
              "Motors bottoming out at idle limit authority on low-throttle moves (flips, dives) and can make prop "
              "wash worse; dynamic idle (dyn_idle_min_rpm, needs RPM telemetry) keeps them spinning.")
    # imbalance in steady flight: sticks near centre, mid throttle
    thr = L.s["throttle"]
    calm = fl.copy()
    for x in (L.s["setpoint"] or L.s["rc"]):  # rcCommand deflection (+-500) on pre-4.0 logs
        if x is not None:
            calm &= np.abs(x) < 30
    if thr is not None:
        calm &= (thr > 0.12) & (thr < 0.75)
    if calm.sum() > 3 * L.fs and len(m) == 4:
        mean = m[:, calm].mean(axis=1)
        dev = (mean / mean.mean() - 1) * 100
        halves = np.array_split(np.flatnonzero(calm), 2)
        dev_h = [(m[:, h].mean(axis=1) / m[:, h].mean() - 1) * 100 for h in halves]
        consistent = bool(np.all(np.sign(dev_h[0]) == np.sign(dev_h[1])) or np.max(np.abs(dev)) < 2)
        # 4 deviations summing to 0 decompose exactly into these three orthogonal contrasts (pct points)
        basis = {"rear_vs_front": [1, -1, 1, -1], "right_vs_left": [1, 1, -1, -1], "diag_m1m4_vs_m2m3": [1, -1, -1, 1]}
        comp = {k: float(np.dot(dev, v) / 4) for k, v in basis.items()}
        iterm = {ax: float(L.s["I"][i][calm].mean() / 10) for i, ax in enumerate(AXES) if L.s["I"][i] is not None}
        out["imbalance"] = imb = {
            "steady_seconds": float(calm.sum() / L.fs), "mean_pct": mean.tolist(), "deviation_from_avg_pct": dev.tolist(),
            "contrasts_pct": comp, "consistent_between_halves": consistent, "steady_iterm_pct": iterm,
            "assumes": "Betaflight QUADX order: 1 rear-right, 2 front-right, 3 rear-left, 4 front-left"}
        worst = int(np.argmax(np.abs(dev)))
        ranked = sorted(comp.items(), key=lambda kv: -abs(kv[1]))
        (k1, v1), (_, v2) = ranked[0], ranked[1]
        # pair contrast v means one pair works 2v % harder than the other
        if consistent and (abs(dev[worst]) > 8 or 2 * abs(v1) > 10):
            ev = {k: imb[k] for k in ("deviation_from_avg_pct", "contrasts_pct", "steady_iterm_pct")}
            sev = "warn" if abs(dev[worst]) > 15 or 2 * abs(v1) > 20 else "info"
            if abs(v1) >= 1.8 * abs(v2):
                msg, why = {
                    "rear_vs_front": (f"{'rear' if v1 > 0 else 'front'} motors work {2 * abs(v1):.0f}% harder than "
                                      f"{'front' if v1 > 0 else 'rear'} in steady flight.",
                                      "Points to the centre of gravity sitting "
                                      f"{'behind' if v1 > 0 else 'ahead of'} the motor centre (battery/camera "
                                      "position). " + ("Forward flight also loads the rear motors (they fly in the "
                                                       "front props' wash), so confirm on a hover." if v1 > 0 else
                                                       "Forward flight would bias the other way, so this is a "
                                                       "fairly clean CG signal.")),
                    "right_vs_left": (f"{'right' if v1 > 0 else 'left'} motors work {2 * abs(v1):.0f}% harder than "
                                      f"{'left' if v1 > 0 else 'right'} in steady flight.",
                                      f"Centre of gravity likely offset to the {'right' if v1 > 0 else 'left'}."),
                    "diag_m1m4_vs_m2m3": (f"diagonal pair {'1+4' if v1 > 0 else '2+3'} works {2 * abs(v1):.0f}% "
                                          "harder than the other diagonal in steady flight.",
                                          "That's a yaw-torque imbalance: a twisted arm or tilted motor, a damaged "
                                          "or mismatched prop, or a weaker motor on one diagonal."),
                }[k1]
            else:
                msg = f"motor {worst + 1} works {dev[worst]:+.0f}% vs the average in steady flight."
                why = ("A single corner out on its own: check that motor (bearings, magnets, screws touching "
                       "windings), its prop (damage, wrong pitch/type) and arm (bent).")
            c.add(sev, "motors", msg, ev, why + " The steady I-term offsets should agree before moving hardware.")
    # high-frequency content on the motor outputs = heat
    n = _nfft(L.fs)
    starts = _win_starts(fl, n, n // 2)
    if len(starts) >= 4:
        f = np.fft.rfftfreq(n, 1 / L.fs)
        out["hf_noise_rms_pct_above_100hz"] = [_band_rms(f, _mean_psd(x, starts, n, L.fs), 100, None) for x in m]
    mhz = L.s["motor_hz"]
    if mhz is not None:
        rpm = mhz * 60
        cmd_on = m > L.idle_pct + 10
        drop = (rpm < 100) & cmd_on & fl
        out["rpm"] = {"source": L.avail["motor_rpm"],
                      "mean_rpm_in_flight": rpm[:, fl].mean(axis=1).round(0).tolist(),
                      "max_rpm": rpm.max(axis=1).round(0).tolist(),
                      "pct_time_rpm_zero_while_commanded": (drop.mean(axis=1) * 100).tolist()}
        if np.max(out["rpm"]["pct_time_rpm_zero_while_commanded"]) > 0.5:
            c.add("warn", "motors", "RPM telemetry drops to zero while the motor is commanded well above idle.",
                  out["rpm"]["pct_time_rpm_zero_while_commanded"],
                  "Either bidirectional DShot telemetry errors (RPM filter loses that motor) or a real desync; "
                  "check ESC firmware/settings and the motor wire/solder joints.")
        # RPM per unit command, a weak motor/prop spins slower for the same command
        eff = []
        for i in range(len(m)):
            sel = fl & cmd_on[i] & (rpm[i] > 100)
            eff.append(float(np.median(rpm[i][sel] / m[i][sel])) if sel.sum() > L.fs else np.nan)
        eff_a = np.array(eff)
        if np.all(np.isfinite(eff_a)):
            rel = (eff_a / eff_a.mean() - 1) * 100
            out["rpm"]["rpm_per_command_vs_avg_pct"] = rel.tolist()
            if np.max(np.abs(rel)) > 7:
                k = int(np.argmax(np.abs(rel)))
                c.add("info", "motors", f"motor {k + 1} spins {rel[k]:+.0f}% vs average for the same command.",
                      rel.tolist(), "Different RPM for the same throttle points at that motor/prop (load, damage, "
                                    "different prop) or mixed motor KV; confirm by swapping props.")
    return out


def _tracking(c: _Ctx) -> dict:
    L = c.L
    sp, gy = L.s["setpoint"], L.s["gyro"]
    if sp is None:
        return {"error": "no setpoint fields"}
    fl = L.flying
    if fl.sum() < L.fs:
        return {"error": "not enough in-flight data"}
    out: dict[str, Any] = {"units": "deg/s"}
    for i, ax in enumerate(AXES):
        if sp[i] is None or gy[i] is None:
            continue
        e = (sp[i] - gy[i])[fl]
        s = sp[i][fl]
        calm = np.abs(s) < 20
        out[ax] = {"error_rms": float(np.sqrt(np.mean(e ** 2))),
                   "error_rms_pct_of_setpoint_rms": float(np.sqrt(np.mean(e ** 2)) / np.std(s) * 100)
                   if np.std(s) > 5 else None,  # meaningless when the axis was barely commanded
                   "error_rms_calm_sticks": float(np.sqrt(np.mean(e[calm] ** 2))) if calm.any() else None,
                   "setpoint_max": float(np.max(np.abs(s)))}
    return out


def _propwash(c: _Ctx) -> dict:
    """Throttle chops (fast drop to low throttle) followed by 20-100 Hz error oscillation on roll/pitch."""
    L = c.L
    thr, sp, gy = L.s["throttle"], L.s["setpoint"], L.s["gyro"]
    if thr is None or sp is None or L.fs < 250:
        return {"error": "needs throttle, setpoint and >=250 Hz logging"}
    fs = L.fs
    b, a = signal.butter(2, 10 / (fs / 2))
    ts = signal.filtfilt(b, a, thr)
    w = int(0.3 * fs) | 1
    prev_max = ndimage.maximum_filter1d(ts, w, origin=(w - 1) // 2)
    cand = (prev_max - ts >= 0.25) & (ts <= 0.35) & L.flying
    events = []
    for s0, _ in _runs(cand):
        if not events or s0 - events[-1] > 1.5 * fs:
            events.append(s0)
    hi = min(100.0, 0.45 * fs)
    bb, ab = signal.butter(2, [20 / (fs / 2), hi / (fs / 2)], btype="band")
    err = [signal.filtfilt(bb, ab, sp[i] - gy[i]) for i in (0, 1) if sp[i] is not None and gy[i] is not None]
    if not err:
        return {"error": "no roll/pitch setpoint/gyro"}
    win = int(0.8 * fs)
    pw = np.zeros(len(thr), bool)
    for e0 in events:
        pw[e0:e0 + win] = True
    pw &= L.flying
    base = L.flying & ~ndimage.binary_dilation(pw, np.ones(int(fs))) & (thr > 0.25)
    for x in sp[:3]:
        if x is not None:
            base &= np.abs(x) < 100
    rms = lambda m: float(np.sqrt(np.mean(np.concatenate([e[m] ** 2 for e in err])))) if m.sum() > 10 else None
    out: dict[str, Any] = {"throttle_chops": len(events), "chop_times_s": [float(L.t[e]) for e in events[:10]],
                           "band_hz": [20, hi], "units": "deg/s RMS of band-passed setpoint-gyro error, roll+pitch",
                           "rms_after_chops": rms(pw), "rms_cruise_baseline": rms(base)}
    if len(events) >= 2 and out["rms_after_chops"] and out["rms_cruise_baseline"]:
        ratio = out["rms_after_chops"] / out["rms_cruise_baseline"]
        out["ratio"] = ratio
        n = min(_nfft(fs) // 2, win)
        segs = [e[s0:s0 + win] for s0 in events for e in err if s0 + win <= len(e)]
        if segs:
            f, p = signal.welch(np.concatenate(segs), fs, nperseg=n)
            sel = (f >= 20) & (f <= hi)
            out["dominant_hz"] = float(f[sel][np.argmax(p[sel])])
        if ratio > 2 and out["rms_after_chops"] > 5:
            c.add("warn", "tune", f"prop-wash oscillation after throttle chops: {out['rms_after_chops']:.1f} deg/s "
                                  f"RMS ({ratio:.1f}x cruise) around {out.get('dominant_hz', 0):.0f} Hz over "
                                  f"{len(events)} chops.",
                  {k: out.get(k) for k in ("throttle_chops", "rms_after_chops", "rms_cruise_baseline", "ratio",
                                           "dominant_hz")},
                  "Some prop wash is aerodynamics. What helps in software: enough D / D-max for damping, less "
                  "gyro/D-term filter delay (the RPM filter is what makes lighter filtering safe), dynamic idle, and "
                  "not saturating motors at idle. Judge alongside DVR: the pilot's feel matters as much as the number.")
    return out


def _battery(c: _Ctx) -> dict:
    L = c.L
    v, amps, thr = L.s["vbat"], L.s["amps"], L.s["throttle"]
    if v is None or not L.avail["vbat"]:
        return {"error": "no vbat data (voltage sensor off or not logged)"}
    fl = L.flying & (v > 0.5)
    if fl.sum() < 2 * L.fs:
        return {"error": "not enough in-flight data"}
    v_rest = float(np.median(v[: max(int(L.fs), 10)]))
    ref = _hnum(L.h, "vbatref", default=0) or 0  # pack voltage when plugged in, same units as vbatLatest
    v_ref = ref / (100.0 if L.ver >= (4, 0, 0) else 10.0) if ref else v_rest
    cells = int(np.ceil(max(v_ref, v_rest) / 4.35 - 0.05)) if v_rest > 2 else None
    vf = v[fl]
    out: dict[str, Any] = {"v_start_rest": v_rest, "cells_estimated": cells, "v_min": float(vf.min()),
                           "v_p1": float(np.percentile(vf, 1)), "v_mean": float(vf.mean()),
                           "v_end": float(np.median(v[fl][-max(int(L.fs), 10):]))}
    if cells:
        out["per_cell"] = {k: out[k] / cells for k in ("v_start_rest", "v_min", "v_p1", "v_mean", "v_end")}
    t = L.t[fl]
    if thr is not None and np.std(thr[fl]) > 0.05:
        X = np.column_stack([np.ones(fl.sum()), t, thr[fl]])
        coef = np.linalg.lstsq(X, vf, rcond=None)[0]
        out["sag_v_at_full_throttle"] = float(-coef[2])
        if cells:
            out["sag_v_per_cell_at_full_throttle"] = float(-coef[2] / cells)
    if amps is not None and L.avail["current"]:
        af = amps[fl]
        out["current_a"] = {"mean": float(af.mean()), "p95": float(np.percentile(af, 95)), "max": float(af.max())}
        if L.s["mah"] is not None:
            out["mah_used"] = float(L.s["mah"][-1] - L.s["mah"][0])
        if np.std(af) > 1 and cells:
            X = np.column_stack([np.ones(fl.sum()), t, af])
            r_cell = -np.linalg.lstsq(X, vf, rcond=None)[0][2] * 1000 / cells
            if 0.8 < r_cell < 60:  # LiPo cells are ~2-15 mOhm; outside this the current scale is what's wrong
                out["pack_resistance_mohm"] = r_cell * cells
                out["resistance_mohm_per_cell"] = r_cell
            else:
                out["current_note"] = (f"voltage-vs-current slope implies {r_cell:.1f} mOhm/cell, which is not "
                                       "physical: the current sensor scale/offset is probably miscalibrated")
    elif amps is not None:
        out["current_note"] = "current reads ~0 A: sensor not configured/calibrated"
    if cells:
        pc = out["per_cell"]
        if pc["v_start_rest"] < 3.9:
            c.add("info", "battery", f"pack was at {pc['v_start_rest']:.2f} V/cell when the log started "
                                     f"({cells}S assumed): not a fresh charge.", {"v_start_rest": v_rest},
                  "Fine if it's a second flight on the pack; it does mean less headroom and more sag than a full pack.")
        if pc["v_p1"] < 3.3:
            c.add("warn" if pc["v_p1"] < 3.0 else "info", "battery",
                  f"pack dipped to {pc['v_p1']:.2f} V/cell under load (1st percentile, {cells}S assumed).",
                  {"v_p1": out["v_p1"], "v_min": out["v_min"], "cells": cells},
                  "Hard on the pack and costs thrust at the end of the flight; land earlier or check the pack's health.")
        sag = out.get("sag_v_per_cell_at_full_throttle")
        if sag is not None and sag > 0.6:
            c.add("info", "battery", f"voltage sag ~{sag:.2f} V/cell at full throttle.",
                  {"sag_v_at_full_throttle": out["sag_v_at_full_throttle"]},
                  "Large sag means high internal resistance (aged or undersized pack for this power level) and "
                  "throttle/PID feel that changes through the flight (vbat_sag_compensation can help).")
    return out


def _anomalies(c: _Ctx, raw: bytes, seg: tuple[int, int], stats: dict) -> dict:
    L = c.L
    fs = L.fs
    out: dict[str, Any] = {}
    dt = np.diff(L.raw_t_us)
    med = float(np.median(dt))
    inb = dt[(dt > 0.5 * med) & (dt < 1.5 * med)]
    gaps = dt > 4 * med
    out["timing"] = {"log_interval_us_median": med, "jitter_pct": float(np.std(inb) / med * 100),
                     "gaps_over_4x": int(gaps.sum()), "gap_total_ms": float((dt[gaps].sum()) / 1000),
                     "corrupt_frames": stats.get("corrupt_frames", 0)}
    if gaps.sum() > 5 or stats.get("corrupt_frames", 0) > 20:
        c.add("info", "logging", f"{int(gaps.sum())} gaps in the log ({out['timing']['gap_total_ms']:.0f} ms) and "
                                 f"{stats.get('corrupt_frames', 0)} corrupt frames.", out["timing"],
              "Usually the logging device can't keep up (slow SD card, flash nearly full, rate too high for serial "
              "logging). Analysis skips the gaps, but very gappy logs reduce confidence.")
    # gyro clipping, uncommanded only
    sp = L.s["setpoint"]
    for key in ("gyro_unf", "gyro"):
        x = L.s.get(key)
        if x is None:
            continue
        clip = np.zeros(len(L.t), bool)
        for i in range(3):
            if x[i] is None:
                continue
            hit = np.abs(x[i]) >= 0.98 * GYRO_FULL_SCALE
            if sp is not None and sp[i] is not None:
                hit &= np.abs(sp[i]) < 0.75 * GYRO_FULL_SCALE
            clip |= hit
        if clip.any():
            runs = _runs(clip)
            out.setdefault("gyro_clipping", {})[key] = {"samples": int(clip.sum()), "events": len(runs),
                                                        "first_times_s": [float(L.t[a]) for a, _ in runs[:5]]}
    if "gyro_clipping" in out:
        c.add("warn", "health", "gyro hit its +-2000 deg/s full scale without being commanded to.",
              out["gyro_clipping"],
              "Isolated events are usually crashes/impacts. Repeated clipping in normal flight means the gyro is "
              "being overwhelmed by vibration (bad prop/bearing, loose stack, no soft mounting) and the PID loop is "
              "flying on corrupt data.")
    if L.s["acc"] is not None:
        mag = np.sqrt(sum(a ** 2 for a in L.s["acc"]))
        hits = _runs(mag > 8)
        out["accel"] = {"max_g": float(mag.max()), "impacts_over_8g": len(hits),
                        "impact_times_s": [float(L.t[a]) for a, _ in hits[:5]]}
    # uncommanded rotation: large sustained error (crash, desync, loss of control)
    if sp is not None:
        bad = np.zeros(len(L.t), bool)
        for i in range(3):
            if sp[i] is not None and L.s["gyro"][i] is not None:
                bad |= np.abs(sp[i] - L.s["gyro"][i]) > 500
        bad &= L.flying
        ev = [(a, b) for a, b in _runs(bad) if (b - a) > 0.05 * fs]
        if ev:
            out["uncommanded_motion"] = [{"t_s": float(L.t[a]), "duration_ms": float((b - a) / fs * 1000)}
                                         for a, b in ev[:8]]
            c.add("warn", "health", f"{len(ev)} episode(s) where the craft rotated >500 deg/s away from setpoint "
                                    f"for >50 ms.", out["uncommanded_motion"][:5],
                  "Crashes/impacts look like this; so do motor desyncs and prop strikes in the air. Check the motor "
                  "outputs at those times: one motor pinned at 100% while the craft still tumbles points to a desync.")
    m = L.s["motor"]
    if m is not None and len(m) >= 4:
        top = L.s["motor_max_pct"] - 1
        others = (m.sum(axis=0)[None, :] - m) / (len(m) - 1)
        pinned = (m >= top) & (others < 50) & L.flying[None, :]
        ev = [(k, a, b) for k in range(len(m)) for a, b in _runs(pinned[k]) if (b - a) > 0.1 * fs]
        if ev:
            out["single_motor_pinned"] = [{"motor": k + 1, "t_s": float(L.t[a]), "duration_ms": float((b - a) / fs * 1e3)}
                                          for k, a, b in ev[:8]]
            c.add("warn", "health", "a single motor sat at 100% while the others averaged <50% (>100 ms).",
                  out["single_motor_pinned"][:5],
                  "The PID asking one motor for everything it has: classic signature of that motor/ESC losing sync, "
                  "a broken/missing prop, or a crash. If it happens mid-flight without an impact, suspect a desync.")
    # failsafe / RX (slow-frame fields; ignore the zero-filled stretch before the first S frame)
    known = L.valid.copy()
    known[:L.slow_from] = False
    fsp = L.s["failsafePhase"]
    if fsp is not None and np.any(fsp[known] > 0):
        out["failsafe"] = [{"t_s": float(L.t[a]), "duration_s": float((b - a) / fs),
                            "phase": _FAILSAFE_PHASE[int(fsp[a:b].max())] if fsp[a:b].max() < len(_FAILSAFE_PHASE)
                            else int(fsp[a:b].max())} for a, b in _runs((fsp > 0) & known)[:8]]
        c.add("error", "health", f"failsafe engaged {len(out['failsafe'])} time(s).", out["failsafe"],
              "Radio link was lost long enough for Betaflight's failsafe to act. Unless this was a deliberate "
              "failsafe/GPS Rescue test (radio switched off), check antenna placement/damage, RX wiring and range, "
              "and confirm failsafe does what the pilot expects.")
    rx = L.s["rxSignalReceived"]
    if rx is not None and not np.any(rx[known] == 1):
        out["rx_signal_lost"] = "no RX signal anywhere in the log (bench/USB session or receiver not connected)"
    elif rx is not None and np.any(rx[known] == 0):
        runs = _runs((rx == 0) & known)
        out["rx_signal_lost"] = {"episodes": len(runs), "total_s": float(sum(b - a for a, b in runs) / fs),
                                 "first_times_s": [float(L.t[a]) for a, _ in runs[:5]]}
        c.add("warn", "health", f"RX signal lost {len(runs)} time(s), {out['rx_signal_lost']['total_s']:.2f} s total.",
              out["rx_signal_lost"], "Short drops are covered by failsafe stage 1 (hold); repeated ones mean a "
                                     "marginal link.")
    fm = L.s["flightModeFlags"]
    if fm is not None and known.any():
        modes = {}
        for bit, name in enumerate(_box_names(L.ver)[:32]):
            on = (fm[known] >> bit) & 1
            if on.any() and name != "ARM":
                modes[name] = float(on.mean() * 100)
        out["modes_pct_time"] = modes
        for name in ("FAILSAFE", "GPSRESCUE"):
            if modes.get(name):
                c.add("info", "health", f"{name} mode was active {modes[name]:.1f}% of the log.", modes)
    # end of log: clean end marker / disarm reason (the reference decoder drops these events)
    s, e = seg
    end = raw.rfind(b"E\xffEnd of log\x00", s, e)
    dis = re.search(rb"E\x0f([\x00-\x7f])E\xffEnd of log\x00", raw[max(s, end - 8):e]) if end >= 0 else None
    reason = (_DISARM_REASON[dis[1][0]] if dis[1][0] < len(_DISARM_REASON) else int(dis[1][0])) if dis else None
    out["log_end"] = le = {"clean": end >= 0, "disarm_reason": reason}
    last = np.flatnonzero(L.valid)[-max(int(0.5 * fs), 1):]  # final 0.5 s before logging stopped
    if m is not None:
        le["motors_above_idle_pct_at_end"] = float(m[:, last].mean() - L.idle_pct)
    if L.s["throttle"] is not None:
        le["throttle_pct_at_end"] = float(L.s["throttle"][last].mean() * 100)
    if fm is not None and len(last):
        # what was flying the quad when it ended: a GPS Rescue / alt-hold touchdown disarms
        # with the motors still at hover power, which is not a drop from the air
        on = np.bitwise_or.reduce(fm[last].astype(np.int64))
        le["modes_at_end"] = [n for b, n in enumerate(_box_names(L.ver)[:32]) if (on >> b) & 1 and n != "ARM"]
    if fsp is not None and len(last) and np.any(fsp[last] > 0):  # failsafe-started rescues set no mode switch
        ph = int(fsp[last].max())
        le["failsafe_phase_at_end"] = _FAILSAFE_PHASE[ph] if ph < len(_FAILSAFE_PHASE) else ph
    autoland = set(le.get("modes_at_end", ())) & AUTOLAND_MODES
    if le.get("failsafe_phase_at_end") in ("GPS_RESCUE", "AUTOPILOT", "LANDING", "LANDED"):
        autoland.add("FAILSAFE")
    in_air = le.get("motors_above_idle_pct_at_end", 0) > 15
    if end < 0:
        c.add("warn" if in_air else "info", "health",
              "log stops without an end-of-log marker" + (" while the motors were working." if in_air else "."), le,
              "The FC stopped logging abruptly: battery unplugged or ejected while armed, a crash/brownout, or the "
              "flash filled up." + (" Motors were well above idle, so this happened in the air." if in_air else ""))
    elif reason in ("LANDING", "GPS_RESCUE") and autoland:
        c.add("info", "health", f"disarmed automatically ({reason}) at touchdown while "
                                f"{'/'.join(sorted(autoland))} was landing it.", le,
              "Normal end of an automatic landing: the motors are still at hover power when touchdown is detected.")
    elif reason in ("FAILSAFE", "CRASH_PROTECTION", "RUNAWAY_TAKEOFF", "CRASHFLIP", "GPS_RESCUE", "LANDING"):
        c.add("warn" if in_air or reason in ("FAILSAFE", "RUNAWAY_TAKEOFF") else "info", "health",
              f"disarmed automatically ({reason})" + (" while the motors were still working, i.e. in the air."
                                                      if in_air else "."), le,
              "An automatic disarm in the air drops the craft. LANDING/GPS_RESCUE disarms come from landing "
              "detection (e.g. GPS Rescue's disarm threshold): check it isn't triggering early."
              if in_air and reason in ("LANDING", "GPS_RESCUE") else None)
    return out


# modes that fly the quad down and disarm it on touchdown (DISARM_REASON_LANDING)
AUTOLAND_MODES = {"GPSRESCUE", "ALTHOLD", "POSHOLD", "FAILSAFE", "AUTOPILOT"}


def _logging_findings(c: _Ctx) -> None:
    L = c.L
    if L.fs < 1400:
        c.add("info", "logging", f"log rate is {L.fs:.0f} Hz, so the spectrum stops at {L.fs / 2:.0f} Hz and "
                                 "anything above folds back into it.", {"log_rate_hz": L.fs},
              "Fine for step response and prop wash; for filter work log at 2 kHz or more (blackbox_sample_rate) "
              "so motor noise shows up where it really is.")
    if not L.avail["gyro_unfiltered"]:
        c.add("info", "logging", "no unfiltered gyro in this log, so filter effectiveness can't be measured.",
              {"debug_mode": L.avail["debug_mode"], "fields_disabled_mask": _hnum(L.h, "fields_disabled_mask")},
              "Betaflight 4.5+ logs gyroUnfilt unless blackbox_disable_gyrounfilt is ON; on 4.4 and older set "
              "debug_mode = GYRO_SCALED.")


def _noise_findings(c: _Ctx, gyro: dict, nvt: dict, dterm: dict, motors: dict) -> None:
    L = c.L
    rp = [gyro.get(ax, {}) for ax in ("roll", "pitch")]
    unf = [a["unfiltered"]["rms_above_50hz"] for a in rp if "unfiltered" in a]
    filt = [a["filtered"]["rms_above_50hz"] for a in rp if "filtered" in a]
    filt_peaks = [p["hz"] for a in rp for p in a.get("filtered", {}).get("peaks", [])]
    bidir = _hnum(L.h, "dshot_bidir")
    trk = nvt.get("throttle_tracking", {})
    worst = nvt.get("noisiest_throttle_pct")
    mh = nvt.get("motor_harmonics")
    motor_noise = "motor" in trk.get("verdict", "")
    if mh:
        fr = mh["energy_fraction_near_1x_2x_3x"]
        base = mh["fraction_if_noise_were_uniform"]
        if fr.get("unfiltered" if "unfiltered" in fr else "filtered", 0) > max(2 * base, 0.4):
            motor_noise = True
        if fr.get("filtered", 0) > max(2 * base, 0.4) and bidir == 1:
            c.add("warn", "noise", f"{fr['filtered'] * 100:.0f}% of the filtered gyro noise above 50 Hz still sits on "
                                   "motor RPM harmonics.", mh,
                  "With the RPM filter on, motor lines should be mostly gone after filtering. Check motor_poles "
                  "matches the motors (count the magnets), rpm_filter_harmonics, and that RPM telemetry isn't "
                  "dropping out.")
    if len(unf) == 2 and max(unf) > 10 and max(unf) > 3 * min(unf):
        ax = ("roll", "pitch")[int(np.argmax(unf))]
        c.add("info", "noise", f"raw noise is concentrated on {ax} ({max(unf):.0f} vs {min(unf):.0f} deg/s RMS above "
                               "50 Hz).", {"unfiltered_rms_above_50hz": unf},
              "Motor/prop noise normally shows on both axes. One axis far worse points at something that vibrates "
              "along that axis: a loose or cracked arm, the FC/stack mounting, or a single damaged prop.")
    if unf and np.mean(unf) > 20:
        c.add("warn", "noise", f"raw gyro noise is high: {np.mean(unf):.1f} deg/s RMS above 50 Hz (roll/pitch), "
                               f"worst around {worst:.0f}% throttle." if worst else
                               f"raw gyro noise is high: {np.mean(unf):.1f} deg/s RMS above 50 Hz (roll/pitch).",
              {"unfiltered_rms_above_50hz": unf, "throttle_tracking": trk.get("verdict"), "noisiest_throttle_pct": worst},
              "Mechanical first: props (chips, balance), bent motor shafts, bearings, loose stack/frame screws, "
              "soft mounting. Filters can only hide so much before their delay hurts the tune.")
    if motor_noise:
        clean = bool(filt) and np.mean(filt) < 1.5
        c.add("info", "noise", "the dominant vibration follows motor speed: motor/prop noise.",
              {"throttle_tracking": trk, "motor_harmonics": mh, "filtered_rms_above_50hz": filt},
              "Bidirectional DShot + the RPM filter is the most effective fix for this kind of noise." if bidir == 0
              else "The filters are handling it (filtered gyro is clean)." if clean
              else "The RPM filter targets exactly this; with noise still getting through, check prop balance/damage "
                   "and motor bearings.")
    for pk in nvt.get("fixed_frequency_peaks", []):
        survives = any(abs(h - pk["hz"]) <= 0.05 * pk["hz"] for h in filt_peaks)
        c.add("warn" if survives else "info", "noise",
              f"fixed-frequency peak near {pk['hz']:.0f} Hz from {pk['throttle_range_pct'][0]:.0f}-"
              f"{pk['throttle_range_pct'][1]:.0f}% throttle; {'still visible' if survives else 'removed'} after "
              "filtering.", {**pk, "noisiest_throttle_pct": worst},
              "A line that doesn't move with throttle is a resonance: frame/arm, or something loose (stack, camera, "
              "antenna, battery strap). It is usually worst where a motor line crosses it. Tighten and check the "
              "hardware first; " + ("a static gyro notch at that frequency is the targeted software fix."
                                     if survives else "the current filters are coping, so it's a mechanical note."))
    if filt and np.mean(filt) > 3:
        c.add("warn", "noise", f"filtered gyro still carries {np.mean(filt):.1f} deg/s RMS above 50 Hz.",
              {"filtered_rms_above_50hz": filt},
              "That noise feeds the PID loop directly (and D amplifies it). Fix the source or filter more.")
    delays = [a.get("filter_delay_ms") for a in rp if a.get("filter_delay_ms") is not None]
    if delays and filt and np.mean(delays) > 3 and np.mean(filt) < 1:
        c.add("info", "noise", f"gyro filtering adds ~{np.mean(delays):.1f} ms delay while the filtered gyro is very "
                               f"clean ({np.mean(filt):.2f} deg/s above 50 Hz).",
              {"filter_delay_ms": delays, "filtered_rms_above_50hz": filt},
              "There may be room to filter less (e.g. raise the gyro filter slider), which reduces delay and helps "
              "prop wash. Change in small steps and check motor temperature.")
    d_hf = [dterm[ax]["rms_above_100hz"] for ax in ("roll", "pitch") if dterm.get(ax, {}).get("rms_above_100hz")]
    m_hf = motors.get("hf_noise_rms_pct_above_100hz") or []
    if d_hf and np.mean(d_hf) > 2:
        c.add("warn", "noise", f"D-term noise above 100 Hz is {np.mean(d_hf):.1f}% of motor range RMS (roll/pitch).",
              {"dterm_rms_above_100hz_pct": d_hf, "motor_hf_rms_pct": m_hf},
              "D-term amplifies high-frequency gyro noise straight into the motors, which is what makes motors hot. "
              "Options: fix the noise source, more D-term filtering, or less D.")
    if m_hf and np.max(m_hf) > 3:
        c.add("warn", "motors", f"motor outputs carry {np.max(m_hf):.1f}% RMS above 100 Hz.",
              {"motor_hf_rms_pct": m_hf, "dterm_rms_above_100hz_pct": d_hf},
              "High-frequency motor command noise turns into heat; check motor temperature after a hover.")


# --- plots ----------------------------------------------------------------------------------------------------------
def _plots(plots_dir: str, stem: str, spectra: dict, nvt_grid: dict, dspec: dict, curves: dict) -> list[str]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    out_dir = Path(plots_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    if nvt_grid.get("grid"):
        cols = list(nvt_grid["grid"].keys())
        f, ctr, cnt = nvt_grid["f"], nvt_grid["centers"], nvt_grid["cnt"]
        fig, axs = plt.subplots(1, len(cols), figsize=(6 * len(cols), 4.5), squeeze=False)
        for j, k in enumerate(cols):
            z = _db(nvt_grid["grid"][k]).T
            z[:, cnt < 3] = np.nan
            im = axs[0, j].pcolormesh(ctr, f, z, shading="nearest", cmap="viridis",
                                      vmin=np.nanpercentile(z, 5), vmax=np.nanpercentile(z, 99.5))
            axs[0, j].set(title=f"{'unfiltered' if k == 'gyro_unf' else 'filtered'} gyro roll+pitch",
                          xlabel="throttle %", ylabel="Hz")
            fig.colorbar(im, ax=axs[0, j], label="dB (deg/s)^2/Hz")
        fig.tight_layout()
        p = out_dir / f"{stem}_noise_vs_throttle.png"
        fig.savefig(p, dpi=110)
        plt.close(fig)
        paths.append(str(p))
    if "f" in spectra and len(spectra) > 1:
        f = spectra["f"]
        fig, axs = plt.subplots(2, 3, figsize=(15, 7), sharex=True)
        for i, ax in enumerate(AXES):
            for key, lab in (("gyro_unf", "unfiltered"), ("gyro", "filtered")):
                if (key, i) in spectra:
                    axs[0, i].plot(f, _db(spectra[(key, i)]), lw=0.8, label=lab)
            axs[0, i].set(title=f"gyro {ax}", ylabel="dB (deg/s)^2/Hz")
            axs[0, i].legend(fontsize=8)
            if i in dspec:
                axs[1, i].plot(f, _db(dspec[i]), lw=0.8, color="C3")
            else:
                axs[1, i].text(0.5, 0.5, "not logged (D = 0 on this axis)", ha="center", transform=axs[1, i].transAxes)
            axs[1, i].set(title=f"D-term {ax}", xlabel="Hz", ylabel="dB (%)^2/Hz")
        fig.tight_layout()
        p = out_dir / f"{stem}_spectra.png"
        fig.savefig(p, dpi=110)
        plt.close(fig)
        paths.append(str(p))
    if any(ax in curves for ax in AXES):
        fig, ax_ = plt.subplots(figsize=(8, 4.5))
        t = curves["t_ms"]
        for i, ax in enumerate(AXES):
            if ax in curves:
                r, sd = curves[ax]
                ax_.plot(t, r, label=ax, color=f"C{i}")
                ax_.fill_between(t, r - sd, r + sd, color=f"C{i}", alpha=0.15)
        ax_.axhline(1, color="k", lw=0.5)
        ax_.set(xlabel="ms", ylabel="normalised response", title="step response (mean +- 1 sd across windows)",
                xlim=(0, 500))
        ax_.legend()
        fig.tight_layout()
        p = out_dir / f"{stem}_step_response.png"
        fig.savefig(p, dpi=110)
        plt.close(fig)
        paths.append(str(p))
    return paths


# --- entry points ---------------------------------------------------------------------------------------------------
def _compact(x: Any) -> Any:
    if isinstance(x, dict):
        return {str(k): _compact(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_compact(v) for v in x]
    if isinstance(x, (np.bool_, bool)):
        return bool(x)
    if isinstance(x, (np.integer, int)):
        return int(x)
    if isinstance(x, (np.floating, float)):
        return None if not np.isfinite(x) else float(f"{float(x):.4g}")
    if isinstance(x, np.ndarray):
        return _compact(x.tolist())
    return x


def _fields_summary(names: list[str]) -> list[str]:
    groups: dict[str, list[int]] = {}
    order = []
    for n in names:
        m = re.match(r"(.+)\[(\d+)\]$", n)
        base, idx = (m[1], int(m[2])) if m else (n, -1)
        if base not in groups:
            order.append(base)
            groups[base] = []
        groups[base].append(idx)
    return [b if groups[b] == [-1] else f"{b}[{min(groups[b])}-{max(groups[b])}]" for b in order]


def analyze_blackbox(path: str, log_index: int | None = None, plots_dir: str | None = None) -> dict:
    """Analyze one log of a Betaflight blackbox file. `log_index` is 1-based; None picks the largest log.

    Bad input (missing file, no blackbox header, index out of range, empty log) comes back as {"error": ...}
    rather than an exception, with the file's log list when there is one, so the caller can pick another log."""
    try:
        return _analyze(path, log_index, plots_dir)
    except (OSError, ValueError) as e:
        out: dict[str, Any] = {"error": str(e), "file": str(path)}
        try:
            raw = Path(path).read_bytes()
            if "gave up" in str(e):  # don't wait on the decoder a second time just to list durations
                out["logs"] = [{"index": i, "size_bytes": b - a, "firmware": _headers(raw, a).get("Firmware revision")}
                               for i, (a, b) in enumerate(_segments(raw), 1)]
            elif _segments(raw):
                out["logs"] = list_logs(path)
        except OSError:
            pass
        return out


def _analyze(path: str, log_index: int | None, plots_dir: str | None) -> dict:
    raw, segs, idx = _pick_segment(path, log_index)
    seg = segs[idx - 1]
    h = _headers(raw, seg[0])
    fw = _firmware(h)
    ver: Ver = fw["ver"]
    notes: list[str] = []
    if fw["name"] != "Betaflight":
        notes.append(f"{fw['name']} log: this analyzer is built around Betaflight semantics; treat results as partial.")
    names, data, stats = _decode(path, idx)
    if data.size == 0 or not names:
        raise ValueError(f"log {idx} contains no decodable frames")
    L = _prepare(h, ver, names, data, notes)
    c = _Ctx(L)
    pid_rate = 1e6 / _hnum(h, "looptime", default=125) / max(_hnum(h, "pid_process_denom", default=1) or 1, 1)
    meta = {
        "firmware": fw["revision"], "firmware_name": fw["name"], "firmware_version": fw["version"],
        "board": h.get("Board information"), "craft_name": h.get("Craft name") or None,
        "log_start": h.get("Log start datetime"), "gyro_rate_hz": 1e6 / _hnum(h, "looptime", default=125),
        "pid_rate_hz": pid_rate, "log_rate_hz": L.fs, "log_rate_ratio_of_pid": L.fs / pid_rate,
        "duration_s": float(L.t[-1]), "in_flight_s": float(L.flying.sum() / L.fs), "frames": stats.get("frames"),
        "time_base": "event times (t_s, *_times_s) are seconds from this log's first frame",
        "fields": _fields_summary(names), "filters": _filter_summary(h), "settings": _settings(h, ver),
        "file_bytes": len(raw), "last_log_in_file": idx == len(segs),
    }
    if L.flying.sum() < 3 * L.fs:
        c.add("info", "flight", f"no real flight in this log: {L.flying.sum() / L.fs:.1f} s with throttle up and "
                                "motors above idle.", {"duration_s": meta["duration_s"]},
              "Looks like a bench/ground session (props-off arming, motor test, or armed on the ground), so the "
              "noise, step-response and motor analyses have little or nothing to work with.")
    thr = L.s["throttle"]
    if thr is not None and L.flying.any():
        tf = thr[L.flying] * 100
        meta["throttle_pct_in_flight"] = {"mean": float(tf.mean()), "p50": float(np.median(tf)),
                                          "p95": float(np.percentile(tf, 95))}
    gyro, spectra = _gyro_noise(c)
    nvt, grid = _noise_vs_throttle(c)
    dterm, dspec = _dterm_noise(c)
    step, curves = _step_response(c)
    motors = _motors(c)
    tracking = _tracking(c)
    propwash = _propwash(c)
    battery = _battery(c)
    anomalies = _anomalies(c, raw, seg, stats)
    if L.flying.sum() >= 3 * L.fs:
        _noise_findings(c, gyro, nvt, dterm, motors)
    _logging_findings(c)
    rank = {"error": 0, "warn": 1, "info": 2}
    result: dict[str, Any] = {
        "file": str(path), "log_index": idx, "logs_in_file": len(segs),
        "metadata": meta, "availability": L.avail,
        "findings": sorted(c.findings, key=lambda f: rank.get(f["severity"], 3)),
        "gyro_noise": gyro, "noise_vs_throttle": nvt, "dterm_noise": dterm, "step_response": step,
        "motors": motors, "tracking_error": tracking, "propwash": propwash, "battery": battery,
        "anomalies": anomalies, "notes": notes,
    }
    if len(segs) > 1:
        # durations need a decoder pass per log; skip on huge flash dumps where that would dominate the runtime
        result["logs"] = (list_logs(path) if len(raw) < 64e6 else
                          [{"index": i + 1, "size_bytes": e - s} for i, (s, e) in enumerate(segs)])
        if log_index is None:
            notes.append(f"file has {len(segs)} logs; analysed the largest (#{idx}). Pass log_index to pick another.")
    if plots_dir:
        stem = f"{Path(path).stem}_log{idx}"
        result["plots"] = _plots(plots_dir, stem, spectra, grid, dspec, curves)
    result = _compact(result)
    try:
        diagnosis = doctor.diagnose(result)
    except Exception as e:  # noqa: BLE001 - a doctor bug must not cost the pilot the measurements
        log.exception("blackbox doctor failed")
        diagnosis = {"verdict": {"level": "error", "title": "The diagnosis step failed",
                                 "summary": f"{type(e).__name__}: {e}. The measurements below are still valid."}}
    return {"diagnosis": diagnosis, **result}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("file")
    ap.add_argument("--index", type=int, default=None, help="1-based log number (default: largest log)")
    ap.add_argument("--plots", default=None, help="directory for PNG plots")
    ap.add_argument("--list", action="store_true", help="list the logs in the file and exit")
    a = ap.parse_args(argv)
    out = list_logs(a.file) if a.list else analyze_blackbox(a.file, a.index, a.plots)
    json.dump(out, sys.stdout, indent=1)
    print()


if __name__ == "__main__":
    main()
