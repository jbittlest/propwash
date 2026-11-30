"""ArduPilot DataFlash log analyzer: diagnose a flight the way ArduPilot support would.

``analyze_ardupilot_log(path)`` reads a binary ``.bin`` (or text ``.log``) DataFlash log and
returns a compact, JSON-serialisable report: identity / key params / timeline, decoded
ERR+EV+failsafes, per-area analyses (vibration, gyro noise vs harmonic-notch config, EKF,
GPS, compass, power, motors, attitude/rate tracking, CPU/logging, RC) and a ``findings``
list in which every item cites its evidence numbers and the wiki page / source it rests on.

Non-obvious design choices:

* Speed. Binary logs are opened with pymavlink's DFReader, whose C indexer already knows the
  byte offset of every record of every type. Instead of materialising millions of DFMessage
  objects we slice each needed type's records out of the mmap and view them as a numpy
  structured array built from the log's own FMT definition (measured ~25x faster than
  recv_match+to_dict on a 37 MB log). Text logs fall back to pymavlink's per-message iterator.
* Only the *flying* part of the log is judged (Copter land-detector EV 28/18, Plane
  STAT.isFlying, else armed time): ground idle, spool-up and landing thumps otherwise
  dominate vibration, EKF and motor statistics.
* Findings are conservative. Thresholds come from the ArduPilot wiki
  (data/sources/ardupilot-wiki) and firmware source (data/sources/ardupilot); each finding
  carries ``basis`` = "wiki" | "source" | "heuristic" plus a ``ref``, and heuristic
  observations never escalate to "critical".
* ERR/EV/ModeReason/arming-method names are parsed from the local ArduPilot checkout when it
  is present (so they track master), falling back to tables transcribed from those headers.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import json
import math
import re
import sys
import warnings
from pathlib import Path
from typing import Any, Callable

import numpy as np

# --------------------------------------------------------------------------------------
# References
# --------------------------------------------------------------------------------------

_WIKI = "https://ardupilot.org/{site}/docs/{page}.html"
_COPTER_ONLY = {"thrust_loss_yaw_imbalance", "vibration-failsafe", "radio-failsafe",
                "failsafe-battery", "gps-failsafe-glitch-protection", "setting-up-for-tuning",
                "initial-tuning-flight", "crash_check"}

P_VIBE = "common-measuring-vibration"
P_DIAG = "common-diagnosing-problems-using-logs"
P_NOTCH = "common-imu-notch-filtering"
P_THR_NOTCH = "common-throttle-based-notch"
P_BATCH = "common-imu-batchsampling"
P_RAW = "common-raw-imu-logging"
P_FFT = "common-imu-fft"
P_EKF_FS = "common-ekf-inav-failsafe"
P_PREARM = "common-prearm-safety-checks"
P_LIMIT_CYCLE = "common-servo-limit-cycle-detection"
P_YAW_IMB = "thrust_loss_yaw_imbalance"
P_VIBE_FS = "vibration-failsafe"
P_BATT_FS = "failsafe-battery"
P_TUNE_SETUP = "setting-up-for-tuning"
P_INIT_TUNE = "initial-tuning-flight"

_GPS_EPOCH = _dt.datetime(1980, 1, 6, tzinfo=_dt.timezone.utc)
_GPS_LEAP_S = 18  # GPS-UTC offset since 2017

# --------------------------------------------------------------------------------------
# Enums (fallbacks transcribed from ArduPilot headers; refreshed from local source if present)
# --------------------------------------------------------------------------------------

_ERR_SUBSYS: dict[int, str] = {  # libraries/AP_Logger/AP_Logger.h LogErrorSubsystem
    1: "MAIN", 2: "RADIO", 3: "COMPASS", 4: "OPTFLOW", 5: "FAILSAFE_RADIO", 6: "FAILSAFE_BATT",
    7: "FAILSAFE_GPS", 8: "FAILSAFE_GCS", 9: "FAILSAFE_FENCE", 10: "FLIGHT_MODE", 11: "GPS",
    12: "CRASH_CHECK", 13: "FLIP", 14: "AUTOTUNE", 15: "PARACHUTES", 16: "EKFCHECK",
    17: "FAILSAFE_EKFINAV", 18: "BARO", 19: "CPU", 20: "FAILSAFE_ADSB", 21: "TERRAIN",
    22: "NAVIGATION", 23: "FAILSAFE_TERRAIN", 24: "EKF_PRIMARY", 25: "THRUST_LOSS_CHECK",
    26: "FAILSAFE_SENSORS", 27: "FAILSAFE_LEAK", 28: "PILOT_INPUT", 29: "FAILSAFE_VIBE",
    30: "INTERNAL_ERROR", 31: "FAILSAFE_DEADRECKON",
}
_FS = {0: "failsafe resolved", 1: "failsafe triggered"}
# LogErrorCode values are reused per subsystem, so meanings are keyed by subsystem
# (AP_Logger.h comments + wiki common-diagnosing-problems-using-logs ERR table).
_ERR_CODES: dict[int, dict[int, str]] = {
    1: {1: "main loop INS delay"},
    2: {0: "resolved", 2: "late frame: no RC receiver updates for 2 s"},
    3: {0: "resolved", 1: "failed to initialise", 4: "unhealthy: failed to read sensor"},
    4: {0: "resolved", 1: "failed to initialise", 4: "unhealthy"},
    5: _FS, 6: _FS, 7: _FS, 8: _FS,
    9: {0: "failsafe resolved", 1: "altitude fence breach", 2: "circular fence breach",
        3: "altitude and circular fence breach", 4: "polygon fence breach"},
    11: {0: "GPS glitch cleared", 2: "GPS glitch"},
    12: {1: "crash detected", 2: "loss of control detected"},
    13: {2: "flip abandoned"},
    15: {2: "parachute not deployed: too low", 3: "parachute not deployed: landed"},
    16: {0: "EKF variance cleared", 2: "EKF bad variance (position estimate bad)"},
    17: _FS,
    18: {0: "resolved", 2: "baro glitch", 3: "bad depth", 4: "unhealthy: failed to read sensor"},
    19: _FS,
    20: {0: "failsafe resolved", 1: "ADS-B threat: report only", 2: "ADS-B avoid: climb/descend",
         3: "ADS-B avoid: move horizontally", 4: "ADS-B avoid: move perpendicular",
         5: "ADS-B avoid: RTL"},
    21: {2: "missing terrain data"},
    22: {2: "failed to set destination", 3: "RTL restarted", 4: "circle init failed",
         5: "destination outside fence", 6: "RTL missing rangefinder"},
    23: _FS,
    25: {0: "thrust restored", 1: "potential thrust loss detected"},
    26: _FS, 27: _FS, 28: _FS,
    29: {0: "vibration compensation off", 1: "vibration compensation on (high-vibration failsafe)"},
    30: {1: "internal errors detected"},
    31: _FS,
}
_EV: dict[int, str] = {  # AP_Logger.h LogEvent
    10: "ARMED", 11: "DISARMED", 15: "AUTO_ARMED", 17: "LAND_COMPLETE_MAYBE", 18: "LAND_COMPLETE",
    19: "LOST_GPS", 21: "FLIP_START", 22: "FLIP_END", 25: "SET_HOME", 26: "SET_SIMPLE_ON",
    27: "SET_SIMPLE_OFF", 28: "NOT_LANDED", 29: "SET_SUPERSIMPLE_ON", 30: "AUTOTUNE_INITIALISED",
    31: "AUTOTUNE_OFF", 32: "AUTOTUNE_RESTART", 33: "AUTOTUNE_SUCCESS", 34: "AUTOTUNE_FAILED",
    35: "AUTOTUNE_REACHED_LIMIT", 36: "AUTOTUNE_PILOT_TESTING", 37: "AUTOTUNE_SAVEDGAINS",
    38: "SAVE_TRIM", 39: "SAVEWP_ADD_WP", 41: "FENCE_ENABLE", 42: "FENCE_DISABLE",
    43: "ACRO_TRAINER_OFF", 44: "ACRO_TRAINER_LEVELING", 45: "ACRO_TRAINER_LIMITED",
    46: "GRIPPER_GRAB", 47: "GRIPPER_RELEASE", 49: "PARACHUTE_DISABLED", 50: "PARACHUTE_ENABLED",
    51: "PARACHUTE_RELEASED", 52: "LANDING_GEAR_DEPLOYED", 53: "LANDING_GEAR_RETRACTED",
    54: "MOTORS_EMERGENCY_STOPPED", 55: "MOTORS_EMERGENCY_STOP_CLEARED",
    56: "MOTORS_INTERLOCK_DISABLED", 57: "MOTORS_INTERLOCK_ENABLED", 58: "ROTOR_RUNUP_COMPLETE",
    59: "ROTOR_SPEED_BELOW_CRITICAL", 60: "EKF_ALT_RESET", 61: "LAND_CANCELLED_BY_PILOT",
    62: "EKF_YAW_RESET", 63: "AVOIDANCE_ADSB_ENABLE", 64: "AVOIDANCE_ADSB_DISABLE",
    65: "AVOIDANCE_PROXIMITY_ENABLE", 66: "AVOIDANCE_PROXIMITY_DISABLE", 67: "GPS_PRIMARY_CHANGED",
    71: "ZIGZAG_STORE_A", 72: "ZIGZAG_STORE_B", 73: "LAND_REPO_ACTIVE", 74: "STANDBY_ENABLE",
    75: "STANDBY_DISABLE", 76: "FENCE_ALT_MAX_ENABLE", 77: "FENCE_ALT_MAX_DISABLE",
    78: "FENCE_CIRCLE_ENABLE", 79: "FENCE_CIRCLE_DISABLE", 80: "FENCE_ALT_MIN_ENABLE",
    81: "FENCE_ALT_MIN_DISABLE", 82: "FENCE_POLYGON_ENABLE", 83: "FENCE_POLYGON_DISABLE",
    85: "EK3_SOURCES_SET_TO_PRIMARY", 86: "EK3_SOURCES_SET_TO_SECONDARY",
    87: "EK3_SOURCES_SET_TO_TERTIARY", 90: "AIRSPEED_PRIMARY_CHANGED", 163: "SURFACED",
    164: "NOT_SURFACED", 165: "BOTTOMED", 166: "NOT_BOTTOMED", 167: "EKF_MAG_OFFSETS_SAVED",
}
_MODE_REASON: dict[int, str] = {  # libraries/AP_Vehicle/ModeReason.h
    0: "UNKNOWN", 1: "RC_COMMAND", 2: "GCS_COMMAND", 3: "RADIO_FAILSAFE", 4: "BATTERY_FAILSAFE",
    5: "GCS_FAILSAFE", 6: "EKF_FAILSAFE", 7: "GPS_GLITCH", 8: "MISSION_END",
    9: "THROTTLE_LAND_ESCAPE", 10: "FENCE_BREACHED", 11: "TERRAIN_FAILSAFE", 12: "BRAKE_TIMEOUT",
    13: "FLIP_COMPLETE", 14: "AVOIDANCE", 15: "AVOIDANCE_RECOVERY", 16: "THROW_COMPLETE",
    17: "TERMINATE", 18: "TOY_MODE", 19: "CRASH_FAILSAFE", 20: "SOARING_FBW_B_WITH_MOTOR_RUNNING",
    21: "SOARING_THERMAL_DETECTED", 22: "SOARING_THERMAL_ESTIMATE_DETERIORATED",
    23: "VTOL_FAILED_TRANSITION", 24: "VTOL_FAILED_TAKEOFF", 25: "FAILSAFE", 26: "INITIALISED",
    27: "SURFACE_COMPLETE", 28: "BAD_DEPTH", 29: "LEAK_FAILSAFE", 30: "SERVOTEST", 31: "STARTUP",
    32: "SCRIPTING", 33: "UNAVAILABLE", 34: "AUTOROTATION_START", 35: "AUTOROTATION_BAILOUT",
    36: "SOARING_ALT_TOO_HIGH", 37: "SOARING_ALT_TOO_LOW", 38: "SOARING_DRIFT_EXCEEDED",
    39: "RTL_COMPLETE_SWITCHING_TO_VTOL_LAND_RTL", 40: "RTL_COMPLETE_SWITCHING_TO_FIXEDWING_AUTOLAND",
    41: "MISSION_CMD", 42: "FRSKY_COMMAND", 43: "FENCE_RETURN_PREVIOUS_MODE",
    44: "QRTL_INSTEAD_OF_RTL", 45: "AUTO_RTL_EXIT", 46: "LOITER_ALT_REACHED_QLAND",
    47: "LOITER_ALT_IN_VTOL", 48: "RADIO_FAILSAFE_RECOVERY", 49: "QLAND_INSTEAD_OF_RTL",
    50: "DEADRECKON_FAILSAFE", 51: "MODE_TAKEOFF_FAILSAFE", 52: "DDS_COMMAND", 53: "AUX_FUNCTION",
    54: "FIXED_WING_AUTOLAND", 55: "FENCE_REENABLE",
}
_FAILSAFE_REASONS = {3, 4, 5, 6, 7, 10, 11, 17, 19, 23, 24, 25, 29, 50, 51}
_ARM_METHOD: dict[int, str] = {  # libraries/AP_Arming/AP_Arming.h Method
    0: "RUDDER", 1: "MAVLINK", 2: "AUXSWITCH", 3: "MOTORTEST", 4: "SCRIPTING", 5: "TERMINATION",
    6: "CPUFAILSAFE", 7: "BATTERYFAILSAFE", 8: "SOLOPAUSEWHENLANDED", 9: "AFS",
    10: "ADSBCOLLISIONACTION", 11: "PARACHUTE_RELEASE", 12: "CRASH", 13: "LANDED",
    14: "MISSIONEXIT", 15: "FENCEBREACH", 16: "RADIOFAILSAFE", 17: "DISARMDELAY",
    18: "GCSFAILSAFE", 19: "TERRRAINFAILSAFE", 20: "FAILSAFE_ACTION_TERMINATE",
    21: "TERRAINFAILSAFE", 22: "MOTORDETECTDONE", 23: "BADFLOWOFCONTROL", 24: "EKFFAILSAFE",
    25: "GCS_FAILSAFE_SURFACEFAILED", 26: "GCS_FAILSAFE_HOLDFAILED", 27: "TAKEOFFTIMEOUT",
    28: "AUTOLANDED", 29: "PILOT_INPUT_FAILSAFE", 30: "TOYMODELANDTHROTTLE",
    31: "TOYMODELANDFORCE", 32: "LANDING", 33: "DEADRECKON_FAILSAFE", 34: "BLACKBOX", 35: "DDS",
    36: "AUTO_ARM_ONCE", 37: "TURTLE_MODE", 38: "TOYMODE", 100: "UNKNOWN",
}
_INTERNAL_ERRORS = [  # libraries/AP_InternalError/AP_InternalError.h error_t bit order
    "logger_mapfailure", "logger_missing_logstructure", "logger_logwrite_missingfmt",
    "logger_too_many_deletions", "logger_bad_getfilename", "panic", "logger_flushing_without_sem",
    "logger_bad_current_block", "logger_blockcount_mismatch", "logger_dequeue_failure",
    "constraining_nan", "watchdog_reset", "iomcu_reset", "iomcu_fail", "spi_fail",
    "main_loop_stuck", "gcs_bad_missionprotocol_link", "bitmask_range", "gcs_offset", "i2c_isr",
    "flow_of_control", "switch_full_sector_recursion", "bad_rotation", "stack_overflow",
    "imu_reset", "gpio_isr", "mem_guard", "dma_fail", "params_restored", "invalid_arg_or_result",
]
_GPS_FIX = {0: "no GPS", 1: "no fix", 2: "2D", 3: "3D", 4: "3D DGPS", 5: "RTK float", 6: "RTK fixed"}
_HNTCH_MODE = {0: "fixed", 1: "throttle", 2: "RPM sensor", 3: "ESC telemetry", 4: "in-flight FFT",
               5: "RPM sensor 2"}
_HNTCH_OPTS = {0: "double", 1: "multi-source", 2: "loop-rate update", 3: "all IMUs", 4: "triple",
               5: "min freq on source failure", 6: "quintuple"}
_POWR_FLAGS = {1: "BRICK_VALID", 2: "SERVO_VALID", 4: "USB_CONNECTED", 8: "PERIPH_OVERCURRENT",
               16: "PERIPH_HIPOWER_OVERCURRENT", 32: "CHANGED"}
_EKF_TS_BITS = {0: "position", 1: "velocity", 2: "height", 3: "magnetometer", 4: "airspeed", 5: "drag"}
_EKF_FS_BITS = {0: "BAD_QUATERNION", 1: "BAD_VELOCITY", 2: "BAD_XMAG", 3: "BAD_YMAG",
                4: "BAD_ZMAG", 5: "BAD_AIRSPEED", 6: "BAD_SIDESLIP"}
_SS_CONST_POS, _SS_GPS_GLITCH, _SS_DEAD_RECKONING = 7, 14, 18  # NavFilterStatusBit
_SERVO_FUNC = {4: "aileron", 19: "elevator", 21: "rudder", 24: "flaperon_left",
               25: "flaperon_right", 26: "ground_steering", 70: "throttle", 73: "throttle_left",
               74: "throttle_right", 77: "elevon_left", 78: "elevon_right", 79: "vtail_left",
               80: "vtail_right"}

# Motor geometry from libraries/AP_Motors/AP_MotorsMatrix.cpp: (angle deg, +1 CCW / -1 CW),
# listed in motor-number order.  roll factor = cos(angle+90), pitch factor = cos(angle).
_CCW, _CW = 1, -1
_FRAMES: dict[tuple[int, int], list[tuple[float, int]]] = {
    (1, 0): [(90, _CCW), (-90, _CCW), (0, _CW), (180, _CW)],
    (1, 1): [(45, _CCW), (-135, _CCW), (-45, _CW), (135, _CW)],
    (1, 2): [(45, _CCW), (-135, _CCW), (-45, _CW), (135, _CW)],
    (1, 3): [(45, _CW), (-135, _CW), (-45, _CCW), (135, _CCW)],
    (1, 6): [(90, _CW), (-90, _CW), (0, _CCW), (180, _CCW)],
    (1, 12): [(135, _CW), (45, _CCW), (-135, _CCW), (-45, _CW)],
    (1, 13): [(45, _CCW), (-45, _CW), (-135, _CCW), (135, _CW)],
    (1, 14): [(45, _CCW), (135, _CW), (-135, _CCW), (-45, _CW)],
    (1, 18): [(135, _CCW), (45, _CW), (-135, _CW), (-45, _CCW)],
    (2, 0): [(0, _CW), (180, _CCW), (-120, _CW), (60, _CCW), (-60, _CCW), (120, _CW)],
    (2, 1): [(90, _CW), (-90, _CCW), (-30, _CW), (150, _CCW), (30, _CCW), (-150, _CW)],
    (2, 13): [(30, _CCW), (-30, _CW), (-90, _CCW), (-150, _CW), (150, _CCW), (90, _CW)],
    (2, 14): [(30, _CCW), (90, _CW), (150, _CCW), (-150, _CW), (-90, _CCW), (-30, _CW)],
    (3, 0): [(0, _CW), (180, _CW), (45, _CCW), (135, _CCW), (-45, _CCW), (-135, _CCW),
             (-90, _CW), (90, _CW)],
    (3, 1): [(22.5, _CW), (-157.5, _CW), (67.5, _CCW), (157.5, _CCW), (-22.5, _CCW),
             (-112.5, _CCW), (-67.5, _CW), (112.5, _CW)],
}
_FRAME_CLASS = {0: "UNDEFINED", 1: "QUAD", 2: "HEXA", 3: "OCTA", 4: "OCTAQUAD", 5: "Y6", 6: "HELI",
                7: "TRI", 8: "SINGLE", 9: "COAX", 10: "TAILSITTER", 11: "HELI_DUAL",
                12: "DODECAHEXA", 13: "HELI_QUAD", 14: "DECA", 15: "SCRIPTING_MATRIX"}
_FRAME_TYPE = {0: "PLUS", 1: "X", 2: "V", 3: "H", 4: "VTAIL", 5: "ATAIL", 6: "PLUSREV", 10: "Y6B",
               11: "Y6F", 12: "BF_X", 13: "DJI_X", 14: "CW_X", 15: "I", 16: "NYT_PLUS",
               17: "NYT_X", 18: "BF_X_REV", 19: "Y4"}
_N_MOTORS = {1: 4, 2: 6, 3: 8, 4: 8, 5: 6, 7: 3, 12: 12, 14: 10}

# Firmware constants (source) used as thresholds
_VIBE_OK, _VIBE_BAD = 30.0, 60.0            # wiki common-measuring-vibration
_CLIP_OK = 100                              # wiki: "<100 likely ok"
_MAG_MIN, _MAG_MAX = 185.0, 875.0           # AP_Arming.cpp AP_ARMING_COMPASS_MAGFIELD_MIN/MAX
_MAG_XYZ_ANG, _MAG_XY_ANG, _MAG_XY_LEN = 90.0, 60.0, 200.0  # AP_Compass.h consistency limits
_HOVER_MIN, _HOVER_MAX = 0.125, 0.6875     # AP_MotorsMulticopter.h THST_HOVER_MIN/MAX
_YAW_IMB_FRAC = 0.75                        # crash_check.cpp YAW_IMBALANCE_IMAX_THRESHOLD
_CRASH_ANGLE = 30.0                         # crash_check.cpp CRASH_CHECK_ANGLE_DEVIATION_DEG
_VBUS_MIN_DEFAULT = 4.3                     # AP_BoardConfig.cpp BOARD_CONFIG_BOARD_VOLTAGE_MIN
_VCC_RIPPLE = 0.15                          # wiki: "variations of 0.10 to 0.15 volts are normal"

# types read from text logs in one pass (binary logs load any type lazily by offset)
_NEEDED = ["VER", "MSG", "PARM", "MODE", "EV", "ARM", "ERR", "STAT", "VIBE", "IMU", "IMU2",
           "IMU3", "ISBH", "ISBD", "FTN1", "FTN2", "FTN", "FTNS", "FCN", "FCNS", "XKF4", "NKF4",
           "XKF9", "NKF9", "XKF3", "NKF3", "XKF1", "NKF1", "AHR2", "GPS", "GPS2", "GPA", "MAG",
           "MAG2", "MAG3", "BAT", "BAT2", "POWR", "MCU", "RCOU", "RCIN", "RSSI", "ESC", "RPM",
           "CTUN", "QTUN", "ATT", "RATE", "PIDR", "PIDP", "PIDY", "PM", "DSF", "MOTB"]

# --------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------

Cols = dict[str, np.ndarray]


def _r(v: Any, nd: int = 3) -> Any:
    """Round for compact JSON; NaN/inf -> None."""
    if v is None:
        return None
    if isinstance(v, (bool, np.bool_)):
        return bool(v)
    if isinstance(v, (int, np.integer)):
        return int(v)
    try:
        f = float(v)
    except (TypeError, ValueError):
        return v
    if not math.isfinite(f):
        return None
    return round(f, nd)


def _fin(a: Any) -> np.ndarray:
    a = np.asarray(a, dtype=float).ravel()
    return a[np.isfinite(a)]


def _stats(a: Any, pcts: tuple[int, ...] = (50, 95), nd: int = 3) -> dict | None:
    a = _fin(a)
    if a.size == 0:
        return None
    out = {"min": a.min(), "mean": a.mean(), "max": a.max()}
    for p in pcts:
        out[f"p{p}"] = np.percentile(a, p)
    return {k: _r(v, nd) for k, v in out.items()}


def _col(d: Cols | None, *names: str) -> np.ndarray | None:
    if d is None:
        return None
    for n in names:
        if n in d:
            return d[n]
    return None


def _sub(d: Cols, mask: np.ndarray) -> Cols:
    return {k: v[mask] for k, v in d.items()}


def _split(d: Cols | None, key: str) -> dict[int, Cols]:
    if d is None:
        return {}
    if key not in d:
        return {0: d}
    inst = d[key].astype(int)
    return {int(i): _sub(d, inst == i) for i in np.unique(inst)}


def _in_ivs(t: np.ndarray, ivs: list[tuple[float, float]]) -> np.ndarray:
    m = np.zeros(len(t), dtype=bool)
    for a, b in ivs:
        m |= (t >= a) & (t <= b)
    return m


def _runs(mask: np.ndarray) -> list[tuple[int, int]]:
    """Index ranges [i0, i1) where mask is True."""
    if mask.size == 0:
        return []
    d = np.diff(np.concatenate(([0], mask.astype(np.int8), [0])))
    return list(zip(np.flatnonzero(d == 1), np.flatnonzero(d == -1)))


def _interp(t_src: np.ndarray, v_src: np.ndarray, t_dst: np.ndarray) -> np.ndarray:
    if len(t_src) < 2:
        return np.full(len(t_dst), np.nan)
    return np.interp(t_dst, t_src, v_src.astype(float), left=np.nan, right=np.nan)


def _wrap180(a: np.ndarray) -> np.ndarray:
    return (a + 180.0) % 360.0 - 180.0


def _decode_bits(v: int, names: dict[int, str]) -> list[str]:
    return [n for b, n in names.items() if int(v) & (1 << b)]


def _parse_enum(path: Path, name: str) -> dict[int, str]:
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return {}
    m = re.search(rf"enum\s+class\s+{name}\s*(?::\s*\w+\s*)?\{{(.*?)\}};", text, re.S)
    out: dict[int, str] = {}
    if m:
        for line in m.group(1).splitlines():
            mm = re.match(r"\s*(\w+)\s*=\s*(\d+)", line.split("//")[0])
            if mm:
                out.setdefault(int(mm.group(2)), mm.group(1))
    return out


def _refresh_enums_from_source() -> None:
    try:
        from propwash.paths import SOURCES
    except Exception:  # noqa: BLE001 - module must work standalone
        return
    lib = SOURCES / "ardupilot" / "libraries"
    for target, rel, name in ((_ERR_SUBSYS, "AP_Logger/AP_Logger.h", "LogErrorSubsystem"),
                              (_EV, "AP_Logger/AP_Logger.h", "LogEvent"),
                              (_MODE_REASON, "AP_Vehicle/ModeReason.h", "ModeReason"),
                              (_ARM_METHOD, "AP_Arming/AP_Arming.h", "Method")):
        parsed = _parse_enum(lib / rel, name)
        if len(parsed) > 5:
            target.update(parsed)


_refresh_enums_from_source()

# --------------------------------------------------------------------------------------
# Log access
# --------------------------------------------------------------------------------------

_NP_FMT: dict[str, Any] = {
    "a": ("<i2", (32,)), "b": "i1", "B": "u1", "h": "<i2", "H": "<u2", "i": "<i4", "I": "<u4",
    "f": "<f4", "d": "<f8", "n": "S4", "N": "S16", "Z": "S64", "c": "<i2", "C": "<u2",
    "e": "<i4", "E": "<u4", "L": "<i4", "M": "u1", "q": "<i8", "Q": "<u8", "g": "<f2",
}
_SCALE = {"c": 0.01, "C": 0.01, "e": 0.01, "E": 0.01, "L": 1e-7}


def _safe_text_reader(DFReader: Any, path: str) -> Any:
    """DFReader_text whose clock ignores GPS rows (pre-3.2 GPS lacks Week -> TypeError)."""

    class _SafeText(DFReader.DFReader_text):  # type: ignore[misc, name-defined]
        def init_clock(self) -> None:
            self._rewind(keep_messages=True)
            self.init_clock_usec()
            self._rewind(keep_messages=True)

    return _SafeText(path, zero_time_base=True)


class _Log:
    """Columnar access to the message types we need."""

    def __init__(self, path: str) -> None:
        from pymavlink import DFReader, mavutil

        self.path = path
        # zero_time_base: we never use pymavlink's wall-clock _timestamp (TimeUS/TimeMS are read
        # directly); its GPS time-base search still crashes on some pre-3.2 text logs, hence the
        # fallback reader with a plain microsecond clock
        try:
            self.reader = mavutil.mavlink_connection(path, zero_time_base=True)
        except (TypeError, AttributeError, KeyError) as e:
            if not DFReader.DFReader_is_text_log(path):
                raise ValueError(f"{path}: pymavlink could not read this log ({e})") from e
            self.reader = _safe_text_reader(DFReader, path)
        self.header_text = ""
        if isinstance(self.reader, DFReader.DFReader_text):  # APM2-era logs start with free text
            with open(path, "r", errors="replace") as fh:
                self.header_text = fh.read(4000).split("FMT,", 1)[0]
        if isinstance(self.reader, DFReader.DFReader_binary):
            self.binary = True
            self.counts = {self.reader.formats[i].name: c for i, c in enumerate(self.reader.counts)
                           if c and i in self.reader.formats}
        elif isinstance(self.reader, DFReader.DFReader_text):
            self.binary = False
            self.counts = {k: v for k, v in self.reader.counts.items() if v}
        else:
            raise ValueError(f"{path}: not an ArduPilot DataFlash log (.bin/.log)")
        self._cache: dict[str, Cols | None] = {}
        self._text_loaded = False
        self.untimed = False

    def has(self, name: str) -> bool:
        return self.counts.get(name, 0) > 0

    def get(self, name: str, limit: int | None = None) -> Cols | None:
        if name in self._cache:
            return self._cache[name]
        if not self.has(name):
            self._cache[name] = None
            return None
        if self.binary:
            d = self._gather_binary(name, limit)
        else:
            self._load_text()
            d = self._raw.get(name)
        if d is not None:
            d = self._normalize(name, d)
            d = self._add_time(name, d)
        self._cache[name] = d
        return d

    _ANCHORS = ("IMU", "ATT", "CTUN", "RCOU", "CURR", "NTUN", "MAG", "BARO", "PM", "GPS")

    def _add_time(self, name: str, d: Cols) -> Cols:
        """Seconds since boot. Pre-3.2 logs put GPS time-of-week in GPS.TimeMS (boot time in T)
        and some types carry no timestamp at all: those get a time interpolated from their
        position in the file against a timestamped anchor type."""
        if "TimeUS" in d:
            d["t"] = d["TimeUS"].astype(float) / 1e6
        elif name.startswith("GPS") and "T" in d:
            d["t"] = d["T"].astype(float) / 1e3
        elif "TimeMS" in d and not name.startswith("GPS"):
            d["t"] = d["TimeMS"].astype(float) / 1e3
        elif "_pos" in d and (anc := self._anchor()) is not None:
            d["t"] = np.interp(d["_pos"], anc[0], anc[1])
        elif "_pos" in d:  # no timestamps anywhere: record order stands in for time
            d["t"] = d["_pos"].astype(float)
            self.untimed = True
        return d

    def _anchor(self) -> tuple[np.ndarray, np.ndarray] | None:
        """(file position, boot seconds) of the first type carrying a genuine boot timestamp.

        Reads raw columns directly so that no untimed type gets cached mid-search."""
        if not hasattr(self, "_anc"):
            self._anc = None
            for n in self._ANCHORS:
                if not self.has(n):
                    continue
                if self.binary:
                    a = self._gather_binary(n, None)
                else:
                    self._load_text()
                    a = self._raw.get(n)
                if a is None or "_pos" not in a or len(a["_pos"]) <= 10:
                    continue
                if "TimeUS" in a:
                    t = a["TimeUS"] / 1e6
                elif n.startswith("GPS") and "T" in a:
                    t = a["T"] / 1e3
                elif "TimeMS" in a and not n.startswith("GPS"):
                    t = a["TimeMS"] / 1e3
                else:
                    continue
                o = np.argsort(a["_pos"])
                self._anc = (a["_pos"][o], t.astype(float)[o])
                break
            g = None
            if self._anc is None and self.has("GPS"):  # last resort: GPS time-of-week, made relative
                g = self._gather_binary("GPS", None) if self.binary else self._raw.get("GPS")
            tow = _col(g, "TimeMS", "Time")
            if self._anc is None and g is not None and tow is not None:
                ok = tow > 0
                if ok.sum() > 10 and np.all(np.diff(tow[ok]) >= 0):
                    self._anc = (g["_pos"][ok], (tow[ok] - tow[ok][0]) / 1e3)
                    self.untimed = "gps_relative"
        return self._anc

    @staticmethod
    def _normalize(name: str, d: Cols) -> Cols:
        """Map legacy (pre-3.3) field names/units onto the modern ones the analyses use."""
        if name in ("RCOU", "RCIN", "MOT"):
            for k in list(d):
                m = re.fullmatch(r"(?:Chan|Mot)(\d+)", k)
                if m:
                    d[f"C{m.group(1)}"] = d.pop(k)
        if name == "ATT":
            for old, new in (("RollIn", "DesRoll"), ("PitchIn", "DesPitch"), ("YawIn", "DesYaw")):
                if old in d and new not in d:
                    d[new] = d.pop(old)
        if name == "CURR" and d.pop("_int_volt", False):  # 3.1: centivolts / centiamps / mV
            for k, s in (("Volt", 100.0), ("Curr", 100.0), ("Vcc", 1000.0)):
                if k in d:
                    d[k] = d[k] / s
        return d

    def _gather_binary(self, name: str, limit: int | None) -> Cols | None:
        r = self.reader
        tid = r.name_to_id.get(name)
        if tid is None or tid not in r.formats:
            return None
        fmt = r.formats[tid]
        offs = r.offsets[tid]
        cols, chars = fmt.columns, fmt.format
        if not offs or len(cols) != len(chars) or len(set(cols)) != len(cols):
            return None
        try:
            dtype = np.dtype([(c, _NP_FMT[ch]) for c, ch in zip(cols, chars)])
        except (KeyError, TypeError, ValueError):
            return None
        body = fmt.len - 3
        if dtype.itemsize != body:
            return None
        if limit and len(offs) > limit:  # contiguous block from the middle keeps spectra valid
            s = (len(offs) - limit) // 2
            offs = offs[s:s + limit]
        with memoryview(r.data_map) as mv:
            end = len(mv)
            offs = [o for o in offs if o + 3 + body <= end]
            raw = b"".join(mv[o + 3:o + 3 + body] for o in offs)
        rec = np.frombuffer(raw, dtype=dtype)
        out: Cols = {"_pos": np.asarray(offs, dtype=float)}
        if name == "CURR" and "Volt" in cols and chars[cols.index("Volt")] == "h":
            out["_int_volt"] = True  # type: ignore[assignment]
        for c, ch in zip(cols, chars):
            v = rec[c]
            if ch in "nNZ":
                out[c] = np.array([s.split(b"\0", 1)[0].decode("utf-8", "replace") for s in v],
                                  dtype=object)
            elif ch == "a":
                out[c] = v.astype(np.int16)
            else:
                v = v.astype(np.float64)
                out[c] = v * _SCALE[ch] if ch in _SCALE else v
        return out

    def _load_text(self) -> None:
        if self._text_loaded:
            return
        self._text_loaded = True
        want = {n for n in _NEEDED + ["MOT", "CURR", "BARO", "NTUN", "GYR1"] if self.has(n)}
        rows: dict[str, list[list[Any]]] = {n: [] for n in want}
        pos: dict[str, list[int]] = {n: [] for n in want}
        fields: dict[str, list[str]] = {}
        r = self.reader
        r.rewind()
        seq = 0
        while True:
            m = r.recv_match(type=list(want))
            if m is None:
                break
            seq += 1
            n = m.get_type()
            if n not in rows:
                continue
            fn = fields.setdefault(n, list(m._fieldnames))
            if list(m._fieldnames) != fn:
                continue
            try:
                rows[n].append([getattr(m, f) for f in fn])
                pos[n].append(seq)
            except (ValueError, AttributeError, TypeError):
                continue
        self._raw: dict[str, Cols | None] = {}
        for n, rr in rows.items():
            if not rr:
                self._raw[n] = None
                continue
            cols: Cols = {"_pos": np.asarray(pos[n], dtype=float)}
            for i, f in enumerate(fields[n]):
                vals = [row[i] for row in rr]
                if isinstance(vals[0], str):
                    cols[f] = np.array(vals, dtype=object)
                else:
                    try:
                        cols[f] = np.asarray(vals, dtype=float)
                    except (TypeError, ValueError):
                        cols[f] = np.array(vals, dtype=object)
            fmt = self.reader.formats.get(n)
            if n == "CURR" and fmt is not None and "Volt" in fmt.columns and \
                    fmt.format[fmt.columns.index("Volt")] == "h":
                cols["_int_volt"] = True  # type: ignore[assignment]
            self._raw[n] = cols

    def close(self) -> None:
        try:
            self.reader.close()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------------------
# Context: vehicle, params, armed/flying intervals, findings
# --------------------------------------------------------------------------------------

_SEV_ORDER = {"critical": 0, "warning": 1, "info": 2, "ok": 3}


class _Ctx:
    def __init__(self, log: _Log) -> None:
        self.log = log
        self.findings: list[dict] = []
        self.notes: list[str] = []
        self._load_params()
        self._detect_vehicle()
        self._time_bounds()
        self._armed_and_flying()
        self.untimed = log.untimed is True  # record indices stand in for time: no durations

    # -- findings --------------------------------------------------------------------
    def add(self, severity: str, area: str, message: str, evidence: dict | None = None,
            page: str | None = None, source: str | None = None) -> None:
        if page:
            site = "copter" if page in _COPTER_ONLY else self.site
            ref, basis = _WIKI.format(site=site, page=page), "wiki"
        elif source:
            ref, basis = f"ardupilot:{source}", "source"
        else:
            ref, basis = None, "heuristic"
        if not self.airborne:  # rover/boat/sub: "flight" means the armed run
            for a, b in ((" in flight", " while armed"), ("of flight", "of the armed run"),
                         ("while flying", "while armed"), ("level flight", "steady running")):
                message = message.replace(a, b)
        self.findings.append({"severity": severity, "area": area, "message": message,
                              "evidence": {k: _r(v) if not isinstance(v, (list, dict, str)) else v
                                           for k, v in (evidence or {}).items()},
                              "basis": basis, "ref": ref})

    # -- params ------------------------------------------------------------------------
    def _load_params(self) -> None:
        self.params: dict[str, float] = {}
        self.param_changes: list[dict] = []
        p = self.log.get("PARM")
        if p is None:
            return
        seen: dict[str, float] = {}
        for t, n, v in zip(p.get("t", np.zeros(len(p["Name"]))), p["Name"], p["Value"]):
            v = float(v)
            if n in seen and seen[n] != v and not (math.isnan(seen[n]) and math.isnan(v)) \
                    and not n.startswith("STAT_"):
                self.param_changes.append({"t": _r(t, 1), "name": n, "from": _r(seen[n], 4),
                                           "to": _r(v, 4)})
            seen[n] = v
        self.params = seen

    def prm(self, name: str, default: float | None = None) -> float | None:
        v = self.params.get(name)
        return default if v is None or not math.isfinite(v) else v

    # -- vehicle -------------------------------------------------------------------------
    def _detect_vehicle(self) -> None:
        self.firmware: str | None = None
        self.msgs: list[tuple[float, str]] = []
        m = self.log.get("MSG")
        if m is not None:
            self.msgs = [(float(t), str(s)) for t, s in zip(m["t"], m["Message"])]
        v = self.log.get("VER")
        bu = None
        if v is not None:
            if "FWS" in v and len(v["FWS"]) and v["FWS"][0]:
                self.firmware = str(v["FWS"][0])
            if "BU" in v and len(v["BU"]):
                bu = int(v["BU"][0])
        if self.firmware is None:
            for _, s in self.msgs:
                if re.match(r"^(Ardu\w+|APM:\w+|Blimp|AntennaTracker)\s+V?\d", s):
                    self.firmware = s
                    break
        if self.firmware is None and self.log.header_text:
            mh = re.search(r"(Ardu\w+|APM:\w+)\s+V?\d[^\r\n]*", self.log.header_text)
            self.firmware = mh.group(0).strip() if mh else None
        fw = (self.firmware or "").lower()
        by_bu = {1: "rover", 2: "copter", 3: "plane", 4: "tracker", 7: "sub", 12: "blimp", 13: "heli"}
        if bu in by_bu:
            self.vehicle = by_bu[bu]
        elif "copter" in fw:
            self.vehicle = "heli" if "heli" in fw else "copter"
        elif "plane" in fw:
            self.vehicle = "plane"
        elif "rover" in fw:
            self.vehicle = "rover"
        elif "sub" in fw:
            self.vehicle = "sub"
        else:  # no firmware string: infer from vehicle-specific parameters
            prm = self.params
            if any(k in prm for k in ("MOT_THST_HOVER", "THR_MID", "RATE_RLL_P", "ATC_RAT_RLL_P", "FRAME")):
                self.vehicle = "copter"
            elif any(k in prm for k in ("RLL2SRV_P", "PTCH2SRV_P", "ARSPD_ENABLE", "TRIM_ARSPD_CM")):
                self.vehicle = "plane"
            elif any(k in prm for k in ("CRUISE_SPEED", "STEER2SRV_P")):
                self.vehicle = "rover"
            else:
                self.vehicle = "unknown"
        self.site = {"plane": "plane", "rover": "rover", "sub": "sub"}.get(self.vehicle, "copter")
        self.quadplane = self.vehicle == "plane" and (self.prm("Q_ENABLE", 0) or 0) > 0
        self.multirotor = self.vehicle in ("copter", "heli") or self.quadplane
        self.airborne = self.vehicle in ("copter", "heli", "plane", "blimp", "unknown")
        self.outputs_inactive = False  # set by _motors when the FC is not driving any output
        self.grounded = False  # set by _motion_evidence when 'flying' shows no sign of flight
        mv = re.search(r"V?(\d+)\.(\d+)\.(\d+)", self.firmware or "")
        self.version = tuple(int(x) for x in mv.groups()) if mv else None

    def mode_name(self, num: Any) -> str:
        if isinstance(num, str):  # pre-3.2 text logs store the mode name
            return num.upper()
        from pymavlink import mavutil
        mt = {"copter": mavutil.mavlink.MAV_TYPE_QUADROTOR, "heli": mavutil.mavlink.MAV_TYPE_HELICOPTER,
              "plane": mavutil.mavlink.MAV_TYPE_FIXED_WING, "rover": mavutil.mavlink.MAV_TYPE_GROUND_ROVER,
              "sub": mavutil.mavlink.MAV_TYPE_SUBMARINE}.get(self.vehicle)
        mapping = mavutil.mode_mapping_bynumber(mt) if mt is not None else None
        return (mapping or {}).get(int(num), f"MODE{int(num)}")

    # -- time ------------------------------------------------------------------------
    def _time_bounds(self) -> None:
        lo, hi = math.inf, -math.inf
        for n in ("ATT", "IMU", "BARO", "CTUN", "RCOU", "PARM", "GPS", "BAT", "MSG", "PM", "VIBE"):
            d = self.log.get(n)
            if d is not None and "t" in d and len(d["t"]):
                lo, hi = min(lo, float(d["t"].min())), max(hi, float(d["t"].max()))
        self.t0, self.t1 = (lo, hi) if lo < hi else (0.0, 0.0)

    # -- armed / flying -------------------------------------------------------------
    def _armed_and_flying(self) -> None:
        trans: list[tuple[float, bool]] = []
        arm, ev = self.log.get("ARM"), self.log.get("EV")
        if arm is not None and "ArmState" in arm:
            trans = [(float(t), bool(s)) for t, s in zip(arm["t"], arm["ArmState"])]
            self.arm_source = "ARM"
        elif ev is not None:
            trans = [(float(t), int(i) == 10) for t, i in zip(ev["t"], ev["Id"]) if int(i) in (10, 11)]
            self.arm_source = "EV"
        else:
            st = self.log.get("STAT")
            if st is not None and "Armed" in st:
                a = st["Armed"] > 0
                trans = [(float(st["t"][i]), bool(a[i])) for i in range(len(a))
                         if i == 0 or a[i] != a[i - 1]]
                self.arm_source = "STAT"
            else:
                self.arm_source = "none"
        # a first record that is a disarm means the log opened while already armed (LOG_DISARMED=0
        # opens the file on arming, so the ARM record itself is often missing)
        self.armed_ivs = self._ivs_from_transitions(trans, bool(trans) and not trans[0][1])
        self.armed_at_end = bool(trans) and self._left_open
        if trans and not trans[0][1]:
            self.notes.append("log starts already armed (first arming record is a disarm)")
        if not trans:
            self.armed_ivs = [(self.t0, self.t1)]
            self.notes.append("no arming records; whole log treated as armed")

        self.fly_source = "armed"
        fly: list[tuple[float, float]] = []
        if self.vehicle in ("copter", "heli") and ev is not None:
            ids = ev["Id"].astype(int)
            if np.any(ids == 28) or np.any(ids == 18):
                tr = [(float(t), i == 28) for t, i in zip(ev["t"], ids) if i in (28, 18, 11)]
                started_flying = bool(tr) and int(ids[np.isin(ids, (28, 18, 11))][0]) == 18
                fly = self._ivs_from_transitions(tr, started_flying)
                self.fly_source = "EV NOT_LANDED/LAND_COMPLETE"
        elif self.vehicle == "plane":
            st = self.log.get("STAT")
            if st is not None and "isFlying" in st:
                f = st["isFlying"] > 0
                tr = [(float(st["t"][i]), bool(f[i])) for i in range(len(f)) if i == 0 or f[i] != f[i - 1]]
                fly = self._ivs_from_transitions(tr)
                self.fly_source = "STAT.isFlying"
        self.flying_at_end = False
        if fly:
            self.flying_at_end = self._left_open
            self.fly_ivs = [iv for iv in fly if iv[1] - iv[0] >= 3.0] or fly  # drop land-detector flaps
        else:
            self.fly_ivs = self.armed_ivs
            self.flying_at_end = self.armed_at_end

    def _ivs_from_transitions(self, trans: list[tuple[float, bool]],
                              on_at_start: bool = False) -> list[tuple[float, float]]:
        ivs: list[tuple[float, float]] = []
        start = self.t0 if on_at_start else None
        for t, on in trans:
            if on and start is None:
                start = t
            elif not on and start is not None:
                ivs.append((start, t))
                start = None
        self._left_open = start is not None  # no closing transition before the log ended
        if start is not None:
            ivs.append((start, self.t1))
        return ivs

    def fly_mask(self, t: np.ndarray | None) -> np.ndarray:
        if t is None:
            return np.zeros(0, dtype=bool)
        m = _in_ivs(t, self.fly_ivs)
        return m if m.any() else np.ones(len(t), dtype=bool)

    def flying_at(self, t: float, margin: float = 0.0) -> bool:
        """True if t lies in a flying interval (at least `margin` s inside it)."""
        return any(a + margin <= t <= b - margin for a, b in self.fly_ivs)

    @property
    def fly_time(self) -> float:
        return sum(b - a for a, b in self.fly_ivs)

    def throttle(self) -> tuple[np.ndarray, np.ndarray] | None:
        """(t, throttle 0..1) from the vehicle's throttle-output log field."""
        for name in (("QTUN",) if self.quadplane else ()) + ("CTUN",):
            d = self.log.get(name)
            thr = _col(d, "ThO", "ThrOut")
            if d is not None and thr is not None and "t" in d:
                thr = thr.astype(float)
                mx = float(np.nanmax(np.abs(thr))) if thr.size else 0.0
                if mx > 1.5:  # Plane CTUN.ThO is percent; pre-3.3 Copter ThrOut is 0..1000
                    thr = thr / (100.0 if mx <= 100.5 else 1000.0)
                return d["t"], thr
        return None


