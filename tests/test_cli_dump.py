"""Planted-misconfiguration tests for the diff analyzer (needs a built index)."""

import sqlite3

import pytest

from propwash import build, paths
from propwash.tools.cli_dump import analyze, parse, port_name

HEADER_45 = "# version\n# Betaflight / STM32F7X2 (S7X2) 4.5.1 Oct 20 2024 / 12:00:00 (77d01ba) MSP API: 1.46\n"
HEADER_2025 = "# version\n# Betaflight / STM32H743 (SH74) 2025.12.2 Mar 2 2026 / 10:00:00 (abc1234) MSP API: 1.47\n"


def _full_betaflight_table() -> bool:
    """Read-only, so collecting these tests in a fresh data dir leaves no empty index behind
    (knowledge's connection creates the database). dshot_bidir is one of the settings the
    SITL-only fallback lacks."""
    if not build.index_ready():
        return False
    con = sqlite3.connect(f"{paths.DB_PATH.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return con.execute("SELECT 1 FROM params WHERE firmware='betaflight' AND name='dshot_bidir'").fetchone() is not None
    finally:
        con.close()


pytestmark = pytest.mark.skipif(not _full_betaflight_table(),
                                reason="index lacks the full Betaflight table; run `propwash setup`")


def areas(result):
    return [(f["severity"], f["area"], f["message"][:60]) for f in result["findings"]]


def has(result, area, text):
    return any(f["area"] == area and text.lower() in f["message"].lower() for f in result["findings"])


def test_parse_profiles_and_modes():
    d = parse(HEADER_45 + "aux 0 0 0 1700 2100 0 0\nprofile 1\nset p_roll = 50\nrateprofile 2\n"
              "set roll_rc_rate = 12\nprofile 1\nrateprofile 2\n")
    assert d.version == "4.5.1" and d.firmware == "betaflight"
    assert d.sets["pid_profile1"]["p_roll"] == "50"
    assert d.sets["rate_profile2"]["roll_rc_rate"] == "12"
    assert d.active == {"pid_profile": 1, "rate_profile": 2}


def test_rpm_filter_without_bidir():
    r = analyze(HEADER_45 + "aux 0 0 0 1700 2100 0 0\nset dshot_bidir = OFF\nset rpm_filter_harmonics = 3\n")
    assert has(r, "filters", "rpm filtering is configured"), areas(r)


def test_no_filtering_at_all():
    r = analyze(HEADER_45 + "aux 0 0 0 1700 2100 0 0\nset dyn_notch_count = 0\nset gyro_lpf1_static_hz = 0\n"
                "set gyro_lpf1_dyn_min_hz = 0\nset gyro_lpf2_static_hz = 0\n")
    assert has(r, "filters", "nothing is tracking motor noise"), areas(r)
    assert has(r, "filters", "gyro lowpass filters are disabled"), areas(r)


def test_hd_osd_without_msp_uart():
    r = analyze(HEADER_45 + "serial 20 1 115200 57600 0 115200\nserial 1 64 115200 57600 0 115200\n"
                "aux 0 0 0 1700 2100 0 0\nset osd_displayport_device = MSP\n")
    assert has(r, "osd", "no UART has MSP enabled"), areas(r)


def test_gps_rescue_without_gps_port():
    r = analyze(HEADER_45 + "serial 1 64 115200 57600 0 115200\naux 0 0 0 1700 2100 0 0\n"
                "set failsafe_procedure = GPS-RESCUE\n")
    assert has(r, "failsafe", "no serial port has gps"), areas(r)


def test_vtx_control_without_table():
    r = analyze(HEADER_45 + "serial 1 64 115200 57600 0 115200\nserial 2 2048 115200 57600 0 115200\n"
                "aux 0 0 0 1700 2100 0 0\n")
    assert has(r, "vtx", "no vtxtable"), areas(r)


def test_no_arm_switch():
    r = analyze(HEADER_45 + "aux 0 1 1 900 1300 0 0\n")
    assert has(r, "modes", "no arm switch"), areas(r)


def test_setting_from_wrong_version_is_flagged():
    # d_min_roll was renamed to d_max_roll in 2025.12 (and its meaning flipped).
    r = analyze(HEADER_2025 + "aux 0 0 0 1700 2100 0 0\nprofile 0\nset d_min_roll = 30\n")
    assert any(u["setting"] == "d_min_roll" for u in r["unknown_settings"])
    assert r["validated_against"].startswith("2025.12")


def test_out_of_range_value():
    r = analyze(HEADER_45 + "aux 0 0 0 1700 2100 0 0\nset gyro_lpf1_static_hz = 5000\n")
    assert any(i["setting"] == "gyro_lpf1_static_hz" for i in r["invalid_values"])


def test_port_names_follow_version_numbering():
    assert port_name("betaflight", "4.5.1", "1") == "UART2"
    assert port_name("betaflight", "2025.12.2", "51") == "UART1"
    assert port_name("betaflight", "4.5.1", "20") == "USB VCP"


def test_build_dependent_default_is_not_assumed():
    # osd_displayport_device defaults to MSP only when built with USE_OSD_HD; a diff that
    # never mentions it says nothing about this board's value.
    r = analyze(HEADER_45 + "serial 1 64 115200 57600 0 115200\naux 0 0 0 1700 2100 0 0\n")
    assert not has(r, "osd", "no UART has MSP enabled"), areas(r)
    assert r["key_settings"]["osd_displayport_device"].startswith("board default")
    # ...but when the pilot set it, the rule still applies.
    r = analyze(HEADER_45 + "serial 1 64 115200 57600 0 115200\naux 0 0 0 1700 2100 0 0\n"
                "set osd_displayport_device = MSP\n")
    assert has(r, "osd", "no UART has MSP enabled"), areas(r)


HEADER_40 = "# version\n# Betaflight / STM32F405 (S405) 4.0.6 Sep  1 2019 / 11:22:45 (2bc5ebd1d) MSP API: 1.41\n"
HEADER_42 = "# version\n# Betaflight / STM32F7X2 (S7X2) 4.2.11 Nov 17 2021 / 11:22:45 (948ba6339) MSP API: 1.43\n"


def _has_version(v: str) -> bool:
    con = sqlite3.connect(f"{paths.DB_PATH.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return con.execute("SELECT 1 FROM params WHERE firmware='betaflight' AND version=?", (v,)).fetchone() is not None
    finally:
        con.close()


@pytest.mark.skipif(not (_full_betaflight_table() and _has_version("4.0.6") and _has_version("4.2.11")),
                    reason="index lacks Betaflight 4.0/4.2")
def test_pre_43_names():
    # 4.0 builds DShot in (modelled as an F7, not an H7 it didn't support)
    r = analyze(HEADER_40 + "set motor_pwm_protocol = DSHOT600\nset dshot_bidir = ON\n")
    assert not has(r, "settings", "outside the allowed")
    # 4.2 calls the lowpass gyro_lowpass_hz: one set means it isn't "all disabled"
    r = analyze(HEADER_42 + "set gyro_lowpass_hz = 90\nset gyro_lowpass2_hz = 0\n")
    assert not has(r, "filters", "lowpass filters are disabled")
    r = analyze(HEADER_42 + "set gyro_lowpass_hz = 0\nset gyro_lowpass2_hz = 0\nset dyn_lpf_gyro_min_hz = 0\n")
    assert has(r, "filters", "lowpass filters are disabled")