# --------------------------------------------------------------------------------------
# Sections
# --------------------------------------------------------------------------------------

_KEY_PARAM_PREFIX = {
    "common": ("INS_HNTCH_", "INS_HNTC2_", "INS_GYRO_FILTER", "INS_ACCEL_FILTER", "INS_GYRO_RATE",
               "INS_LOG_BAT_", "INS_RAW_LOG_OPT", "FFT_ENABLE", "FFT_MINHZ", "FFT_MAXHZ", "BATT_",
               "FS_", "LOG_BITMASK", "SCHED_LOOP_RATE", "AHRS_EKF_TYPE", "EK3_SRC1_", "BRD_VBUS_MIN",
               "COMPASS_USE", "GPS_TYPE"),
    "copter": ("ATC_RAT_", "ATC_ANG_", "ATC_ACCEL_", "ATC_INPUT_TC", "MOT_", "FRAME_CLASS",
               "FRAME_TYPE", "PSC_ACCZ_", "PSC_D_ACC_"),
    "plane": ("RLL_RATE_", "PTCH_RATE_", "YAW_RATE_", "RLL2SRV_", "PTCH2SRV_", "THR_", "TRIM_THROTTLE",
              "ARSPD_FBW_", "AIRSPEED_", "Q_ENABLE", "Q_FRAME_", "Q_A_RAT_", "Q_M_"),
    "rover": ("ATC_STR_", "ATC_SPEED_", "CRUISE_", "MOT_", "FRAME_"),
}
_SKIP_PARAM = re.compile(r"(_SERIAL_NUM|_I2C_|_ADDR|_PIN|_BUS)$")


def _identity(ctx: _Ctx) -> dict:
    log = ctx.log
    board = None
    for _, s in ctx.msgs:
        mb = re.match(r"^(\S+) [0-9A-F]{8} [0-9A-F]{8} [0-9A-F]{8}$", s)
        if mb:
            board = mb.group(1)
            break
    frame = next((s.split(":", 1)[1].strip() for _, s in ctx.msgs if s.startswith("Frame:")), None)
    fc = ctx.prm("Q_FRAME_CLASS" if ctx.quadplane else "FRAME_CLASS")
    ft = ctx.prm("Q_FRAME_TYPE" if ctx.quadplane else "FRAME_TYPE")
    if frame is None and fc is not None and ctx.multirotor:
        frame = f"{_FRAME_CLASS.get(int(fc), fc)}/{_FRAME_TYPE.get(int(ft or 0), ft)}"

    utc = None
    g = log.get("GPS")
    if g is not None and "GWk" in g and "GMS" in g:
        st = g["Status"] if "Status" in g else np.full(len(g["GWk"]), 3.0)
        ok = np.flatnonzero((g["GWk"] > 0) & (st >= 3))
        if ok.size:
            i = ok[0]
            gps_t = _GPS_EPOCH + _dt.timedelta(weeks=float(g["GWk"][i]), milliseconds=float(g["GMS"][i]),
                                               seconds=-_GPS_LEAP_S)
            utc = (gps_t - _dt.timedelta(seconds=float(g["t"][i]) - ctx.t0)).isoformat(timespec="seconds")

    modes = []
    md = log.get("MODE")
    if md is not None:
        num = _col(md, "ModeNum", "Mode")
        rsn = _col(md, "Rsn")
        for i in range(len(md["t"])):
            mode = ctx.mode_name(num[i] if isinstance(num[i], str) else int(num[i]))
            modes.append({"t": _r(md["t"][i], 1), "mode": mode,
                          **({"reason": _MODE_REASON.get(int(rsn[i]), int(rsn[i]))} if rsn is not None else {})})
    arming = []
    a = log.get("ARM")
    if a is not None:
        for i in range(len(a["t"])):
            e = {"t": _r(a["t"][i], 1), "armed": bool(a["ArmState"][i])}
            if "Method" in a:
                e["method"] = _ARM_METHOD.get(int(a["Method"][i]), int(a["Method"][i]))
            if "Forced" in a and a["Forced"][i]:
                e["forced"] = True
            arming.append(e)

    keep = _KEY_PARAM_PREFIX["common"] + _KEY_PARAM_PREFIX.get(ctx.vehicle if ctx.vehicle != "heli" else "copter", ())
    key_params = {k: _r(v, 5) for k, v in sorted(ctx.params.items())
                  if k.startswith(keep) and not _SKIP_PARAM.search(k)}
    motion = _motion_evidence(ctx)
    motor_ch = {k: int(v) for k, v in ctx.params.items()
                if re.fullmatch(r"SERVO\d+_FUNCTION", k) and v and (33 <= v <= 40 or 82 <= v <= 85
                                                                    or v in _SERVO_FUNC)}
    return {
        "vehicle": ctx.vehicle, "quadplane": ctx.quadplane, "firmware": ctx.firmware,
        "version": ".".join(map(str, ctx.version)) if ctx.version else None,
        "board": board, "frame": frame, "log_start_utc": utc,
        "log_span_s": _r(ctx.t1 - ctx.t0, 1), "log_t0_s": _r(ctx.t0, 1),
        "armed_time_s": _r(sum(b - a for a, b in ctx.armed_ivs), 1),
        "flight_time_s": None if ctx.untimed else _r(ctx.fly_time, 1), "flying_detected_by": ctx.fly_source,
        "flights": [{"takeoff_t": _r(a_, 1), "land_t": _r(b_, 1), "duration_s": _r(b_ - a_, 1)}
                    for a_, b_ in ctx.fly_ivs],
        "armed_at_log_end": ctx.armed_at_end, "motion_while_flying": motion, "modes": modes[:60],
        "mode_changes": len(modes), "arming": arming[:40],
        "key_params": key_params, "servo_functions": motor_ch,
        "params_changed_in_log": ctx.param_changes[:40],
        "param_count": len(ctx.params),
        "notes": ctx.notes + ({"gps_relative": ["no boot timestamps; times are seconds from the first GPS "
                                                "time-of-week record"],
                               True: ["log has no timestamps; times are record indices"]}.get(log.untimed, [])),
    }


def _motion_evidence(ctx: _Ctx) -> dict:
    """Altitude range and GPS speed over the 'flying' intervals: flags bench/ground tests that
    the land detector or STAT.isFlying still called flight (analyses then describe idle noise)."""
    ev: dict[str, Any] = {}
    for name, fld in (("BARO", "Alt"), ("CTUN", "Alt"), ("CTUN", "BAlt"), ("CTUN", "BarAlt")):
        d = ctx.log.get(name)
        if d is not None and fld in d:
            if "I" in d:
                d = _split(d, "I").get(0, d)
            m = ctx.fly_mask(d["t"])
            if m.any():
                ev["alt_range_m"] = _r(np.ptp(d[fld][m]), 1)
                ev["alt_source"] = f"{name}.{fld}"
                break
    g = ctx.log.get("GPS")
    if g is not None and "Spd" in g:
        m = ctx.fly_mask(g["t"]) & (g["Status"] >= 3 if "Status" in g else True)
        if np.any(m):
            ev["gps_speed_max_m_s"] = _r(np.max(g["Spd"][m]), 1)
    att = ctx.log.get("ATT")
    if att is not None and "Roll" in att:
        m = ctx.fly_mask(att["t"])
        if m.any():
            ev["max_tilt_deg"] = _r(max(np.max(np.abs(att["Roll"][m])), np.max(np.abs(att["Pitch"][m]))), 0)
    esc = ctx.log.get("ESC")
    if esc is not None and "RPM" in esc:
        m = ctx.fly_mask(esc["t"])
        if m.any():
            ev["esc_rpm_max"] = _r(np.max(esc["RPM"][m]), 0)
    alt, spd, tilt = ev.get("alt_range_m"), ev.get("gps_speed_max_m_s"), ev.get("max_tilt_deg")
    if ctx.multirotor:  # hovering can be slow, but a flight climbs; a flip is a crash, not a bench test
        grounded = (ev.get("esc_rpm_max") is not None and ev["esc_rpm_max"] < 100) or (
            alt is not None and (alt < 1.0 or (alt < 3.0 and spd is not None and spd < 1.0))
            and (tilt is None or tilt < 45))
    else:  # fixed wing cannot fly slowly
        grounded = spd is not None and spd < 5.0 and (alt is None or alt < 10)
    if ctx.airborne and ctx.fly_time > 10 and grounded:
        ev["no_flight_evidence"] = True
        ctx.grounded = True
        facts = ", ".join(x for x in (f"ESC telemetry max {ev['esc_rpm_max']:.0f} rpm" if "esc_rpm_max" in ev else "",
                                      f"altitude varied only {alt} m" if alt is not None else "",
                                      f"GPS speed max {spd} m/s" if spd is not None else "no GPS fix",
                                      f"tilt max {tilt} deg" if tilt is not None else "") if x)
        ctx.add("warning", "identity", f"'flying' per {ctx.fly_source} for {ctx.fly_time:.0f} s but {facts} — likely "
                "a ground/bench test; 'in flight' statistics describe ground running", ev)
    return ev


_NOTABLE_MSG = re.compile(
    r"prearm|fail|error|ekf|lane|glitch|crash|thrust|imbalance|vibrat|internal|compass|mag |"
    r"gps|battery|radio|brown|watchdog|reset|parachute|fence|terrain|clip|landed|land |"
    r"emergency|potential|unhealthy|timeout|lost", re.I)


def _errors_events(ctx: _Ctx) -> dict:
    log = ctx.log
    errors: list[dict] = []
    agg: dict[tuple[int, int], dict] = {}
    err = log.get("ERR")
    if err is not None:
        for t, s, c in zip(err["t"], err["Subsys"], err["ECode"]):
            s, c = int(s), int(c)
            if s == 10:
                meaning = f"could not enter mode {ctx.mode_name(c)}"
            elif s == 24:
                meaning = f"EKF primary changed to core {c}"
            else:
                meaning = _ERR_CODES.get(s, {}).get(c, f"code {c}")
            e = {"t": _r(t, 1), "subsys": _ERR_SUBSYS.get(s, str(s)), "code": c, "meaning": meaning,
                 "in_flight": ctx.flying_at(float(t))}
            errors.append(e)
            g = agg.setdefault((s, c), {"count": 0, "first_t": e["t"], "in_flight": 0, "e": e})
            g["count"] += 1
            g["in_flight"] += int(e["in_flight"])
    for (s, c), g in agg.items():
        sev = _err_severity(s, c)
        if sev is None:
            continue
        e = g["e"]
        page = {12: "crash_check", 25: P_YAW_IMB, 29: P_VIBE_FS, 5: "radio-failsafe", 6: P_BATT_FS,
                17: P_EKF_FS, 16: P_EKF_FS, 11: "gps-failsafe-glitch-protection"}.get(s, P_DIAG)
        if s == 24 and not g["in_flight"]:
            sev = "info"
        ctx.add(sev, "errors", f"ERR {e['subsys']}: {e['meaning']}",
                {"count": g["count"], "first_t_s": g["first_t"], "in_flight": g["in_flight"],
                 "subsys": s, "ecode": c}, page=page)

    events: list[dict] = []
    ev = log.get("EV")
    counts: dict[str, int] = {}
    if ev is not None:
        for t, i in zip(ev["t"], ev["Id"]):
            name = _EV.get(int(i), f"EV{int(i)}")
            counts[name] = counts.get(name, 0) + 1
            events.append({"t": _r(t, 1), "event": name})
        for name, sev, msg in (("PARACHUTE_RELEASED", "critical", "parachute released"),
                               ("MOTORS_EMERGENCY_STOPPED", "critical", "motor emergency stop engaged in flight"),
                               ("ROTOR_SPEED_BELOW_CRITICAL", "warning", "rotor speed below critical in flight")):
            ts = [e["t"] for e in events if e["event"] == name
                  and (name == "PARACHUTE_RELEASED" or ctx.flying_at(e["t"], margin=2.0))]
            if ts:
                ctx.add(sev, "errors", msg, {"count": len(ts), "times_s": ts[:10]}, page=P_DIAG)
        takeoffs = [a for a, _ in ctx.fly_ivs]
        in_flight_resets = [e for e in events if e["event"] in ("EKF_YAW_RESET", "EKF_ALT_RESET")
                            and ctx.flying_at(e["t"])
                            and not (e["event"] == "EKF_YAW_RESET" and any(0 <= e["t"] - a <= 15 for a in takeoffs))]
        if in_flight_resets:  # (yaw resets within 15 s of takeoff are the normal in-flight yaw alignment)
            ctx.add("info", "ekf", f"{len(in_flight_resets)} EKF yaw/alt reset(s) while flying (not the post-takeoff "
                    "yaw alignment)", {"events": in_flight_resets[:10]})

    # mode changes caused by failsafes; disarms by failsafe/crash
    failsafes = []
    md = log.get("MODE")
    if md is not None and "Rsn" in md:
        num = _col(md, "ModeNum", "Mode")
        for t, n, r in zip(md["t"], num, md["Rsn"]):
            if int(r) in _FAILSAFE_REASONS:
                failsafes.append({"t": _r(t, 1), "to_mode": ctx.mode_name(n if isinstance(n, str) else int(n)),
                                  "reason": _MODE_REASON.get(int(r), int(r))})
    for f in failsafes:
        ctx.add("warning", "errors", f"failsafe mode change to {f['to_mode']} ({f['reason']})",
                {"t_s": f["t"]}, page=P_DIAG)
    arm = log.get("ARM")
    if arm is not None and "Method" in arm:
        for t, s, m in zip(arm["t"], arm["ArmState"], arm["Method"]):
            meth = _ARM_METHOD.get(int(m), str(int(m)))
            if not s and (meth == "CRASH" or "FAILSAFE" in meth):
                ctx.add("critical" if meth == "CRASH" else "warning", "errors",
                        f"disarmed by {meth}", {"t_s": _r(t, 1)}, page=P_DIAG)

    # log ends in the air -> brownout / crash signature
    if (ctx.flying_at_end and ctx.fly_source != "armed") or (ctx.armed_at_end and ctx.arm_source != "none"):
        alt = None
        ct = log.get("CTUN")
        a_ = _col(ct, "Alt")
        if a_ is not None and len(a_):
            alt = float(a_[-1])
        if ctx.flying_at_end or (alt is not None and alt > 2):
            strong = ctx.flying_at_end and ctx.fly_source != "armed" and ctx.t1 - ctx.t0 > 60
            ctx.add("critical" if strong else "warning", "power",
                    "log ends while the vehicle is still " + ("flying" if ctx.flying_at_end else "armed") +
                    " — the wiki's signature of a brown-out (or crash/power loss), unless the file is simply "
                    "truncated; check the last seconds of POWR.Vcc, BAT and attitude",
                    {"log_end_t_s": ctx.t1, "last_ctun_alt_m": alt, "flying_at_end": ctx.flying_at_end,
                     "log_span_s": ctx.t1 - ctx.t0}, page=P_DIAG)

    notable = [{"t": _r(t, 1), "text": s} for t, s in ctx.msgs if _NOTABLE_MSG.search(s)]
    seen, notable_u = set(), []
    for n in notable:
        if n["text"] not in seen:
            seen.add(n["text"])
            notable_u.append(n)
    return {"errors": errors[:80], "error_count": len(errors), "events": events[:80],
            "event_counts": counts, "failsafe_mode_changes": failsafes,
            "notable_messages": notable_u[:50], "message_count": len(ctx.msgs),
            "boot_messages": [s for _, s in ctx.msgs[:12]]}


def _err_severity(s: int, c: int) -> str | None:
    if c == 0 and s not in (10, 24):
        return None  # "resolved"
    if s in (12, 17, 19, 29) or (s == 25 and c == 1) or (s == 15 and c in (2, 3)):
        return "critical"
    if s in (2, 3, 5, 6, 7, 8, 9, 10, 11, 16, 18, 20, 23, 24, 26, 27, 28, 30, 31):
        return "warning"
    return "info"


# -- vibration ---------------------------------------------------------------------------

def _vibration(ctx: _Ctx) -> dict:
    v = ctx.log.get("VIBE")
    if v is None:
        return {"available": False, "note": "no VIBE messages in log"}
    per: dict[int, dict] = {}
    if "IMU" in v:
        groups = {i: (d, _col(d, "Clip")) for i, d in _split(v, "IMU").items()}
    else:  # pre-4.0: one VIBE row for the primary IMU, clip counters per IMU in Clip0..2
        groups = {0: (v, _col(v, "Clip0"))}
        for i in (1, 2):
            if f"Clip{i}" in v and np.nanmax(v[f"Clip{i}"]) > 0:
                groups[i] = ({"t": v["t"]}, v[f"Clip{i}"])
    worst: tuple[float, int, str] = (-1.0, 0, "")
    for imu, (d, clip) in groups.items():
        m = ctx.fly_mask(d["t"])
        e: dict[str, Any] = {}
        for ax in ("VibeX", "VibeY", "VibeZ"):
            if ax in d:
                e[ax] = _stats(d[ax][m], (50, 95), 2)
                p95 = e[ax]["p95"] if e[ax] else None
                if p95 is not None and p95 > worst[0]:
                    worst = (p95, imu, ax)
        if clip is not None:
            c = clip[m].astype(float)
            dc = np.diff(c) if c.size > 1 else np.zeros(0)
            inc = float(np.sum(dc[dc > 0]))
            tt = d["t"][m][1:] if c.size > 1 else np.zeros(0)
            win = np.floor((tt - tt.min()) / 5.0) if tt.size else np.zeros(0)
            n_win = len(np.unique(win))  # only windows that contain flight samples
            win_hit = len(np.unique(win[dc > 0])) if dc.size else 0
            e["clip"] = {"total_log": _r(np.nanmax(clip) - np.nanmin(clip), 0), "in_flight": _r(inc, 0),
                         "flight_5s_windows_with_clipping": win_hit, "flight_5s_windows": n_win}
            regular = n_win >= 6 and win_hit / n_win >= 0.2
            if regular or (inc >= _CLIP_OK and win_hit > 2):
                ctx.add("warning" if inc < 10 * _CLIP_OK else "critical", "vibration",
                        f"IMU{imu} accelerometer clipping in flight ({int(inc)} events, in {win_hit}/{n_win} "
                        "5-s windows) — the wiki treats regularly increasing clipping as a serious "
                        "vibration problem", {"clip_in_flight": inc, "windows_with_clip": win_hit,
                                              "windows": n_win}, page=P_VIBE)
            elif inc >= _CLIP_OK:
                tb = float(tt[dc > 0][0]) if np.any(dc > 0) else None
                ctx.add("info", "vibration", f"IMU{imu}: burst of {int(inc)} clipping events in {win_hit} "
                                             f"5-s window(s) "
                        f"from t={tb:.1f} s — an impact/hard landing signature rather than steady vibration (wiki: "
                        "clipping during hard landings is likely ok)", {"clip_in_flight": inc, "first_t_s": tb},
                        page=P_VIBE)
            elif inc > 0:
                ctx.add("info", "vibration", f"IMU{imu}: {int(inc)} clipping events in flight (wiki: <100 is "
                        "likely ok, e.g. hard landings)", {"clip_in_flight": inc}, page=P_VIBE)
        per[imu] = e

    if worst[0] >= 0:
        imu = worst[1]
        e = per[imu]
        p95 = {ax: (e[ax] or {}).get("p95") for ax in ("VibeX", "VibeY", "VibeZ") if ax in e}
        mx = max((e[ax] or {}).get("max") or 0 for ax in p95)
        hint = _vibe_axis_hint(p95)
        ev = {"imu": imu, **{f"{ax}_p95": v_ for ax, v_ in p95.items()}, "max": mx}
        if worst[0] > _VIBE_BAD:
            ctx.add("critical", "vibration", f"IMU{imu} vibration p95 {worst[0]:.0f} m/s/s on {worst[2]} "
                    f"(>60: wiki says position/altitude hold nearly always has problems). {hint}", ev, page=P_VIBE)
        elif worst[0] > _VIBE_OK:
            ctx.add("warning", "vibration", f"IMU{imu} vibration p95 {worst[0]:.0f} m/s/s on {worst[2]} "
                    f"(30-60: wiki says 'may have problems'). {hint}", ev, page=P_VIBE)
        elif mx > _VIBE_OK:
            ctx.add("info", "vibration", f"vibration normally <30 m/s/s (p95 {worst[0]:.1f}) with peaks to "
                    f"{mx:.0f} — acceptable per wiki if brief (e.g. landing)", ev, page=P_VIBE)
        else:
            ctx.add("ok", "vibration", f"vibration within the wiki's 30 m/s/s guideline on all IMUs "
                    f"(worst p95 {worst[0]:.1f} m/s/s, IMU{imu} {worst[2]})", ev, page=P_VIBE)
    return {"available": True, "per_imu": per, "units": "m/s/s",
            "thresholds": {"ok_below": _VIBE_OK, "bad_above": _VIBE_BAD, "clip_ok_below": _CLIP_OK}}


def _vibe_axis_hint(p95: dict[str, float | None]) -> str:
    x, y, z = (p95.get(k) or 0 for k in ("VibeX", "VibeY", "VibeZ"))
    hi = _VIBE_OK * 0.66
    if x > hi and y > hi:
        return "X and Y both high: wiki suggests motor bearing/prop balance or better FC damping."
    if x > hi or y > hi:
        return "Only one of X/Y high: wiki suggests FC mounting (wire touching/restraining the FC)."
    if z > hi:
        return "Z high: wiki suggests prop tracking (bent blade) or vertical motor play."
    return ""


# -- IMU noise / harmonic notch ------------------------------------------------------------

def _notch_config(ctx: _Ctx) -> list[dict]:
    out = []
    for pre in ("INS_HNTCH_", "INS_HNTC2_"):
        en = ctx.prm(pre + "ENABLE")
        if en is None:
            continue
        n: dict[str, Any] = {"param_prefix": pre, "enabled": bool(en)}
        if en:
            mode = int(ctx.prm(pre + "MODE", 1) or 0)
            hm = int(ctx.prm(pre + "HMNCS", 3) or 0)
            opts = int(ctx.prm(pre + "OPTS", 0) or 0)
            n.update({"mode": _HNTCH_MODE.get(mode, mode), "mode_num": mode,
                      "freq_hz": ctx.prm(pre + "FREQ"), "bw_hz": ctx.prm(pre + "BW"),
                      "att_db": ctx.prm(pre + "ATT"), "ref": ctx.prm(pre + "REF"),
                      "fm_rat": ctx.prm(pre + "FM_RAT", 1.0),
                      "harmonics": [b + 1 for b in range(16) if hm & (1 << b)],
                      "options": _decode_bits(opts, _HNTCH_OPTS)})
        out.append(n)
    return out


def _psd_batches(ctx: _Ctx) -> dict | None:
    """Average PSD per (sensor, pre/post, imu) from ISBH/ISBD batches, mirroring mavfft_isb."""
    h, d = ctx.log.get("ISBH"), ctx.log.get("ISBD")
    if h is None or d is None or not len(h["t"]):
        return None
    n_imu = _n_imus(ctx)
    opt = int(ctx.prm("INS_LOG_BAT_OPT", 0) or 0)
    offset_post = bool(opt & 4) or (bool(opt & 2) and bool(opt & 1))
    hi = np.searchsorted(h["t"], d["t"], side="right") - 1
    ok = hi >= 0
    ok[ok] &= d["N"][ok] == h["N"][hi[ok]]
    order = np.lexsort((d["seqno"], hi))
    order = order[ok[order]]
    groups: dict[tuple, dict] = {}
    fly_used = total = 0
    bounds = np.flatnonzero(np.diff(hi[order])) + 1
    for rows in np.split(order, bounds):
        if rows.size == 0:
            continue
        k = int(hi[rows[0]])
        cnt = int(h["smp_cnt"][k])
        seq = d["seqno"][rows].astype(int)
        if cnt <= 0 or rows.size * 32 != cnt or not np.array_equal(seq, np.arange(rows.size)):
            continue
        total += 1
        start = float(h["SampleUS"][k]) / 1e6 if "SampleUS" in h else float(h["t"][k])
        if not ctx.flying_at(start):
            continue
        fly_used += 1
        stype, inst = int(h["type"][k]), int(h["instance"][k])
        post = inst >= n_imu if offset_post else bool(opt & 2)
        imu = inst % n_imu if offset_post else inst
        fs = float(h["smp_rate"][k])
        mul = float(h["mul"][k]) or 1.0
        key = ("gyro" if stype == 1 else "accel", "post" if post else "pre", imu, cnt, round(fs))
        g = groups.setdefault(key, {"sum": np.zeros((3, cnt // 2 + 1)), "n": 0, "fs": fs, "t": []})
        win = np.hanning(cnt)
        for a, ax in enumerate(("x", "y", "z")):
            x = d[ax][rows].ravel().astype(float) / mul
            if stype == 1:
                x = np.degrees(x)
            p = np.abs(np.fft.rfft(x * win)) ** 2
            p[0] = p[-1] = 0
            g["sum"][a] += p
        g["n"] += 1
        g["t"].append(start)
    if not groups:
        return {"batches_total": total, "batches_in_flight": 0}
    spectra: dict[tuple, dict] = {}
    for (sensor, stage, imu, cnt, _fs), g in groups.items():
        k2 = (sensor, stage, imu)
        if k2 in spectra and spectra[k2]["n"] >= g["n"]:
            continue
        win = np.hanning(cnt)
        psd = 2 * (g["sum"] / g["n"]) / (g["fs"] * np.inner(win, win))
        spectra[k2] = {"f": np.fft.rfftfreq(cnt, 1.0 / g["fs"]), "psd": psd, "n": g["n"],
                       "fs": g["fs"], "t": np.array(g["t"])}
    return {"batches_total": total, "batches_in_flight": fly_used, "spectra": spectra}


def _n_imus(ctx: _Ctx) -> int:
    imu = ctx.log.get("IMU")
    if imu is not None and "I" in imu:
        return max(1, len(np.unique(imu["I"])))
    return 1 + sum(ctx.log.has(n) for n in ("IMU2", "IMU3"))


def _gyr_spectrum(ctx: _Ctx) -> dict | None:
    """Welch PSD of raw gyro logging, primary gyro, flying segments only.

    4.x logs GYR with an instance field (INS_RAW_LOG_OPT / LOG_BITMASK raw IMU); 3.x used GYR1/2/3.
    """
    name = next((n for n in ("GYR", "GYR1") if ctx.log.counts.get(n, 0) >= 4096), None)
    if name is None:
        return None
    g = ctx.log.get(name, limit=3_000_000)
    if g is None or "SampleUS" not in g:
        return None
    from scipy.signal import welch
    n_imu = _n_imus(ctx)
    opt = int(ctx.prm("INS_RAW_LOG_OPT", 0) or 0)
    out: dict[tuple, dict] = {}
    for inst, gi in _split(g, "I").items():
        stage = "post" if (opt & 8 and inst >= n_imu) or (opt & 4 and not opt & 8) else "pre"
        imu = inst % n_imu if opt & 8 else inst
        if ("gyro", stage, imu) in out or imu != 0 and ("gyro", stage, 0) in out:
            continue
        ts = gi["SampleUS"] / 1e6
        dt = np.diff(ts)
        if dt.size < 1024:
            continue
        fs = 1.0 / float(np.median(dt[dt > 0]))
        fly = ctx.fly_mask(ts)
        # raw logging on slow cards drops records: bridge short gaps (<12 ms) by resampling onto a
        # uniform grid, split at longer ones, and pick the longest Welch window the pieces support
        breaks = np.flatnonzero((dt > 0.012) | (dt <= 0)) + 1
        segs = []
        for seg in np.split(np.arange(ts.size), breaks):
            seg = seg[fly[seg]]
            if seg.size >= 128:
                segs.append(seg)
        lens = np.array([ts[sg[-1]] - ts[sg[0]] for sg in segs]) * fs if segs else np.zeros(0)
        nper = next((k for k in (1024, 512, 256, 128) if lens[lens >= k].sum() >= 8 * k), None)
        acc, n, f = None, 0, None
        for seg, ln in zip(segs, lens):
            if nper is None or ln < nper:
                continue
            tu = np.arange(ts[seg[0]], ts[seg[-1]], 1.0 / fs)
            ps = [welch(np.degrees(np.interp(tu, ts[seg], gi[ax][seg])), fs=fs, nperseg=nper, window="hann")
                  for ax in ("GyrX", "GyrY", "GyrZ")]
            f = ps[0][0]
            arr = np.array([pp for _, pp in ps]) * tu.size
            acc = arr if acc is None else acc + arr
            n += tu.size
        if acc is not None:
            out[("gyro", stage, imu)] = {"f": f, "psd": acc / n, "n": n, "fs": fs, "t": np.array([]),
                                         "nperseg": nper, "segments": int(np.sum(lens >= nper))}
    return {"spectra": out} if out else None


def _peaks(f: np.ndarray, psd: np.ndarray, fmin: float = 15.0) -> tuple[list[dict], float]:
    """Up to 8 most prominent PSD peaks (>=6 dB prominence) above fmin, sorted by frequency.

    fmin=15 Hz keeps vehicle motion / control-band content out of the motor-noise search.
    """
    from scipy.signal import find_peaks
    db = 10 * np.log10(np.maximum(psd, 1e-12))
    band = (f >= fmin) & (f <= f[-1] * 0.95)
    if band.sum() < 8:
        return [], float("nan")
    floor = float(np.median(db[band]))
    df = f[1] - f[0]
    idx, props = find_peaks(np.where(band, db, db[band].min()), prominence=6.0,
                            distance=max(1, int(3.0 / df)))
    pk = sorted(zip(idx, props["prominences"]), key=lambda x: -x[1])[:8]
    return (sorted(({"freq_hz": _r(f[i], 1), "db": _r(db[i], 1), "above_floor_db": _r(db[i] - floor, 1),
                     "prominence_db": _r(pr, 1)} for i, pr in pk), key=lambda p: p["freq_hz"]), floor)


def _harmonic_family(peaks: list[dict]) -> dict | None:
    """Dominant peak, the fundamental it is a harmonic of (<=4x), and the family members.

    The notch must target the fundamental: a notch placed on a 2nd-harmonic peak leaves the
    lower fundamental unfiltered (wiki common-imu-fft-advanced-setup, Y6B example).
    """
    sig = [p for p in peaks if (p["prominence_db"] or 0) >= 10]
    if not sig:
        return None
    dom = max(sig, key=lambda p: p["db"])
    fund = dom
    for c in sig:
        if c["freq_hz"] >= dom["freq_hz"]:
            break
        k = dom["freq_hz"] / c["freq_hz"]
        if 2 <= round(k) <= 4 and abs(k - round(k)) < 0.12:
            fund = c
            break
    members = []
    for p in sig:  # tolerance in units of the fundamental, so high multiples don't match everything
        k = p["freq_hz"] / fund["freq_hz"]
        if 1 <= round(k) <= 8 and abs(k - round(k)) < 0.12:
            members.append({"freq_hz": p["freq_hz"], "harmonic": int(round(k)), "prominence_db": p["prominence_db"]})
    return {"dominant_hz": dom["freq_hz"], "fundamental_hz": fund["freq_hz"], "members": members}


def _logged_centres(ctx: _Ctx, instance: int) -> tuple[list[float], str] | None:
    """Median in-flight first-harmonic notch centre(s) actually used by the filter."""
    for name, flds in (("FTNS", ("NF",)), ("FCNS", ("CF",)),
                       ("FTN", tuple(f"NF{i}" for i in range(1, 13))), ("FCN", tuple(f"CF{i}" for i in range(1, 7)))):
        d = ctx.log.get(name)
        if d is None:
            continue
        sel = (d["I"] == instance) if "I" in d else np.full(len(d["t"]), instance == 0)
        m = ctx.fly_mask(d["t"]) & sel
        if not m.any():
            continue
        cs = sorted({round(float(np.median(d[f][m])), 1) for f in flds if f in d and np.median(d[f][m]) > 0})
        if cs:
            return cs, f"{name}.{flds[0]}" + ("..." if len(flds) > 1 else "")
    return None


def _imu_noise(ctx: _Ctx) -> dict:
    notches = _notch_config(ctx)
    out: dict[str, Any] = {"notches": notches, "gyro_lpf_hz": ctx.prm("INS_GYRO_FILTER"),
                           "accel_lpf_hz": ctx.prm("INS_ACCEL_FILTER")}
    gyro_rate = ctx.prm("INS_GYRO_RATE")
    backend = 1000.0 * 2 ** int(gyro_rate) if gyro_rate is not None else None
    out["gyro_backend_rate_hz"] = backend

    # config sanity from params alone
    for n in notches:
        if not n["enabled"]:
            continue
        pre, f0, h = n["param_prefix"], n.get("freq_hz") or 0, max(n.get("harmonics") or [1])
        if backend and f0 * h > backend / 2:
            ctx.add("warning", "imu_noise", f"{pre}FREQ {f0:.0f} Hz x harmonic {h} exceeds half the "
                    f"{backend:.0f} Hz gyro backend rate", {"freq_hz": f0, "max_harmonic": h,
                                                            "backend_hz": backend},
                    source="libraries/Filter/HarmonicNotchFilter.cpp (FREQ param doc)")
        mode = n.get("mode_num")
        if mode == 1 and not (n.get("ref") or 0) > 0:
            ctx.add("info", "imu_noise", f"{pre}MODE=1 (throttle) with REF=0: dynamic tracking disabled, notch "
                    f"is static at {f0:.0f} Hz", {"ref": n.get("ref")},
                    source="libraries/Filter/HarmonicNotchFilter.cpp (REF param doc)")
        if mode == 3 and not ctx.log.has("ESC"):
            ctx.add("warning", "imu_noise", f"{pre}MODE=3 (ESC telemetry) but no ESC telemetry in log — notch "
                    "has no RPM source", {}, page="common-esc-telem-based-notch")
        if mode in (2, 5) and not ctx.log.has("RPM"):
            ctx.add("warning", "imu_noise", f"{pre}MODE={mode} (RPM sensor) but no RPM messages in log", {},
                    page="common-rpm-based-notch")
        if mode == 4 and not (ctx.prm("FFT_ENABLE", 0) or 0):
            ctx.add("warning", "imu_noise", f"{pre}MODE=4 (in-flight FFT) but FFT_ENABLE=0", {}, page=P_FFT)

    # in-flight FFT (AP_GyroFFT)
    ftn1 = ctx.log.get("FTN1")
    fft_pk = None
    if ftn1 is not None:
        m = ctx.fly_mask(ftn1["t"])
        pk = ftn1["PkAvg"][m] if "PkAvg" in ftn1 else None
        e: dict[str, Any] = {"peak_avg_hz": _stats(pk, (10, 50, 90), 1)}
        for s in ("SnX", "SnY"):
            if s in ftn1:
                e[f"snr_{s[-1].lower()}"] = _stats(ftn1[s][m], (50,), 1)
        ftn2 = ctx.log.get("FTN2")
        if ftn2 is not None and "Id" in ftn2:
            c = ftn2["Id"] == 0
            m2 = ctx.fly_mask(ftn2["t"]) & c
            e["centre_peak_roll_hz"] = _stats(ftn2["PkX"][m2], (50,), 1)
            e["centre_peak_pitch_hz"] = _stats(ftn2["PkY"][m2], (50,), 1)
        mn, mx = ctx.prm("FFT_MINHZ"), ctx.prm("FFT_MAXHZ")
        e["fft_minhz"], e["fft_maxhz"] = mn, mx
        out["inflight_fft"] = e
        if pk is not None and pk.size:
            fft_pk = float(np.median(pk))
            if mn and abs(fft_pk - mn) < 1.0:
                ctx.add("warning", "imu_noise", f"in-flight FFT peak median sits at FFT_MINHZ ({mn:.0f} Hz): "
                        "FFT is not finding a noise peak above MINHZ (noise may be below MINHZ or too weak)",
                        {"peak_median_hz": fft_pk, "fft_minhz": mn}, page=P_FFT)
            elif mx and abs(fft_pk - mx) < 1.0:
                ctx.add("warning", "imu_noise", f"in-flight FFT peak median pinned at FFT_MAXHZ ({mx:.0f} Hz)",
                        {"peak_median_hz": fft_pk, "fft_maxhz": mx}, page=P_FFT)

    # spectra
    spec = _psd_batches(ctx)
    source = None
    if spec and spec.get("spectra"):
        source = "batch sampler (ISBH/ISBD)"
        out["batch_sampler"] = {"batches_total": spec["batches_total"],
                                "batches_in_flight": spec["batches_in_flight"],
                                "INS_LOG_BAT_OPT": ctx.prm("INS_LOG_BAT_OPT"),
                                "INS_LOG_BAT_MASK": ctx.prm("INS_LOG_BAT_MASK")}
    elif spec is not None:
        out["batch_sampler"] = {"batches_total": spec["batches_total"], "batches_in_flight": 0}
        spec = None
    if spec is None:
        spec = _gyr_spectrum(ctx)
        source = "raw IMU logging (GYR)" if spec else None
    if not spec:
        out["spectrum"] = None
        ctx.add("info", "imu_noise", "no FFT-able IMU data (no in-flight ISBH/ISBD batches or raw GYR): set "
                "INS_LOG_BAT_MASK=1 and INS_LOG_BAT_OPT=4 (pre+post filter batch sampling), or on 4.5+/H7 "
                "INS_RAW_LOG_OPT=9, then fly >=30-60 s including non-hover manoeuvres",
                {"has_FTN1": ftn1 is not None}, page=P_BATCH)
        out["how_to_enable"] = {
            "batch_sampler": {"INS_LOG_BAT_MASK": 1, "INS_LOG_BAT_OPT": 4,
                              "ref": _WIKI.format(site=ctx.site, page=P_BATCH)},
            "raw_imu_4.5+": {"INS_RAW_LOG_OPT": 9, "ref": _WIKI.format(site=ctx.site, page=P_RAW)}}
        return out
    out["_spectra"] = spec["spectra"]  # consumed by plots, stripped before JSON
    sp = spec["spectra"]
    out["spectrum_source"] = source
    res: dict[str, Any] = {}
    thr = ctx.throttle()
    for stage in ("pre", "post"):
        key = next((k for k in sorted(sp) if k[0] == "gyro" and k[1] == stage), None)
        if key is None:
            continue
        s = sp[key]
        pk, floor = _peaks(s["f"], s["psd"][0] + s["psd"][1])
        band = s["f"] >= 10
        rms = float(np.sqrt(np.sum(s["psd"][:, band]) * (s["f"][1] - s["f"][0])))
        e = {"imu": key[2], ("samples" if "nperseg" in s else "windows"): s["n"], "sample_rate_hz": _r(s["fs"], 1),
             "resolution_hz": _r(s["f"][1] - s["f"][0], 2), "peaks_roll_pitch": pk,
             "floor_db": _r(floor, 1), "rms_above_10hz_dps": _r(rms, 2)}
        if thr is not None and s["t"].size:
            e["throttle_during_windows"] = _r(np.nanmedian(_interp(thr[0], thr[1], s["t"])), 3)
        res[stage] = e
    out["gyro_spectrum"] = res
    out["units"] = "PSD dB re (deg/s)^2/Hz, roll+pitch"
    if "pre" not in res:
        out["note"] = "only post-filter gyro data: notch placement cannot be judged, residual peaks listed"
        return out

    fam = _harmonic_family(res["pre"]["peaks_roll_pitch"])
    if fam is None:
        if not [n for n in notches if n["enabled"]]:
            ctx.add("ok", "imu_noise", "no prominent (>=10 dB) motor-noise peak in the pre-filter gyro spectrum",
                    {"floor_db": res["pre"]["floor_db"]}, page=P_NOTCH)
        return out
    out["noise_peaks"] = fam
    f_dom, f_fund = fam["dominant_hz"], fam["fundamental_hz"]
    thr_v = res["pre"].get("throttle_during_windows")
    if thr_v is None and thr is not None:
        tm = ctx.fly_mask(thr[0])
        thr_v = _r(np.nanmedian(thr[1][tm]), 3) if tm.any() else None
    en = [(i, n) for i, n in enumerate(notches) if n["enabled"]]
    peaks_txt = f"motor-noise peak(s) {[m['freq_hz'] for m in fam['members']]} Hz (fundamental ~{f_fund:.0f} Hz)"
    ev0 = {"fundamental_hz": f_fund, "dominant_hz": f_dom, "hover_thrust": thr_v}
    if not notches:  # no INS_HNTCH_* params at all: firmware predates the harmonic notch (4.0)
        ctx.add("info", "imu_noise", f"{peaks_txt}; this firmware has no harmonic notch (added in 4.0) — only "
                f"INS_GYRO_FILTER={ctx.prm('INS_GYRO_FILTER')} Hz low-pass filters them; upgrading allows a notch at "
                f"~{f_fund:.0f} Hz", ev0, page=P_NOTCH)
    elif not en:
        hm = sorted({m["harmonic"] for m in fam["members"]} | {1})[:3]
        ctx.add("warning", "imu_noise", f"{peaks_txt} and no harmonic notch enabled; wiki throttle-notch recipe: "
                f"INS_HNTCH_ENABLE=1, MODE=1, FREQ~{f_fund:.0f}, BW~{f_fund / 2:.0f}, REF~hover thrust ({thr_v}), "
                f"HMNCS covering harmonics {hm}", ev0, page=P_THR_NOTCH)
    bands: list[tuple[float, float, str, int]] = []
    for idx, n in en:
        cen = _notch_centres(ctx, idx, n, thr_v, fft_pk)
        if cen is None:
            continue
        cs, how = cen
        n["centre_hz_in_flight"], n["centre_from"] = cs, how
        q = (n["freq_hz"] / n["bw_hz"]) if n.get("freq_hz") and n.get("bw_hz") else 2.0
        for c in cs:
            for h in n.get("harmonics") or [1]:
                bands.append((c * h, c * h / q, n["param_prefix"], h))
    if bands:
        out["notch_bands_hz"] = [{"centre": _r(c, 1), "width": _r(w, 1), "notch": pfx, "harmonic": h}
                                 for c, w, pfx, h in sorted(bands)[:16]]

        def covered(fq: float) -> bool:
            return any(abs(fq - c) <= w / 2 for c, w, _, _ in bands)

        cov = {str(m["freq_hz"]): covered(m["freq_hz"]) for m in fam["members"]}
        out["peak_covered_by_notch"] = cov
        ev = {"dominant_hz": f_dom, "fundamental_hz": f_fund, "notch_bands": out["notch_bands_hz"][:6]}
        if not covered(f_dom):
            ctx.add("warning", "imu_noise", f"no harmonic-notch band covers the dominant gyro noise peak at "
                    f"{f_dom:.0f} Hz (notch centres {[b['centre'] for b in out['notch_bands_hz'][:6]]} Hz)",
                    ev, page=P_NOTCH)
        elif f_fund < f_dom and not covered(f_fund):
            ctx.add("warning", "imu_noise", f"notch covers the {f_dom:.0f} Hz peak but not its fundamental at "
                    f"{f_fund:.0f} Hz — lower-frequency motor noise left unfiltered (wiki: harmonic notch targets "
                    "multiples of the fundamental)", ev, page="common-imu-fft-advanced-setup")
        else:
            miss = [m for m in fam["members"] if not covered(m["freq_hz"])]
            if miss:
                ctx.add("info", "imu_noise", f"notch covers the {f_dom:.0f} Hz dominant peak; harmonic peaks "
                        f"{[(m['freq_hz'], m['harmonic']) for m in miss]} (Hz, xfundamental) are not notched — "
                        "add HMNCS bits only if they matter (each harmonic costs CPU; wiki: three is usually safe)",
                        {**ev, "uncovered": miss}, page=P_NOTCH)
            else:
                ctx.add("ok", "imu_noise", f"harmonic notch bands cover all prominent gyro noise peaks "
                        f"({[m['freq_hz'] for m in fam['members']]} Hz)", ev, page=P_NOTCH)
    mn, mx = ctx.prm("FFT_MINHZ"), ctx.prm("FFT_MAXHZ")
    if any(n.get("mode_num") == 4 for _, n in en) and mn and mx:
        outside = [f for f in sorted({f_fund, f_dom}) if f < mn or f > mx]
        if outside:
            ctx.add("warning", "imu_noise", f"gyro noise peak(s) {outside} Hz lie outside FFT_MINHZ..FFT_MAXHZ "
                    f"({mn:.0f}-{mx:.0f} Hz); wiki: the FFT only analyses that range and results outside it can be "
                    "'somewhat random'", {"fft_minhz": mn, "fft_maxhz": mx, "peaks_outside": outside,
                                          "fft_peak_median_hz": fft_pk}, page="common-imu-fft-advanced-setup")
    if "post" in res:
        pre_key = next(k for k in sorted(sp) if k[0] == "gyro" and k[1] == "pre")
        post_key = next(k for k in sorted(sp) if k[0] == "gyro" and k[1] == "post")

        def db_at(key: tuple, fq: float) -> float:
            f = sp[key]["f"]
            i = int(np.argmin(np.abs(f - fq)))
            return 10 * float(np.log10(max(np.max((sp[key]["psd"][0] + sp[key]["psd"][1])[max(0, i - 1):i + 2]),
                                           1e-12)))

        att = db_at(pre_key, f_dom) - db_at(post_key, f_dom)
        out["filter_attenuation_at_dominant_db"] = _r(att, 1)
        resid = [p for p in res["post"]["peaks_roll_pitch"]
                 if abs(p["freq_hz"] - f_dom) <= max(3.0, 0.05 * f_dom) and (p["prominence_db"] or 0) >= 10]
        if resid:
            ctx.add("info", "imu_noise", f"filters cut the {f_dom:.0f} Hz peak by {att:.0f} dB but it is still a "
                    f"{resid[0]['prominence_db']:.0f} dB local peak post-filter — wiki: widen/deepen the notch only "
                    "if needed, as more notch = more delay", {"attenuation_db": att, "post_prominence_db":
                                                              resid[0]["prominence_db"]}, page=P_BATCH)
        elif en:
            ctx.add("ok", "imu_noise", f"filters attenuate the {f_dom:.0f} Hz peak by {att:.0f} dB with no residual "
                    "peak post-filter", {"attenuation_db": att}, page=P_BATCH)
    return out


def _notch_centres(ctx: _Ctx, idx: int, n: dict, thr_v: float | None,
                   fft_pk: float | None) -> tuple[list[float], str] | None:
    """Where the notch sat in flight: logged centre if available, else modelled from its mode."""
    logged = _logged_centres(ctx, idx)
    if logged:
        return logged[0], f"logged {logged[1]}"
    f0, ref, mode = n.get("freq_hz") or 0, n.get("ref") or 0, n.get("mode_num")
    if mode == 0 or ref <= 0:
        return [f0], "static FREQ"
    if mode == 1 and thr_v:  # AP_Vehicle::update_throttle_notch
        return [max(f0 * math.sqrt(thr_v / ref), f0 * (n.get("fm_rat") or 1.0))], "modelled FREQ*sqrt(thr/REF)"
    if mode == 4 and fft_pk:
        return [max(fft_pk, f0)], "modelled from FTN1.PkAvg (floored at FREQ)"
    if mode == 3:
        esc = ctx.log.get("ESC")
        if esc is not None and "RPM" in esc:
            m = ctx.fly_mask(esc["t"]) & (esc["RPM"] > 0)
            if m.any():
                return [max(float(np.median(esc["RPM"][m])) / 60.0 * ref, f0)], "modelled from ESC RPM/60*REF"
    if mode in (2, 5):
        rpm = ctx.log.get("RPM")
        if rpm is not None and "RPM" in rpm:
            sel = rpm["I"] == (0 if mode == 2 else 1) if "I" in rpm else np.ones(len(rpm["t"]), bool)
            m = ctx.fly_mask(rpm["t"]) & sel & (rpm["RPM"] > 0)
            if m.any():
                return [max(float(np.median(rpm["RPM"][m])) / 60.0 * ref, f0)], "modelled from RPM/60*REF"
    return None


def _gps_3d_fraction(ctx: _Ctx) -> float:
    g = ctx.log.get("GPS")
    if g is None or "Status" not in g:
        return 0.0
    if "I" in g:
        g = _split(g, "I").get(0, g)
    m = ctx.fly_mask(g["t"])
    return float(np.mean(g["Status"][m] >= 3)) if m.any() else 0.0


# -- EKF -----------------------------------------------------------------------------------

def _ekf(ctx: _Ctx) -> dict:
    log = ctx.log
    name = "XKF4" if log.has("XKF4") else "NKF4" if log.has("NKF4") else None
    out: dict[str, Any] = {"ekf_type": ctx.prm("AHRS_EKF_TYPE"), "source": name}
    if name is None:
        out["available"] = False
        return out
    d4 = log.get(name)
    cores = _split(d4, "C") if "C" in d4 else {0: d4}
    if "C" not in d4 and log.has(name[:3] + "9"):  # pre-4.0: second core in *KF9
        cores[1] = log.get(name[:3] + "9")
    thr = ctx.prm("FS_EKF_THRESH", 0.8) or 0.8
    per: dict[int, dict] = {}
    for c, d in cores.items():
        m = ctx.fly_mask(d["t"])
        e = {}
        for f in ("SV", "SP", "SH", "SM", "SVT"):
            if f in d and m.any():
                x = d[f][m]
                e[f] = {"p95": _r(np.percentile(x, 95), 2), "max": _r(x.max(), 2),
                        "pct_over_1": _r(100 * np.mean(x > 1.0), 1)}
        per[c] = e
    out["test_ratios_by_core"] = per

    # primary core & lane switches
    d0 = cores[min(cores)]
    prim = 0
    switches: list[float] = []
    if "PI" in d0:
        m = ctx.fly_mask(d0["t"])
        pi = d0["PI"].astype(int)
        ch = np.flatnonzero(np.diff(pi) != 0) + 1
        switches = [float(d0["t"][i]) for i in ch if m[i]]
        vals, cnts = np.unique(pi[m], return_counts=True)
        prim = int(vals[np.argmax(cnts)]) if vals.size else 0
    out["primary_core"] = prim
    out["lane_switches_in_flight"] = [_r(t, 1) for t in switches[:20]]
    if switches:
        ctx.add("warning", "ekf", f"{len(switches)} EKF lane switch(es) in flight — cores disagreed enough to "
                "change primary; look at which test ratio/IMU triggered it",
                {"times_s": out["lane_switches_in_flight"]}, page=P_EKF_FS)
    dp = cores.get(prim, d0)
    m = ctx.fly_mask(dp["t"])
    # test ratios > 1 on the primary core
    bad = {}
    for f, sensor in (("SV", "GPS velocity"), ("SP", "position"), ("SH", "height"), ("SM", "magnetometer")):
        if f in dp and m.any():
            frac = float(np.mean(dp[f][m] > 1.0))
            if frac > 0.01:
                bad[f] = (sensor, frac)
    for f, (sensor, frac) in bad.items():
        ctx.add("warning", "ekf", f"EKF {f} ({sensor}) test ratio >1 for {100 * frac:.1f}% of flight on primary "
                f"core {prim}: {sensor} measurements being rejected",
                {"core": prim, "pct_over_1": 100 * frac, "max": float(dp[f][m].max())},
                source=f"libraries/AP_NavEKF3/LogStructure.h ({name} doc: >1 means rejected)")
    # EKF failsafe condition: two of (compass, position, velocity) > FS_EKF_THRESH for 1 s
    if all(f in dp for f in ("SV", "SP", "SM")) and m.any():
        over = ((dp["SV"] > thr).astype(int) + (dp["SP"] > thr) + (dp["SM"] > thr)) >= 2
        over &= m
        longest = max((float(dp["t"][b - 1] - dp["t"][a]) for a, b in _runs(over)), default=0.0)
        out["ekf_failsafe_condition_longest_s"] = _r(longest, 2)
        if longest >= 1.0:
            ctx.add("warning", "ekf", f"two of SV/SP/SM exceeded FS_EKF_THRESH={thr} for {longest:.1f} s — the EKF "
                    "failsafe trigger condition", {"longest_s": longest, "fs_ekf_thresh": thr}, page=P_EKF_FS)
    # status bitmasks (TS bits 4/5 = airspeed/drag time out routinely on vehicles without them)
    gps3d = _gps_3d_fraction(ctx)
    for fld, bits, skip, label in (("TS", _EKF_TS_BITS, {4, 5}, "timeouts"),
                                   ("FS", _EKF_FS_BITS, set(), "faults")):
        if fld in dp and m.any():
            v = dp[fld][m].astype(int)
            hits = {n: _r(100 * np.mean(v & (1 << b) > 0), 1) for b, n in bits.items()
                    if b not in skip and np.any(v & (1 << b))}
            out[f"{label}_pct_of_flight"] = hits
            if not hits:
                continue
            no_gps = label == "timeouts" and set(hits) <= {"position", "velocity"} and gps3d < 0.1
            if no_gps:
                ctx.add("info", "ekf", f"EKF position/velocity aiding timed out ({hits}) — expected, GPS had a 3D "
                        f"fix for only {100 * gps3d:.0f}% of flight (non-GPS flight)", {"pct_of_flight": hits},
                        source="libraries/AP_NavEKF3/LogStructure.h (XKF4.TS)")
            else:
                ctx.add("warning", "ekf", f"EKF {label} in flight on core {prim}: {hits}", {"pct_of_flight": hits},
                        source="libraries/AP_NavEKF3/LogStructure.h (XKF4.TS/FS)")
    if "SS" in dp and m.any():
        ss = dp["SS"][m].astype(np.int64)
        flags = {n: _r(100 * np.mean(ss & (1 << b) > 0), 1)
                 for b, n in ((_SS_GPS_GLITCH, "GPS_GLITCHING"), (_SS_DEAD_RECKONING, "DEAD_RECKONING"),
                              (_SS_CONST_POS, "CONST_POS_MODE")) if np.any(ss & (1 << b))}
        out["solution_flags_pct_of_flight"] = flags
        if flags.get("GPS_GLITCHING"):
            ctx.add("warning", "ekf", f"EKF reports GPS glitching for {flags['GPS_GLITCHING']}% of flight",
                    {"pct": flags["GPS_GLITCHING"]}, page="gps-failsafe-glitch-protection")
    # innovations
    d3n = "XKF3" if name == "XKF4" else "NKF3"
    d3 = log.get(d3n)
    if d3 is not None:
        c3 = _split(d3, "C").get(prim) if "C" in d3 else d3
        if c3 is not None:
            m3 = ctx.fly_mask(c3["t"])
            out["innovations_primary"] = {f: {"rms": _r(np.sqrt(np.mean(c3[f][m3] ** 2)), 2),
                                              "max_abs": _r(np.max(np.abs(c3[f][m3])), 2)}
                                          for f in ("IVN", "IVE", "IVD", "IPN", "IPE", "IPD", "IMX", "IMY",
                                                    "IMZ", "IYAW") if f in c3 and m3.any()}
    # attitude agreement between cores ("the leans")
    d1 = log.get("XKF1" if name == "XKF4" else "NKF1")
    if d1 is not None and "C" in d1:
        cs = _split(d1, "C")
        if len(cs) >= 2:
            a, b = cs[min(cs)], cs[sorted(cs)[1]]
            j = np.clip(np.searchsorted(b["t"], a["t"]), 0, len(b["t"]) - 1)
            # Euler roll is meaningless near +-90 deg pitch; roll differences wrap at +-180
            mm = ctx.fly_mask(a["t"]) & (np.abs(a["Pitch"]) < 60) & (np.abs(b["t"][j] - a["t"]) < 0.2)
            dr = np.abs(_wrap180(a["Roll"] - b["Roll"][j]))[mm]
            dpt = np.abs(a["Pitch"] - b["Pitch"][j])[mm]
            if dr.size:
                agree = {"roll_diff_p95_deg": _r(np.percentile(dr, 95), 2), "roll_diff_max_deg": _r(dr.max(), 2),
                         "pitch_diff_p95_deg": _r(np.percentile(dpt, 95), 2), "pitch_diff_max_deg": _r(dpt.max(), 2)}
                out["core_attitude_agreement"] = agree
                worst = max(agree["roll_diff_p95_deg"] or 0, agree["pitch_diff_p95_deg"] or 0)
                if worst > 5:
                    ctx.add("warning", "ekf", f"EKF cores disagree on roll/pitch by {worst:.1f} deg (p95) — wiki: "
                            "should be within a few degrees; typical of accelerometer aliasing ('the leans')",
                            agree, page=P_VIBE)
    if not any(f["area"] == "ekf" and f["severity"] in ("warning", "critical") for f in ctx.findings):
        e0 = per.get(prim, {})
        ctx.add("ok", "ekf", "EKF innovation test ratios stayed below 1 in flight on the primary core",
                {f"{k}_p95": v["p95"] for k, v in e0.items()},
                source=f"libraries/AP_NavEKF3/LogStructure.h ({name} doc)")
    return out


# -- GPS -----------------------------------------------------------------------------------

def _gps(ctx: _Ctx) -> dict:
    g = ctx.log.get("GPS")
    if g is None:
        return {"available": False}
    inst = _split(g, "I") if "I" in g else {0: g}
    if "I" not in g and ctx.log.has("GPS2"):
        inst[1] = ctx.log.get("GPS2")
    gpa = _split(ctx.log.get("GPA"), "I")
    out: dict[int, dict] = {}
    for i, d in inst.items():
        m = ctx.fly_mask(d["t"])
        st = d["Status"][m].astype(int) if "Status" in d else np.zeros(0, int)
        e: dict[str, Any] = {}
        if st.size:
            vals, cnt = np.unique(st, return_counts=True)
            e["fix_pct"] = {_GPS_FIX.get(int(v), str(v)): _r(100 * c / st.size, 1) for v, c in zip(vals, cnt)}
            e["min_fix"] = _GPS_FIX.get(int(st.min()), int(st.min()))
        ns = _col(d, "NSats", "NSat")
        hd = _col(d, "HDop", "HDp")
        if ns is not None:
            e["nsats"] = _stats(ns[m], (5, 50), 1)
        if hd is not None:
            e["hdop"] = _stats(hd[m], (50, 95), 2)
        a = gpa.get(i)
        if a is not None:
            ma = ctx.fly_mask(a["t"])
            for f in ("SAcc", "HAcc", "VAcc", "Delta"):
                if f in a:
                    e[{"SAcc": "speed_acc_m_s", "HAcc": "h_acc_m", "VAcc": "v_acc_m", "Delta": "update_ms"}[f]] = \
                        _stats(a[f][ma], (50, 95), 2)
        if i == 2 and (ctx.prm("GPS_AUTO_SWITCH", 0) or 0) == 2:
            e["label"] = "blended solution (GPS_AUTO_SWITCH=2)"
        out[i] = e
        if not m.any() or not st.size:
            continue
        in_use = "U" not in d or np.mean(d["U"][m]) > 0.5 or i == 0
        if not in_use:
            continue
        lost = float(np.mean(st < 3))
        if lost >= 0.999:
            ctx.add("info", "gps", f"GPS{i} never had a 3D fix in flight (min fix: {e['min_fix']}) — flown without GPS",
                    {"pct_no_3d": 100 * lost}, page=P_DIAG)
            continue
        if lost > 0:
            ctx.add("warning", "gps", f"GPS{i} lost 3D fix for {100 * lost:.1f}% of flight (min fix: {e['min_fix']})",
                    {"pct_no_3d": 100 * lost}, page=P_DIAG)
        if hd is not None and np.mean(hd[m] > 2.0) > 0.05:
            ctx.add("info", "gps", f"GPS{i} HDop >2.0 for {100 * np.mean(hd[m] > 2.0):.0f}% of flight (wiki: <1.5 very "
                    "good, >2.0 could indicate poor positions)", {"hdop_p95": e["hdop"]["p95"]}, page=P_DIAG)
        if ns is not None and np.mean(ns[m] < 12) > 0.05:
            ctx.add("info", "gps", f"GPS{i} had <12 satellites for {100 * np.mean(ns[m] < 12):.0f}% of flight "
                    "(wiki: falling below 12 is bad)", {"nsats_min": e["nsats"]["min"]}, page=P_DIAG)
        if lost == 0 and hd is not None and ns is not None and np.mean(hd[m] > 2.0) <= 0.05 \
                and np.mean(ns[m] < 12) <= 0.05:
            ctx.add("ok", "gps", f"GPS{i}: 3D fix throughout, HDop p95 {e['hdop']['p95']}, min sats "
                    f"{e['nsats']['min']:.0f}", {}, page=P_DIAG)
    return {"per_instance": out}


# -- compass -------------------------------------------------------------------------------

def _compass(ctx: _Ctx) -> dict:
    mag = ctx.log.get("MAG")
    if mag is None:
        return {"available": False}
    inst = _split(mag, "I") if "I" in mag else {0: mag}
    if "I" not in mag:
        for k, n in ((1, "MAG2"), (2, "MAG3")):
            if ctx.log.has(n):
                inst[k] = ctx.log.get(n)
    # interference regressor: battery current if the sensor is live, else throttle
    reg = None
    b0 = _battery0(ctx)
    if b0 is not None and "Curr" in b0 and np.nanpercentile(b0["Curr"], 95) - np.nanpercentile(b0["Curr"], 5) > 3.0:
        reg = ("current_A", b0["t"], b0["Curr"])
    elif (thr := ctx.throttle()) is not None:
        reg = ("throttle", thr[0], thr[1])
    # MAG instance i <-> COMPASS_USE / USE2 / USE3 (priority order); the firmware only checks
    # the primary's field length and the use-for-yaw compasses' consistency (AP_Arming.cpp).
    use = {i: bool(ctx.prm("COMPASS_USE" + ("" if i == 0 else str(i + 1)), 1)) for i in inst}
    healthy: dict[int, float] = {}
    for i, d in inst.items():
        m = ctx.fly_mask(d["t"])
        ok = (np.abs(d["MagX"]) + np.abs(d["MagY"]) + np.abs(d["MagZ"])) > 0
        if "Health" in d:
            ok &= d["Health"] > 0
        healthy[i] = float(np.mean(ok[m])) if m.any() else 0.0
    primary = next((i for i in sorted(inst) if use.get(i) and healthy[i] > 0.5),
                   next((i for i in sorted(inst) if use.get(i)), min(inst)))
    out: dict[str, Any] = {"primary": primary, "per_instance": {}}
    fields: dict[int, tuple[np.ndarray, np.ndarray]] = {}
    for i, d in inst.items():
        m = ctx.fly_mask(d["t"])
        B = np.sqrt(d["MagX"] ** 2 + d["MagY"] ** 2 + d["MagZ"] ** 2)
        e: dict[str, Any] = {"use_for_yaw": use.get(i, True), "field_mG": _stats(B[m], (5, 50, 95), 0)}
        e["unhealthy_or_zero_pct"] = _r(100 * (1 - healthy[i]), 1)
        if healthy[i] < 0.999 and use.get(i, True):
            zero = bool(fs0 := _stats(B[m], (50,), 0)) and fs0["max"] == 0
            what = "unhealthy and read zero field" if zero else "unhealthy"
            ctx.add("warning", "compass", f"compass {i} (enabled for yaw) was {what}"
                    f" for {e['unhealthy_or_zero_pct']}% of flight — failed/disconnected sensor; the EKF falls back to "
                    "the next compass", {"pct": e["unhealthy_or_zero_pct"]}, page=P_DIAG)
        mot = [c for c in ("MOX", "MOY", "MOZ", "MOfsX", "MOfsY", "MOfsZ") if c in d]
        if mot:
            e["motor_compensation_active"] = bool(any(np.any(d[c] != 0) for c in mot))
        inter = _mag_interference(ctx, d["t"], B, m, reg)
        if inter:
            e["interference"] = inter
            pct, r = inter["change_pct"], inter["r"]
            ev = {"compass": i, **inter}
            if i != primary:
                pass
            elif pct is not None and pct > 60 and abs(r or 0) > 0.3:
                ctx.add("warning", "compass", f"compass {i} field changes {pct:.0f}% between idle and high {reg[0]} "
                        f"(r={r:.2f}) — wiki: >60% is really bad magnetic interference", ev, page=P_DIAG)
            elif pct is not None and pct > 30 and abs(r or 0) > 0.3:
                ctx.add("info", "compass", f"compass {i} field changes {pct:.0f}% between idle and high {reg[0]} "
                        f"(r={r:.2f}) — wiki grey zone 30-60%", ev, page=P_DIAG)
            elif pct is not None and pct <= 30:
                ctx.add("ok", "compass", f"primary compass {i} field changes {pct:.0f}% between idle and high "
                        f"{reg[0]} — below the wiki's 30% interference guideline", ev, page=P_DIAG)
        fs = e["field_mG"]
        if i == primary and fs and (fs["p50"] < _MAG_MIN or fs["p50"] > _MAG_MAX):
            ctx.add("warning", "compass", f"primary compass {i} field {fs['p50']:.0f} mG outside arming limits "
                    f"{_MAG_MIN:.0f}-{_MAG_MAX:.0f} mG (bad calibration/interference)", {"field_p50": fs["p50"]},
                    source="libraries/AP_Arming/AP_Arming.cpp (MAGFIELD_MIN/MAX)")
        out["per_instance"][i] = e
        if use.get(i, True) and healthy[i] > 0.5:
            fields[i] = (d["t"], np.column_stack([d["MagX"], d["MagY"], d["MagZ"]]).astype(float))
    unused_noisy = [i for i, e in out["per_instance"].items() if not e["use_for_yaw"]
                    and (e.get("interference") or {}).get("change_pct", 0) and e["interference"]["change_pct"] > 30]
    if unused_noisy:
        out["note"] = f"compass(es) {unused_noisy} are disabled (COMPASS_USEn=0) and show >30% interference — " \
                      "consistent with why they were disabled"
    # multi-compass consistency among use-for-yaw compasses (AP_Compass::consistent limits)
    if len(fields) >= 2:
        pri = primary if primary in fields else min(fields)
        t0, v0 = fields[pri]
        cons = {}
        for i, (ti, vi) in fields.items():
            if i == pri:
                continue
            vi_ = np.column_stack([_interp(ti, vi[:, k], t0) for k in range(3)])
            ok = np.all(np.isfinite(vi_), axis=1) & ctx.fly_mask(t0)
            if ok.sum() < 10:
                continue
            a, b = v0[ok], vi_[ok]
            cosang = np.sum(a * b, 1) / (np.linalg.norm(a, axis=1) * np.linalg.norm(b, axis=1) + 1e-9)
            xyz = np.degrees(np.arccos(np.clip(cosang, -1, 1)))
            na, nb = np.linalg.norm(a[:, :2], axis=1), np.linalg.norm(b[:, :2], axis=1)
            cxy = np.sum(a[:, :2] * b[:, :2], 1) / (na * nb + 1e-9)
            xy = np.degrees(np.arccos(np.clip(cxy, -1, 1)))
            xyl = np.linalg.norm(a[:, :2] - b[:, :2], axis=1)
            c = {"xyz_angle_deg_p95": _r(np.percentile(xyz, 95), 1), "xy_angle_deg_p95": _r(np.percentile(xy, 95), 1),
                 "xy_length_diff_mG_p95": _r(np.percentile(xyl, 95), 0)}
            cons[f"{pri}_vs_{i}"] = c
            if c["xyz_angle_deg_p95"] > _MAG_XYZ_ANG or c["xy_angle_deg_p95"] > _MAG_XY_ANG or \
                    c["xy_length_diff_mG_p95"] > _MAG_XY_LEN:
                ctx.add("warning", "compass", f"compass {i} inconsistent with compass {pri} beyond firmware limits "
                        f"({_MAG_XYZ_ANG:.0f} deg xyz / {_MAG_XY_ANG:.0f} deg xy / {_MAG_XY_LEN:.0f} mG)", c,
                        source="libraries/AP_Compass/AP_Compass.h (consistency limits)")
        out["consistency"] = cons
    return out


def _mag_interference(ctx: _Ctx, t: np.ndarray, B: np.ndarray, fly: np.ndarray,
                      reg: tuple[str, np.ndarray, np.ndarray] | None) -> dict | None:
    """Field-length change from idle (whole log, incl. pre-arm) to high current/throttle in flight.

    The wiki's measure is mag_field vs throttle raised from idle; within a steady hover the
    regressor barely moves, so the baseline must come from the idle/ground samples.
    """
    if reg is None or len(t) < 20:
        return None
    x = _interp(reg[1], reg[2], t)
    ok = np.isfinite(x) & np.isfinite(B)
    if ok.sum() < 20 or not (fly & ok).any():
        return None
    xf = x[fly & ok]
    idle_thr = 0.05 if reg[0] == "throttle" else float(np.percentile(x[ok], 5)) + 1.0
    idle = ok & (x <= idle_thr)
    high = fly & ok & (x >= np.percentile(xf, 75))
    if idle.sum() < 5 or high.sum() < 5:
        return None
    b0, b1 = float(np.median(B[idle])), float(np.median(B[high]))
    r = float(np.corrcoef(x[ok], B[ok])[0, 1]) if np.ptp(x[ok]) > 0 else float("nan")
    return {"regressor": reg[0], "idle_field_mG": _r(b0, 0), "high_field_mG": _r(b1, 0),
            "idle_level": _r(idle_thr, 2), "high_level_p75": _r(np.percentile(xf, 75), 2),
            "change_pct": _r(abs(b1 - b0) / b0 * 100 if b0 > 0 else float("nan"), 1), "r": _r(r, 2)}


def _battery0(ctx: _Ctx) -> Cols | None:
    bat = ctx.log.get("BAT") or ctx.log.get("CURR")
    if bat is None:
        return None
    key = "Inst" if "Inst" in bat else "Instance"
    return _split(bat, key).get(0)


# -- power ---------------------------------------------------------------------------------

def _power(ctx: _Ctx) -> dict:
    out: dict[str, Any] = {}
    bat = ctx.log.get("BAT") or ctx.log.get("CURR")  # CURR/CUR2: pre-3.5 battery messages
    first_takeoff = ctx.fly_ivs[0][0] if ctx.fly_ivs else ctx.t0
    if bat is not None:
        key = "Inst" if "Inst" in bat else "Instance"
        inst = _split(bat, key)
        second = "BAT2" if ctx.log.has("BAT") else "CUR2"
        if key not in bat and ctx.log.has(second):
            inst[1] = ctx.log.get(second)
        cells_max = ctx.prm("MOT_BAT_VOLT_MAX" if not ctx.quadplane else "Q_M_BAT_VOLT_MAX", 0) or 0
        per = {}
        for i, d in inst.items():
            if "Volt" not in d or np.nanmax(d["Volt"]) < 1.0:
                continue
            m = ctx.fly_mask(d["t"])
            v = d["Volt"]
            pre = (d["t"] >= first_takeoff - 10) & (d["t"] < first_takeoff)
            rest = float(np.median(v[pre])) if pre.any() else float(v[: max(1, len(v) // 20)].mean())
            e: dict[str, Any] = {"volt": _stats(v[m], (5, 50), 2), "resting_before_takeoff_v": _r(rest, 2)}
            vmin = float(np.min(v[m])) if m.any() else float("nan")
            e["sag_v"] = _r(rest - vmin, 2)
            if "VoltR" in d:
                e["volt_resting_est_min"] = _r(np.min(d["VoltR"][m]), 2)
            if "Curr" in d:
                e["current_a"] = _stats(d["Curr"][m], (50, 95), 1)
            ct = _col(d, "CurrTot")
            if ct is not None and m.any():
                e["mah_used_total"] = _r(ct[-1], 0)
                e["mah_used_in_flight"] = _r(ct[m][-1] - ct[m][0], 0)
            if "EnrgTot" in d:
                e["wh_used_total"] = _r(d["EnrgTot"][-1], 1)
            if "Res" in d:
                e["resistance_ohm_est"] = _r(d["Res"][-1], 4)
            if "RemPct" in d:
                e["remaining_pct_end"] = _r(d["RemPct"][-1], 0)
            if "H" in d and m.any() and np.any(d["H"][m] == 0):
                ctx.add("warning", "power", f"battery {i} reported unhealthy in flight", {}, page=P_BATT_FS)
            vmax = float(np.nanmax(v))
            cells = round(cells_max / 4.2) if cells_max > 5 and i == 0 else max(1, round(vmax / 4.15))
            e["cells_est"] = int(cells)
            e["min_v_per_cell"] = _r(vmin / cells, 2)
            e["cells_basis"] = ("MOT_BAT_VOLT_MAX/4.2" if cells_max > 5 and i == 0
                                else "max voltage / 4.15 (assumes LiPo)")
            per[i] = e
            if i != 0 or not m.any():
                continue
            thr = ctx.throttle()
            if "Curr" in d and thr is not None:
                th = float(np.nanmedian(thr[1][ctx.fly_mask(thr[0])]))
                cur = float(np.median(d["Curr"][m]))
                if th > (0.1 if ctx.multirotor else 0.2) and cur < 1.0:
                    e["current_sensor_suspect"] = True
                    ctx.add("warning", "power", f"battery current reads {cur:.2f} A (median) while flying at "
                            f"{th:.2f} throttle — current sensor not measuring/calibrated (BATT_AMP_PERVLT / "
                            "BATT_SHUNT); mAh used, remaining % and resistance estimate are unreliable",
                            {"current_median_a": cur, "throttle_median": th})
            low, crt = ctx.prm("BATT_LOW_VOLT", 0) or 0, ctx.prm("BATT_CRT_VOLT", 0) or 0
            src = d["VoltR"] if (ctx.prm("BATT_FS_VOLTSRC", 0) or 0) == 1 and "VoltR" in d else v
            for thr_v, label, sev in ((crt, "BATT_CRT_VOLT", "warning"), (low, "BATT_LOW_VOLT", "warning")):
                if thr_v > 0:
                    below = src[m] < thr_v
                    longest = max((float(d["t"][m][b - 1] - d["t"][m][a]) for a, b in _runs(below)), default=0.0)
                    if longest > 0:
                        ctx.add(sev, "power", f"battery voltage below {label}={thr_v:.2f} V for up to {longest:.1f} s "
                                "in flight (failsafe needs BATT_LOW_TIMER, default 10 s)",
                                {"min_v": float(np.min(src[m])), "threshold": thr_v, "longest_s": longest},
                                page=P_BATT_FS)
                        break
            vbmin = ctx.prm("MOT_BAT_VOLT_MIN", 0) or 0
            if vbmin > 0 and vmin < vbmin:
                ctx.add("info", "power", f"loaded voltage {vmin:.2f} V dipped below MOT_BAT_VOLT_MIN {vbmin:.2f} V "
                        "(wiki: set to 3.3 V/cell for LiPo; thrust compensation stops there)",
                        {"min_v": vmin, "mot_bat_volt_min": vbmin}, page=P_TUNE_SETUP)
            cap = ctx.prm("BATT_CAPACITY", 0) or 0
            if cap > 0 and ct is not None:
                used = float(ct[-1])
                e["capacity_used_pct"] = _r(100 * used / cap, 0)
                if used > 0.8 * cap:
                    ctx.add("info", "power", f"used {used:.0f} of {cap:.0f} mAh ({100 * used / cap:.0f}%) — "
                                             f"wiki suggests "
                            "a low-battery failsafe at ~20% remaining", {"used_mah": used, "capacity": cap},
                            page=P_BATT_FS)
        out["battery"] = per
    pw = ctx.log.get("POWR")
    if pw is None and bat is not None and "Vcc" in bat and np.nanmax(bat["Vcc"]) > 3:
        pw = {"t": bat["t"], "Vcc": bat["Vcc"]}  # pre-3.3: board voltage lived in CURR
    if pw is not None:
        m = ctx.fly_mask(pw["t"])
        e = {"vcc": _stats(pw["Vcc"][m], (5, 50), 3)}
        if e["vcc"]:
            e["vcc_ripple_v"] = _r(e["vcc"]["max"] - e["vcc"]["min"], 3)
        if "VServo" in pw and np.nanmax(pw["VServo"]) > 0.5:
            e["vservo"] = _stats(pw["VServo"][m], (5, 50), 2)
        fl = int(np.bitwise_or.reduce(pw["Flags"][m].astype(int))) if "Flags" in pw and m.any() else 0
        acc = int(pw["AccFlags"][-1]) if "AccFlags" in pw else fl
        e["flags_in_flight"] = _decode_bits(fl, {b.bit_length() - 1: n for b, n in _POWR_FLAGS.items()})
        e["acc_flags"] = _decode_bits(acc, {b.bit_length() - 1: n for b, n in _POWR_FLAGS.items()})
        out["board"] = e
        vbus = ctx.prm("BRD_VBUS_MIN", _VBUS_MIN_DEFAULT) or _VBUS_MIN_DEFAULT
        if e["vcc"] and e["vcc"]["min"] < vbus:
            ctx.add("warning", "power", f"board Vcc dipped to {e['vcc']['min']:.2f} V in flight, below BRD_VBUS_MIN "
                    f"{vbus:.2f} V (prearm range 4.3-5.8 V) — brown-out risk", {"vcc_min": e["vcc"]["min"]},
                    page=P_PREARM)
        elif e.get("vcc_ripple_v") and e["vcc_ripple_v"] > _VCC_RIPPLE:
            ctx.add("info", "power", f"board Vcc varied {e['vcc_ripple_v']:.2f} V in flight (wiki: "
                                     f"0.10-0.15 V is normal; "
                    "more may indicate other devices loading the supply)", {"vcc": e["vcc"]}, page=P_DIAG)
        elif e["vcc"]:
            ctx.add("ok", "power", f"board Vcc steady ({e['vcc']['min']:.2f}-{e['vcc']['max']:.2f} V in flight)",
                    {}, page=P_DIAG)
        oc_all = "Flags" in pw and bool(np.all(pw["Flags"].astype(int) & (8 | 16)))
        if fl & (8 | 16) and oc_all:
            ctx.add("info", "power", "peripheral over-current flag set constantly from boot to end (POWR.Flags) — "
                    "more likely a board-level/idle indication than an in-flight event; check what the (high-power) "
                    "peripheral rail feeds", {"flags": e["flags_in_flight"]},
                    source="MAVLink MAV_POWER_STATUS (POWR.Flags)")
        elif fl & (8 | 16):
            ctx.add("warning", "power", "peripheral over-current flag raised during flight (POWR.Flags)",
                    {"flags_in_flight": e["flags_in_flight"]}, source="MAVLink MAV_POWER_STATUS (POWR.Flags)")
        elif acc & (8 | 16):
            ctx.add("info", "power", "peripheral over-current flag was set at some point (POWR.AccFlags), "
                                     "not in flight",
                    {"acc_flags": e["acc_flags"]}, source="MAVLink MAV_POWER_STATUS (POWR.AccFlags)")
        if fl & 4 and ctx.fly_source != "armed":
            ctx.add("info", "power", "USB reported connected while flying", {}, source="MAVLink MAV_POWER_STATUS")
    mcu = ctx.log.get("MCU")
    if mcu is not None:
        out["mcu"] = {"temp_c": _stats(mcu.get("MTemp", np.zeros(0)), (50,), 1),
                      "volt": _stats(mcu.get("MVolt", np.zeros(0)), (50,), 3)}
    return out


# -- motors / servos -------------------------------------------------------------------------

def _motor_channels(ctx: _Ctx) -> dict[int, int]:
    """motor number (1-based) -> RCOU channel (1-based)."""
    mp = {}
    for k, v in ctx.params.items():
        mm = re.fullmatch(r"SERVO(\d+)_FUNCTION", k)
        if mm and v:
            f = int(v)
            if 33 <= f <= 40:
                mp[f - 32] = int(mm.group(1))
            elif 82 <= f <= 85:
                mp[f - 73] = int(mm.group(1))
    if not mp and ctx.vehicle in ("copter",):
        fc = int(ctx.prm("FRAME_CLASS", 1) or 1)
        mp = {i: i for i in range(1, _N_MOTORS.get(fc, 4) + 1)}
    return mp


def _pos_label(angle: float) -> str:
    a = (angle + 360) % 360
    names = ["front", "front-right", "right", "back-right", "back", "back-left", "left", "front-left"]
    return names[int(((a + 22.5) % 360) // 45)]


def _rcout(ctx: _Ctx) -> Cols | None:
    return ctx.log.get("RCOU") or ctx.log.get("MOT")  # MOT: pre-3.2 Copter motor outputs


def _motors(ctx: _Ctx) -> dict:
    rc = _rcout(ctx)
    if rc is None:
        return {"available": False}
    out: dict[str, Any] = {}
    m_all = ctx.fly_mask(rc["t"])
    chan_cols = [c for c in rc if re.fullmatch(r"C\d+", c)]
    if chan_cols and m_all.any() and all(np.nanmax(rc[c][m_all]) <= 0 for c in chan_cols):
        ctx.outputs_inactive = True
        ctx.add("warning", "motors", "every RCOU output is 0 for the whole flight: the autopilot is not driving "
                "any servo/ESC (logger-only install, outputs disabled, or not in control). Attitude-tracking and "
                "saturation checks are meaningless for this log", {"channels": len(chan_cols)})
        return {"outputs_inactive": True}
    if not ctx.multirotor:
        return _servos(ctx, rc)
    q = "Q_M_" if ctx.quadplane else "MOT_"
    chans = _motor_channels(ctx)
    pmin, pmax = ctx.prm(q + "PWM_MIN", 0) or 0, ctx.prm(q + "PWM_MAX", 0) or 0
    if not (pmin and pmax):
        thr_ch = int(ctx.prm("RCMAP_THROTTLE", 3) or 3)
        pmin, pmax = ctx.prm(f"RC{thr_ch}_MIN", 1000) or 1000, ctx.prm(f"RC{thr_ch}_MAX", 2000) or 2000
    rng = max(pmax - pmin, 1.0)
    smax = ctx.prm(q + "SPIN_MAX", 0.95) or 0.95
    smin = ctx.prm(q + "SPIN_MIN", 0.15) or 0.15
    pwm_top, pwm_bot = pmin + smax * rng, pmin + smin * rng
    m = ctx.fly_mask(rc["t"])
    fc = int(ctx.prm(q[:-2] + "FRAME_CLASS" if ctx.quadplane else "FRAME_CLASS", 1) or 1)
    ft = int(ctx.prm(q[:-2] + "FRAME_TYPE" if ctx.quadplane else "FRAME_TYPE", 1) or 1)
    geom = _FRAMES.get((fc, ft))
    out.update({"pwm_min": pmin, "pwm_max": pmax, "spin_min": smin, "spin_max": smax,
                "pwm_at_spin_max": _r(pwm_top, 0), "motor_channels": chans})
    per, means = {}, {}
    # steady segments for imbalance: level-ish attitude demand
    steady = m.copy()
    att = ctx.log.get("ATT")
    if att is not None and "DesRoll" in att:
        dr = _interp(att["t"], np.abs(att["DesRoll"]), rc["t"])
        dp = _interp(att["t"], np.abs(att["DesPitch"]), rc["t"])
        ar = _interp(att["t"], np.abs(att["Roll"]), rc["t"])
        ap = _interp(att["t"], np.abs(att["Pitch"]), rc["t"])
        s2 = m & (dr < 5) & (dp < 5) & (ar < 10) & (ap < 10)
        if s2.sum() > 30:
            steady = s2
    for mot, ch in sorted(chans.items()):
        c = f"C{ch}"
        if c not in rc:
            continue
        x = rc[c]
        xf = x[m]
        if not xf.size:
            continue
        e = {"channel": ch, "pwm": _stats(xf, (5, 50, 95), 0),
             "pct_at_spin_max": _r(100 * np.mean(xf >= pwm_top - 0.005 * rng), 1),
             "pct_at_spin_min": _r(100 * np.mean(xf <= pwm_bot + 0.005 * rng), 1)}
        if geom and mot <= len(geom):
            ang, yaw = geom[mot - 1]
            e.update({"position": _pos_label(ang), "angle_deg": ang, "spin": "CCW" if yaw > 0 else "CW"})
        per[mot] = e
        means[mot] = float(np.mean(x[steady]))
    out["per_motor"] = per
    if not per:
        return out
    sat = {k: v["pct_at_spin_max"] for k, v in per.items() if (v["pct_at_spin_max"] or 0) > 1}
    if sat:
        worst = max(sat.values())
        ctx.add("warning" if worst > 5 else "info", "motors",
                f"motor(s) {sorted(sat)} at MOT_SPIN_MAX output for up to {worst:.1f}% of flight — saturation; "
                "wiki: if seen in hover/relaxed flight, fix thrust-to-weight in hardware",
                {"pct_at_max": {str(k): v for k, v in sat.items()}}, page=P_YAW_IMB)
    # imbalance
    if geom and len(means) == len(geom) and len(means) >= 4:
        mots = sorted(means)
        dev = np.array([means[k] for k in mots])
        dev = (dev - dev.mean()) / rng * 100.0
        ang = np.radians([geom[k - 1][0] for k in mots])
        rollf, pitchf = np.cos(ang + np.pi / 2), np.cos(ang)
        yawf = np.array([geom[k - 1][1] for k in mots], float)
        left, right = rollf > 0.1, rollf < -0.1
        front, back = pitchf > 0.1, pitchf < -0.1
        grp = {"left_minus_right_pct": _r(dev[left].mean() - dev[right].mean(), 2)
               if left.any() and right.any() else None,
               "front_minus_back_pct": _r(dev[front].mean() - dev[back].mean(), 2)
               if front.any() and back.any() else None,
               "ccw_minus_cw_pct": _r(dev[yawf > 0].mean() - dev[yawf < 0].mean(), 2)}
        imb = {"deviation_from_mean_pct": {str(k): _r(v, 2) for k, v in zip(mots, dev)}, **grp,
               "samples": int(steady.sum()), "units": "% of PWM range, steady level flight"}
        resid = np.zeros(len(mots))
        if len(mots) > 4:  # a quad's 4 outputs are fully explained by roll/pitch/yaw + mean
            A = np.column_stack([rollf, pitchf, yawf])
            coef, *_ = np.linalg.lstsq(A, dev, rcond=None)
            resid = dev - A @ coef
            imb["unexplained_per_motor_pct"] = {str(k): _r(v, 2) for k, v in zip(mots, resid)}
        out["imbalance"] = imb
        y = grp["ccw_minus_cw_pct"] or 0
        if abs(y) >= 5:
            ctx.add("warning" if abs(y) >= 10 else "info", "motors",
                    f"{'CCW' if y > 0 else 'CW'} motors average {abs(y):.1f}% of range above the "
                    f"{'CW' if y > 0 else 'CCW'} motors — persistent yaw correction; wiki: most commonly motors not "
                    "vertical (twisted arms/mounts), otherwise mismatched motors/props", {"ccw_minus_cw_pct": y},
                    page=P_YAW_IMB)
        for keyn, a, b in (("left_minus_right_pct", "left", "right"), ("front_minus_back_pct", "front", "back")):
            v = grp[keyn]
            if v is not None and abs(v) >= 5:
                hi_side = a if v > 0 else b
                ctx.add("warning" if abs(v) >= 10 else "info", "motors",
                        f"{hi_side} motors work {abs(v):.1f}% of range harder than the {b if v > 0 else a} motors in "
                        f"level flight — CG offset toward the {hi_side} or weaker {hi_side}-side propulsion",
                        {keyn: v})
        ru = [(k, v) for k, v in zip(mots, resid) if abs(v) >= 5]
        for k, v in ru:
            ctx.add("info", "motors", f"motor {k} runs {v:+.1f}% of range away from what frame balance explains "
                    "— check that motor/ESC/prop individually", {"motor": k, "resid_pct": v})
        balanced = all(abs(grp[k] or 0) < 5 for k in ("left_minus_right_pct", "front_minus_back_pct"))
        if abs(y) < 5 and balanced and not ru:
            ctx.add("ok", "motors", "motor outputs balanced in level flight (all group differences <5% of range)",
                    {k: v for k, v in grp.items() if v is not None})
    # yaw I term vs firmware yaw-imbalance threshold
    pidy = ctx.log.get("PIDY")
    imax = ctx.prm("Q_A_RAT_YAW_IMAX" if ctx.quadplane else "ATC_RAT_YAW_IMAX")
    if pidy is not None and "I" in pidy and imax:
        mm = ctx.fly_mask(pidy["t"])
        frac = np.abs(pidy["I"][mm]) / imax
        if frac.size:
            out["yaw_I_over_IMAX"] = {"p50": _r(np.median(frac), 2), "p95": _r(np.percentile(frac, 95), 2),
                                      "pct_over_75": _r(100 * np.mean(frac > _YAW_IMB_FRAC), 1)}
            if np.mean(frac > _YAW_IMB_FRAC) > 0.02:
                ctx.add("warning", "motors", f"yaw rate I-term above 75% of ATC_RAT_YAW_IMAX for "
                        f"{100 * np.mean(frac > _YAW_IMB_FRAC):.0f}% of flight — firmware's 'Yaw Imbalance' threshold",
                        out["yaw_I_over_IMAX"], source="ArduCopter/crash_check.cpp (YAW_IMBALANCE_IMAX_THRESHOLD)")
    # hover throttle
    ct = ctx.log.get("QTUN" if ctx.quadplane else "CTUN")
    if ct is not None and "ThH" in ct:
        mm = ctx.fly_mask(ct["t"])
        thh = ct["ThH"][mm] if mm.any() else ct["ThH"]
        hov: dict[str, Any] = {"learned_ThH_end": _r(thh[-1], 3) if thh.size else None,
                               "param": ctx.prm(q + "THST_HOVER")}
        if "ThO" in ct and "CRt" in ct:
            s = mm & (np.abs(ct["CRt"]) < 0.3)
            if s.sum() > 10:
                hov["measured_ThO_hover"] = _r(np.median(ct["ThO"][s]), 3)
        out["hover_throttle"] = hov
        h = hov.get("measured_ThO_hover") or hov["learned_ThH_end"]
        if h:
            if h > 0.95 * _HOVER_MAX:
                ctx.add("warning", "motors", f"hover throttle {h:.2f} near the firmware maximum {_HOVER_MAX} — "
                        "underpowered, little headroom for control", hov,
                        source="libraries/AP_Motors/AP_MotorsMulticopter.h (THST_HOVER_MAX)")
            elif h < 1.2 * _HOVER_MIN:
                ctx.add("info", "motors", f"hover throttle {h:.2f} near the firmware minimum {_HOVER_MIN} — very "
                        "overpowered; wiki notes very low hover throttle can cause fast motor oscillation in AltHold",
                        hov, page=P_INIT_TUNE)
    motb = ctx.log.get("MOTB")
    if motb is not None:
        mm = ctx.fly_mask(motb["t"])
        if "ThLimit" in motb and mm.any() and np.min(motb["ThLimit"][mm]) < 0.99:
            out["battery_current_throttle_limit_min"] = _r(np.min(motb["ThLimit"][mm]), 2)
    esc = ctx.log.get("ESC")
    if esc is not None:
        es = {}
        for i, d in _split(esc, "Instance").items():
            mm = ctx.fly_mask(d["t"])
            es[i] = {"rpm": _stats(d["RPM"][mm], (50,), 0) if "RPM" in d else None,
                     "temp_c_max": _r(np.max(d["Temp"][mm]), 1) if "Temp" in d and mm.any() else None,
                     "err_pct_max": _r(np.max(d["Err"][mm]), 1) if "Err" in d and mm.any() else None}
        out["esc_telemetry"] = es
    return out


def _servos(ctx: _Ctx, rc: Cols) -> dict:
    m = ctx.fly_mask(rc["t"])
    per = {}
    for k, v in ctx.params.items():
        mm = re.fullmatch(r"SERVO(\d+)_FUNCTION", k)
        if not mm or int(v or 0) not in _SERVO_FUNC:
            continue
        ch = int(mm.group(1))
        c = f"C{ch}"
        if c not in rc or not m.any():
            continue
        lo, hi = ctx.prm(f"SERVO{ch}_MIN", 1100) or 1100, ctx.prm(f"SERVO{ch}_MAX", 1900) or 1900
        x = rc[c][m]
        tol = 0.01 * (hi - lo)
        e = {"function": _SERVO_FUNC[int(v)], "pwm": _stats(x, (5, 50, 95), 0),
             "pct_at_max": _r(100 * np.mean(x >= hi - tol), 1), "pct_at_min": _r(100 * np.mean(x <= lo + tol), 1)}
        per[ch] = e
        if _SERVO_FUNC[int(v)] not in ("throttle", "throttle_left", "throttle_right") and \
                (e["pct_at_max"] or 0) + (e["pct_at_min"] or 0) > 5:
            ctx.add("warning", "motors", f"SERVO{ch} ({e['function']}) at its travel limit "
                    f"{(e['pct_at_max'] or 0) + (e['pct_at_min'] or 0):.0f}% of flight — control surface saturating",
                    {"pct_at_max": e["pct_at_max"], "pct_at_min": e["pct_at_min"]})
    return {"servos": per}


# -- control tracking -----------------------------------------------------------------------

def _control(ctx: _Ctx) -> dict:
    out: dict[str, Any] = {}
    if ctx.outputs_inactive:
        out["note"] = ("autopilot outputs inactive (RCOU all 0): desired-vs-actual differences are not "
                       "a tuning signal")
    elif ctx.grounded:
        out["note"] = ("no evidence of actual flight: desired-vs-actual differences are stick demand on a "
                       "grounded vehicle")
    att = ctx.log.get("ATT")
    if att is not None and "DesRoll" in att:
        m = ctx.fly_mask(att["t"])
        t = att["t"]
        axes = [("roll", "DesRoll", "Roll"), ("pitch", "DesPitch", "Pitch")] if ctx.airborne else []
        if ctx.vehicle in ("copter", "heli", "rover", "sub"):
            axes.append(("yaw", "DesYaw", "Yaw"))
        at: dict[str, Any] = {}
        incidents: list[tuple] = []
        for ax, dcol, acol in axes:
            if dcol not in att or not m.any():
                continue
            err = att[dcol] - att[acol]
            if ax != "pitch":  # roll and yaw wrap at +-180 (aerobatic planes roll through it)
                err = _wrap180(err)
            ef = err[m]
            at[ax] = {"rms_deg": _r(np.sqrt(np.mean(ef ** 2)), 2),
                      "p95_abs_deg": _r(np.percentile(np.abs(ef), 95), 2),
                      "max_abs_deg": _r(np.max(np.abs(ef)), 1)}
            if ax == "yaw":
                continue
            events = []
            for a, b in _runs(m & (np.abs(err) > _CRASH_ANGLE)):
                dur = float(t[b - 1] - t[a])
                if dur >= 0.5:
                    events.append({"t_s": _r(t[a], 1), "dur_s": _r(dur, 1),
                                   "max_err_deg": _r(np.max(np.abs(err[a:b])), 0)})
            at[ax]["divergence_events_gt30deg"] = events[:10]
            at[ax]["divergence_events_total"] = len(events)
            osc = _attitude_oscillations(t, err, m)
            at[ax]["oscillation_events"] = osc[:10]
            incidents += [(e["t_s"], e["t_s"] + e["dur_s"], ax, "divergence", e["max_err_deg"]) for e in events]
            incidents += [(e["t_s"], e["t_s"] + e["dur_s"], ax, "oscillation", e["max_err_deg"]) for e in osc]
        if ctx.untimed:
            out["note"] = "log has no timestamps: durations and incidents are not evaluated"
        elif not ctx.outputs_inactive:
            _report_incidents(ctx, sorted(incidents))
        out["attitude_tracking"] = at
        rp = [a for a in at if a != "yaw"]
        if rp and not any(at[a].get("divergence_events_gt30deg") or at[a].get("oscillation_events") for a in rp):
            worst = max(at[a]["p95_abs_deg"] or 0 for a in rp)
            out["attitude_tracking_summary"] = (f"roll/pitch error p95 {worst:.1f} deg, "
                                                "no >30 deg divergence or oscillation")
    rate = ctx.log.get("RATE")
    if rate is not None and len(rate["t"]) > 50:
        m = ctx.fly_mask(rate["t"])
        dt = np.diff(rate["t"])
        fs = 1.0 / float(np.median(dt[dt > 0])) if dt.size else 0
        rt: dict[str, Any] = {"log_rate_hz": _r(fs, 1)}
        for ax, dcol, acol in (("roll", "RDes", "R"), ("pitch", "PDes", "P"), ("yaw", "YDes", "Y")):
            if dcol not in rate or not m.any():
                continue
            err = (rate[dcol] - rate[acol])
            e = {"rms_err_dps": _r(np.sqrt(np.mean(err[m] ** 2)), 2)}
            osc = _oscillation(rate["t"], err, m, fs)
            if osc:
                e["error_spectrum"] = osc
                if (osc["peak_power_fraction"] or 0) > 0.3 and (osc["band_rms_dps"] or 0) > 5 and ax != "yaw":
                    ctx.add("info", "control", f"{ax} rate error concentrated at {osc['peak_hz']} Hz "
                            f"({100 * osc['peak_power_fraction']:.0f}% of error power, "
                            f"{osc['band_rms_dps']} deg/s rms) "
                            "— possible oscillation", {"axis": ax, **osc})
            rt[ax] = e
        if fs < 50:
            rt["note"] = (f"RATE logged at {fs:.0f} Hz: oscillations above {fs / 2:.0f} Hz are invisible; "
                          f"set LOG_BITMASK "
                          "bit 0 (Fast Attitude) for loop-rate attitude logging")
        out["rate_tracking"] = rt
    pids: dict[str, Any] = {}
    smax_name = {"plane": {"roll": "RLL_RATE_SMAX", "pitch": "PTCH_RATE_SMAX"}}.get(
        ctx.vehicle, {"roll": "ATC_RAT_RLL_SMAX", "pitch": "ATC_RAT_PIT_SMAX", "yaw": "ATC_RAT_YAW_SMAX"})
    for n, ax in (("PIDR", "roll"), ("PIDP", "pitch"), ("PIDY", "yaw")):
        d = ctx.log.get(n)
        if d is None:
            continue
        m = ctx.fly_mask(d["t"])
        e: dict[str, Any] = {}
        # Dmod stays 0 on controllers that are not running (e.g. Plane yaw rate loop disabled)
        if "Dmod" in d and m.any() and np.nanmax(d["Dmod"][m]) > 0 and not ctx.outputs_inactive:
            dm = d["Dmod"][m]
            frac = float(np.mean(dm < 0.9))
            e["dmod_min"] = _r(dm.min(), 2)
            e["pct_dmod_below_0_9"] = _r(100 * frac, 1)
            if frac > 0.02:
                ctx.add("warning" if frac > 0.10 and not ctx.grounded else "info", "control",
                        f"{ax} slew-rate limiter lowered gains (Dmod<0.9) for {100 * frac:.0f}% of flight — wiki: "
                        f"ideal tune shows this only very occasionally; check PIDx.SRate vs "
                        f"{smax_name.get(ax, 'SMAX')} "
                        "and the gains (limit cycling/oscillation)", {"axis": ax, "dmod_min": float(dm.min()),
                                                                    "pct_below_0_9": 100 * frac},
                        page=P_LIMIT_CYCLE)
        if "Flags" in d and m.any():
            e["pct_output_limited"] = _r(100 * np.mean(d["Flags"][m].astype(int) & 1 > 0), 1)
        if "SRate" in d and m.any():
            e["slew_rate_p95"] = _r(np.percentile(d["SRate"][m], 95), 1)
            e["smax_param"] = {smax_name.get(ax, "SMAX"): ctx.prm(smax_name.get(ax, ""))}
        if e:
            pids[ax] = e
    if pids:
        out["pid"] = pids
    return out


def _motor_at(ctx: _Ctx, t: float, dur: float) -> str:
    rc = _rcout(ctx)
    if rc is None or not ctx.multirotor:
        return ""
    chans = _motor_channels(ctx)
    w = (rc["t"] >= t) & (rc["t"] <= t + max(dur, 0.5))
    if not w.any():
        return ""
    vals = {mot: float(np.mean(rc[f"C{ch}"][w])) for mot, ch in chans.items() if f"C{ch}" in rc}
    if not vals:
        return ""
    hi = max(vals, key=vals.get)
    lo = min(vals, key=vals.get)
    return f"; during it motor {hi} averaged {vals[hi]:.0f} us and motor {lo} {vals[lo]:.0f} us"


def _report_incidents(ctx: _Ctx, events: list[tuple]) -> None:
    """One finding per incident: events on any axis within 10 s of each other are one episode
    (after control is lost every later excursion is a consequence, not a new finding)."""
    clusters: list[list[tuple]] = []
    for ev in events:
        if clusters and ev[0] - max(e[1] for e in clusters[-1]) <= 10:
            clusters[-1].append(ev)
        else:
            clusters.append([ev])
    for c in clusters[:3]:
        t0, t1 = c[0][0], max(e[1] for e in c)
        mx = max(e[4] or 0 for e in c)
        kinds = sorted({e[3] for e in c})
        axes = sorted({e[2] for e in c})
        lost = "divergence" in kinds or mx >= 45
        mode = _mode_at(ctx, t0)
        if lost:
            copter = ctx.vehicle in ("copter", "heli")
            sev = "critical" if copter and not ctx.grounded else "info"
            label = "loss of attitude control" if copter else "large attitude-tracking excursion"
            what = (f"{label} t={t0:.1f}-{t1:.1f} s ({'/'.join(axes)}; {' + '.join(kinds)}; error up "
                    f"to {mx:.0f} deg; mode {mode}) — wiki: a mechanical failure shows as sudden divergence of "
                    "desired vs actual, an unstable tune as growing oscillation")
        else:
            sev = "info" if ctx.grounded or not ctx.multirotor else "warning"
            what = (f"attitude oscillation t={t0:.1f}-{t1:.1f} s ({'/'.join(axes)}; error up to {mx:.0f} deg; mode "
                    f"{mode}) — over-aggressive/unstable tune or a failing actuator")
        ctx.add(sev, "control", what + _motor_at(ctx, t0, min(2.0, t1 - t0)),
                {"t_start_s": t0, "t_end_s": t1, "axes": axes, "kinds": kinds, "max_err_deg": mx,
                 "events": len(c), "mode": mode}, page=P_DIAG)
    if len(clusters) > 3:
        ctx.add("info", "control", f"{len(clusters) - 3} further attitude incident(s) not itemised",
                {"incidents_total": len(clusters)})


def _attitude_oscillations(t: np.ndarray, err: np.ndarray, m: np.ndarray,
                           win: float = 1.5, rms_thr: float = 20.0) -> list[dict]:
    """Windows where the attitude error both is large (RMS > 20 deg) and keeps changing sign.

    A growing oscillation (classic post-AutoTune crash) never exceeds 30 deg *continuously*, so
    the steady-divergence test misses it; zero crossings separate it from a constant offset.
    """
    if t.size < 20:
        return []
    step = win / 4
    hits = []
    for a in np.arange(t[0], t[-1] - win, step):
        i0, i1 = np.searchsorted(t, [a, a + win])
        e = err[i0:i1]
        if e.size < 8 or not m[i0:i1].all():
            continue
        zc = int(np.sum(np.diff(np.sign(e[np.abs(e) > 2.0])) != 0))
        if np.sqrt(np.mean(e ** 2)) > rms_thr and zc >= 2:
            hits.append((a, a + win, float(np.max(np.abs(e))), (a + win - a) * 2 / max(zc, 1)))
    events: list[dict] = []
    for a, b, mx, per in hits:
        if events and a <= events[-1]["_end"]:
            ev = events[-1]
            ev["_end"], ev["max_err_deg"] = b, max(ev["max_err_deg"], mx)
            ev["_per"].append(per)
        else:
            events.append({"t_s": a, "_end": b, "max_err_deg": mx, "_per": [per]})
    return [{"t_s": _r(e["t_s"], 1), "dur_s": _r(e["_end"] - e["t_s"], 1), "max_err_deg": _r(e["max_err_deg"], 0),
             "period_s": _r(float(np.median(e["_per"])), 2)} for e in events]


def _mode_at(ctx: _Ctx, t: float) -> str | None:
    md = ctx.log.get("MODE")
    num = _col(md, "ModeNum", "Mode")
    if md is None or num is None:
        return None
    i = int(np.searchsorted(md["t"], t, side="right")) - 1
    if i < 0:
        return None
    v = num[i]
    return ctx.mode_name(v if isinstance(v, str) else int(v))


def _oscillation(t: np.ndarray, x: np.ndarray, m: np.ndarray, fs: float) -> dict | None:
    from scipy.signal import welch
    if fs <= 2:
        return None
    dt = np.diff(t)
    breaks = np.flatnonzero((dt > 3.0 / fs) | (dt <= 0)) + 1
    acc, n, f = None, 0, None
    for seg in np.split(np.arange(t.size), breaks):
        seg = seg[m[seg]]
        if seg.size < 64:
            continue
        tu = np.arange(t[seg[0]], t[seg[-1]], 1.0 / fs)
        xu = np.interp(tu, t[seg], x[seg])
        f, p = welch(xu - xu.mean(), fs=fs, nperseg=min(256, xu.size))
        acc = p * xu.size if acc is None or acc.shape != p.shape else acc + p * xu.size
        n += xu.size
    if acc is None or f is None:
        return None
    p = acc / n
    band = (f >= 1.0) & (f <= fs * 0.45)
    if band.sum() < 4:
        return None
    pb = p[band]
    i = int(np.argmax(pb))
    near = pb[max(0, i - 1):i + 2].sum()
    df = f[1] - f[0]
    return {"peak_hz": _r(f[band][i], 2), "peak_power_fraction": _r(near / pb.sum(), 2),
            "band_rms_dps": _r(math.sqrt(pb.sum() * df), 2)}


# -- performance / logging ----------------------------------------------------------------------

def _performance(ctx: _Ctx) -> dict:
    out: dict[str, Any] = {}
    pm = ctx.log.get("PM")
    if pm is not None:
        nl, nlon = _col(pm, "NL", "NLoop"), _col(pm, "NLon")
        e: dict[str, Any] = {}
        if nl is not None and nlon is not None and np.sum(nl) > 0:
            e["long_loop_pct"] = _r(100 * np.sum(nlon) / np.sum(nl), 2)
        if "Load" in pm:
            e["load_pct"] = _stats(pm["Load"] / 10.0, (50, 95), 1)
        if "MaxT" in pm:
            e["max_loop_time_us"] = _r(np.max(pm["MaxT"]), 0)
        if "LR" in pm:
            e["loop_rate_hz"] = _stats(pm["LR"], (50,), 0)
            e["sched_loop_rate"] = ctx.prm("SCHED_LOOP_RATE")
        if "Mem" in pm:
            e["free_mem_min_b"] = _r(np.min(pm["Mem"]), 0)
        ie = _col(pm, "IntE", "InE", "IntErr")
        if ie is not None:
            mask = int(np.bitwise_or.reduce(ie.astype(np.int64)))
            names = [n for b, n in enumerate(_INTERNAL_ERRORS) if mask & (1 << b)]
            e["internal_errors"] = names
            if names:
                ctx.add("critical" if "watchdog_reset" in names or "main_loop_stuck" in names else "warning",
                        "performance", f"internal errors reported: {names}", {"mask": mask},
                        source="libraries/AP_InternalError/AP_InternalError.h")
        out["pm"] = e
        load95 = (e.get("load_pct") or {}).get("p95")
        if load95 is not None and load95 > 60:
            ctx.add("info", "performance", f"CPU load p95 {load95:.0f}% (wiki FFT setup: PM.Load ideally below 60%)",
                    {"load_p95": load95, "long_loop_pct": e.get("long_loop_pct")},
                    page="common-imu-fft-advanced-setup")
        if (e.get("long_loop_pct") or 0) > 5:
            ctx.add("info", "performance", f"{e['long_loop_pct']:.1f}% of scheduler loops overran",
                    {"long_loop_pct": e["long_loop_pct"]})
    dsf = ctx.log.get("DSF")
    drop = None
    if dsf is not None and "Dp" in dsf:
        dp = dsf["Dp"].astype(float)
        drop = float(np.sum(np.clip(np.diff(dp), 0, None))) + (float(dp[0]) if dp.size else 0)
    elif pm is not None and "LogDrop" in pm:
        drop = float(np.max(pm["LogDrop"]))
    if drop is not None:
        out["log_dropped_writes"] = _r(drop, 0)
        total = max(1, sum(ctx.log.counts.values()))
        out["log_dropped_pct"] = _r(100 * drop / total, 3)
        if drop > 100 or drop / total > 0.001:
            ctx.add("warning" if drop / total > 0.01 else "info", "performance",
                    f"logger rejected {drop:.0f} writes ({100 * drop / total:.2f}% of logged messages) — "
                    f"gaps possible; "
                    "slower SD card or too much logging", {"dropped": drop, "pct": 100 * drop / total},
                    source="libraries/AP_Logger/LogStructure.h (DSF.Dp)")
    return out


# -- RC --------------------------------------------------------------------------------------

def _rc(ctx: _Ctx) -> dict:
    out: dict[str, Any] = {}
    rcin = ctx.log.get("RCIN")
    if rcin is not None:
        ch = int(ctx.prm("RCMAP_THROTTLE", 3) or 3)
        c = rcin.get(f"C{ch}")
        m = ctx.fly_mask(rcin["t"])
        if c is not None and m.any():
            fs_en = ctx.prm("FS_THR_ENABLE", ctx.prm("THR_FAILSAFE", 0)) or 0
            fs_v = ctx.prm("FS_THR_VALUE", ctx.prm("THR_FS_VALUE", 975)) or 975
            e = {"channel": ch, "pwm": _stats(c[m], (5, 50), 0), "fs_enabled": bool(fs_en), "fs_value": fs_v,
                 "pct_below_fs_value": _r(100 * np.mean(c[m] < fs_v), 2),
                 "pct_zero": _r(100 * np.mean(c[m] == 0), 2)}
            out["throttle_input"] = e
            if e["pct_below_fs_value"]:
                ctx.add("warning", "rc", f"RC throttle input below the failsafe value ({fs_v:.0f}) for "
                        f"{e['pct_below_fs_value']}% of flight — radio failsafe condition", e,
                        page="radio-failsafe")
    rs = ctx.log.get("RSSI")
    if rs is not None:
        m = ctx.fly_mask(rs["t"])
        e = {"rssi": _stats(rs["RXRSSI"][m], (5, 50), 2) if "RXRSSI" in rs else None}
        if "RXLQ" in rs and np.nanmax(rs["RXLQ"]) > 0:
            e["link_quality_pct"] = _stats(rs["RXLQ"][m], (5, 50), 0)
        out["link"] = e
    return out


# --------------------------------------------------------------------------------------
# Plots
# --------------------------------------------------------------------------------------

def _plots(ctx: _Ctx, report: dict, plots_dir: str) -> list[str]:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    d = Path(plots_dir)
    d.mkdir(parents=True, exist_ok=True)
    stem = Path(ctx.log.path).stem
    files: list[str] = []

    def shade(ax: Any) -> None:
        for a, b in ctx.fly_ivs:
            ax.axvspan(a, b, color="0.92", zorder=0)

    def save(fig: Any, name: str) -> None:
        p = d / f"{stem}_{name}.png"
        fig.tight_layout()
        fig.savefig(p, dpi=110)
        plt.close(fig)
        files.append(str(p))

    v = ctx.log.get("VIBE")
    if v is not None:
        groups = _split(v, "IMU") if "IMU" in v else {0: v}
        fig, axs = plt.subplots(len(groups), 1, figsize=(10, 2.6 * len(groups)), sharex=True, squeeze=False)
        for ax, (i, g) in zip(axs[:, 0], sorted(groups.items())):
            shade(ax)
            for c in ("VibeX", "VibeY", "VibeZ"):
                ax.plot(g["t"], g[c], lw=0.7, label=c)
            ax.axhline(_VIBE_OK, color="orange", ls="--", lw=0.8)
            ax.axhline(_VIBE_BAD, color="red", ls="--", lw=0.8)
            ax.set_ylabel(f"IMU{i} m/s/s")
            clip = _col(g, "Clip", "Clip0")
            if clip is not None:
                ax2 = ax.twinx()
                ax2.plot(g["t"], clip, color="k", lw=0.8, label="Clip")
                ax2.set_ylim(0, max(1.0, float(np.nanmax(clip)) * 1.1))
                ax2.set_ylabel("clip count")
            ax.legend(loc="upper left", fontsize=7)
        axs[-1, 0].set_xlabel("time since boot (s)")
        save(fig, "vibration")

    att = ctx.log.get("ATT")
    if att is not None:
        fig, axs = plt.subplots(3, 1, figsize=(10, 7), sharex=True)
        for ax, (dc, ac) in zip(axs, (("DesRoll", "Roll"), ("DesPitch", "Pitch"), ("DesYaw", "Yaw"))):
            shade(ax)
            ax.plot(att["t"], att[dc], lw=0.8, label=dc)
            ax.plot(att["t"], att[ac], lw=0.8, label=ac)
            ax.set_ylabel("deg")
            ax.legend(loc="upper left", fontsize=7)
        axs[-1].set_xlabel("time since boot (s)")
        save(fig, "attitude")

    rc = _rcout(ctx)
    if rc is not None:
        chans = _motor_channels(ctx) if ctx.multirotor else {}
        fig, ax = plt.subplots(figsize=(10, 3.5))
        shade(ax)
        if chans:
            for mot, ch in sorted(chans.items()):
                if f"C{ch}" in rc:
                    ax.plot(rc["t"], rc[f"C{ch}"], lw=0.6, label=f"M{mot} (C{ch})")
        else:
            for ch in range(1, 9):
                if f"C{ch}" in rc and np.nanmax(rc[f"C{ch}"]) > 0:
                    ax.plot(rc["t"], rc[f"C{ch}"], lw=0.6, label=f"C{ch}")
        ax.set_ylabel("PWM (us)")
        ax.set_xlabel("time since boot (s)")
        ax.legend(loc="upper left", fontsize=7, ncol=4)
        save(fig, "motors")

    b0 = _battery0(ctx)
    if b0 is not None and "Volt" in b0:
        fig, ax = plt.subplots(figsize=(10, 3.5))
        shade(ax)
        ax.plot(b0["t"], b0["Volt"], lw=0.8, label="Volt")
        if "VoltR" in b0:
            ax.plot(b0["t"], b0["VoltR"], lw=0.8, label="VoltR (resting est.)")
        ax.set_ylabel("V")
        ax.legend(loc="lower left", fontsize=7)
        if "Curr" in b0:
            ax2 = ax.twinx()
            ax2.plot(b0["t"], b0["Curr"], color="tab:red", lw=0.6, label="Curr")
            ax2.set_ylabel("A")
        ax.set_xlabel("time since boot (s)")
        save(fig, "battery")

    spectra = report.get("imu_noise", {}).get("_spectra")
    if spectra:
        fig, ax = plt.subplots(figsize=(10, 4))
        for (sensor, stage, imu), s in sorted(spectra.items()):
            if sensor != "gyro":
                continue
            ax.plot(s["f"], 10 * np.log10(np.maximum(s["psd"][0] + s["psd"][1], 1e-12)), lw=0.8,
                    label=f"gyro{imu} {stage}-filter (roll+pitch)")
        for n in report["imu_noise"].get("notches", []):
            if n.get("enabled") and n.get("freq_hz"):
                ax.axvline(n["freq_hz"], color="k", ls=":", lw=0.8)
        ax.set_xlabel("Hz")
        ax.set_ylabel("PSD dB (deg/s)^2/Hz")
        ax.legend(fontsize=7)
        save(fig, "gyro_fft")
    return files


# --------------------------------------------------------------------------------------
# Entry points
# --------------------------------------------------------------------------------------

_SECTIONS: list[tuple[str, Callable[[_Ctx], dict]]] = [
    ("identity", _identity), ("errors_events", _errors_events), ("vibration", _vibration),
    ("imu_noise", _imu_noise), ("ekf", _ekf), ("gps", _gps), ("compass", _compass), ("power", _power),
    ("motors", _motors), ("control", _control), ("performance", _performance), ("rc", _rc),
]


def _jsonable(o: Any) -> Any:
    if isinstance(o, dict):
        return {str(k): _jsonable(v) for k, v in o.items() if not str(k).startswith("_")}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    if isinstance(o, np.ndarray):
        return [_jsonable(v) for v in o.tolist()]
    if isinstance(o, (np.floating, float)):
        return _r(o, 4)
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, np.bool_):
        return bool(o)
    return o


def analyze_ardupilot_log(path: str, plots_dir: str | None = None) -> dict:
    """Analyze an ArduPilot DataFlash log and return a compact JSON-serialisable report."""
    p = Path(path)
    # pymavlink print()s parse problems to stdout; keep stdout clean for JSON / MCP stdio
    with contextlib.redirect_stdout(sys.stderr):
        log = _Log(str(p))
        try:
            with np.errstate(all="ignore"), warnings.catch_warnings():
                warnings.simplefilter("ignore")
                return _analyze(log, p, plots_dir)
        finally:
            log.close()


def _analyze(log: _Log, p: Path, plots_dir: str | None) -> dict:
    ctx = _Ctx(log)
    report: dict[str, Any] = {"file": p.name, "size_bytes": p.stat().st_size,
                              "message_types": len(log.counts), "messages": int(sum(log.counts.values()))}
    for name, fn in _SECTIONS:
        try:
            report[name] = fn(ctx)
        except Exception as e:  # noqa: BLE001 - one broken section must not sink the report
            report[name] = {"error": f"{type(e).__name__}: {e}"}
    if plots_dir:
        try:
            report["plots"] = _plots(ctx, report, plots_dir)
        except Exception as e:  # noqa: BLE001
            report["plots"] = {"error": f"{type(e).__name__}: {e}"}
    findings = sorted(ctx.findings, key=lambda f: _SEV_ORDER.get(f["severity"], 9))
    n = {s: sum(f["severity"] == s for f in findings) for s in ("critical", "warning", "info")}
    ident = report.get("identity", {})
    dur = "untimed log" if ctx.untimed else f"{ctx.fly_time / 60:.1f} min {'flying' if ctx.airborne else 'armed'}"
    report["headline"] = (f"{ctx.firmware or ctx.vehicle} {ident.get('frame') or ''} on "
                          f"{ident.get('board') or 'unknown board'}, {dur} ({len(ctx.fly_ivs)} "
                          f"{'flight' if ctx.airborne else 'armed period'}(s)); {n['critical']} critical, "
                          f"{n['warning']} warning, {n['info']} info findings").replace("  ", " ")
    report["findings"] = findings
    return _jsonable(report)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Analyze an ArduPilot DataFlash log (.bin/.log)")
    ap.add_argument("log")
    ap.add_argument("--plots", metavar="DIR", default=None, help="write PNG plots to DIR")
    args = ap.parse_args(argv)
    json.dump(analyze_ardupilot_log(args.log, args.plots), sys.stdout, indent=1, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
