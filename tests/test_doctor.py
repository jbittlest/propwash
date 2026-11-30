"""The blackbox doctor on hand-built analyzer results: ranking, merging, firmware-specific CLI."""

import copy
import json

import pytest

from propwash import paths
from propwash.tools import doctor

SAMPLES = paths.DATA / "samples" / "blackbox"


def result(version="4.5.1", **over):
    """An analyze_blackbox() result for a clean 2-minute flight on default slider PIDs."""
    new = doctor._vtuple(version) >= (2025, 12)
    r = {
        "metadata": {
            "firmware_name": "Betaflight", "firmware_version": version, "duration_s": 130.0, "in_flight_s": 120.0,
            "pid_rate_hz": 4000.0, "log_rate_hz": 2000.0,
            "settings": {
                "pids": {"rollPID": [45, 80, 30 if new else 40], "pitchPID": [47, 84, 34 if new else 46],
                         **({"d_max": [40, 46, 0]} if new else {"d_min": [30, 34, 0]}), "ff_weight": [120, 125, 120]},
                "simplified_tuning": {"simplified_pids_mode": 2, "simplified_master_multiplier": 100,
                                      "simplified_pi_gain": 100, "simplified_d_gain": 100,
                                      "simplified_pitch_d_gain": 100, "simplified_pitch_pi_gain": 100,
                                      "simplified_gyro_filter": 1, "simplified_gyro_filter_multiplier": 100},
                "rpm_filter": {"dshot_bidir": 1, "motor_poles": 14},
                "motors": {"dyn_idle_min_rpm": 0},
            },
        },
        "availability": {"gyro_unfiltered": "gyroUnfilt"},
        "findings": [],
        "step_response": {ax: {"windows_used": 100, "overshoot_pct": 8.0, "ringing_crossings": 0, "peak": 1.08,
                               "latency_ms_50pct": 12.0} for ax in ("roll", "pitch")},
        "gyro_noise": {ax: {"unfiltered": {"rms_above_50hz": 5.0}, "filtered": {"rms_above_50hz": 0.8},
                            "filter_delay_ms": 1.8} for ax in ("roll", "pitch")},
        "dterm_noise": {ax: {"rms_above_100hz": 0.3} for ax in ("roll", "pitch")},
        "noise_vs_throttle": {},
        "motors": {"pct_time_any_at_max": 0.3, "pct_time_at_max_per_motor": [0.1, 0.1, 0.05, 0.05],
                   "imbalance": {"deviation_from_avg_pct": [1, -1, 1, -1], "consistent_between_halves": True,
                                 "contrasts_pct": {"rear_vs_front": 1.0, "right_vs_left": 0.5,
                                                   "diag_m1m4_vs_m2m3": 0.2}}},
        "propwash": {"throttle_chops": 12, "ratio": 1.5, "rms_after_chops": 2.0},
        "battery": {"cells_estimated": 6, "per_cell": {"v_p1": 3.6, "v_start_rest": 4.18},
                    "sag_v_per_cell_at_full_throttle": 0.3},
        "anomalies": {"timing": {"gaps_over_4x": 0}, "modes_pct_time": {"AIRMODE": 100.0},
                      "log_end": {"clean": True, "disarm_reason": "SWITCH", "motors_above_idle_pct_at_end": 0}},
    }
    for k, v in over.items():
        r[k] = v
    return r


def issue(d, prefix):
    return next(i for i in d["issues"] if i["id"].startswith(prefix))


def test_a_clean_flight_is_healthy_with_reasons():
    d = doctor.diagnose(result())
    assert d["verdict"]["level"] == "healthy" and not d["issues"] and d["plan"] is None
    assert any("Step response is clean" in h for h in d["healthy"])
    assert any("disarmed it yourself" in h for h in d["healthy"])


def test_overshoot_on_slider_tune_raises_the_damping_slider():
    r = result()
    r["step_response"]["roll"].update(overshoot_pct=35.0)
    r["step_response"]["pitch"].update(overshoot_pct=32.0)
    d = doctor.diagnose(r)
    i = issue(d, "overshoot")
    assert i["severity"] == "problem" and i["plot"] == "step_response"
    assert i["fixes"][0]["cli"] == ["set simplified_d_gain = 115", "simplified_tuning apply", "save"]
    assert i["fixes"][1]["in_plan"] is False                      # lower P is the alternative
    assert d["plan"]["cli"][-2:] == ["simplified_tuning apply", "save"]
    assert "set simplified_pi_gain" not in "\n".join(d["plan"]["cli"])


def test_roll_only_overshoot_keeps_pitch_where_it_was():
    r = result()
    r["step_response"]["roll"].update(overshoot_pct=26.0)
    fix = issue(doctor.diagnose(r), "overshoot")["fixes"][0]
    # roll D x1.10; pitch D = d_gain x pitch ratio stays 1.10 x 0.91 ~ 1.0
    assert fix["cli"][:2] == ["set simplified_d_gain = 110", "set simplified_pitch_d_gain = 91"]


@pytest.mark.parametrize(("version", "partner"), [("4.5.1", "d_min_roll"), ("2026.6.1", "d_max_roll")])
def test_hand_tuned_pids_get_raw_gains_with_that_versions_d_names(version, partner):
    r = result(version)
    r["metadata"]["settings"]["simplified_tuning"]["simplified_pids_mode"] = 0
    r["step_response"]["roll"].update(overshoot_pct=33.0)
    r["step_response"]["pitch"].update(overshoot_pct=33.0)
    cli = issue(doctor.diagnose(r), "overshoot")["fixes"][0]["cli"]
    assert any(c.startswith(f"set {partner} = ") for c in cli)
    assert not any("simplified" in c for c in cli)


def test_old_firmware_gets_values_in_words_and_no_cli():
    r = result("4.2.9")
    r["step_response"]["roll"].update(overshoot_pct=40.0)
    d = doctor.diagnose(r)
    fix = issue(d, "overshoot")["fixes"][0]
    assert fix["cli"] == [] and "roll D 40 →" in fix["text"]
    assert d["plan"] is None and d["firmware"]["cli"] is False
    assert any(i["id"] == "old_firmware" for i in d["issues"])


def test_prop_wash_adds_dynamic_idle_and_keeps_rpm_filter_out_of_the_plan():
    r = result(propwash={"throttle_chops": 20, "ratio": 5.6, "rms_after_chops": 6.8, "dominant_hz": 24})
    d = doctor.diagnose(r)
    cli = "\n".join(d["plan"]["cli"])
    assert "set dyn_idle_min_rpm = 30" in cli and "set simplified_d_gain = 115" in cli
    r["metadata"]["settings"]["rpm_filter"]["dshot_bidir"] = 0
    d = doctor.diagnose(r)
    pw = issue(d, "propwash")
    assert pw["fixes"][0]["cli"][0] == "set dshot_bidir = ON" and pw["fixes"][0]["in_plan"] is False
    assert "dshot_bidir" not in "\n".join(d["plan"]["cli"])
    assert "dyn_idle_min_rpm" not in "\n".join(d["plan"]["cli"])   # dynamic idle needs RPM telemetry


def test_noise_is_ranked_before_the_tune_like_a_tuner_would():
    r = result()
    r["step_response"]["roll"].update(overshoot_pct=45.0, ringing_crossings=4)
    for ax in ("roll", "pitch"):
        r["gyro_noise"][ax]["unfiltered"]["rms_above_50hz"] = 30.0
        r["gyro_noise"][ax]["filtered"]["rms_above_50hz"] = 4.0
    ids = [i["id"] for i in doctor.diagnose(r)["issues"]]
    assert ids.index("noise") < ids.index("overshoot")


def anomalies(**extra):
    base = {"timing": {}, "modes_pct_time": {"AIRMODE": 100.0},
            "log_end": {"clean": True, "disarm_reason": "SWITCH", "motors_above_idle_pct_at_end": 0}}
    return {**base, **extra}


def test_a_motor_pinned_before_any_impact_is_blamed():
    r = result(anomalies=anomalies(
        uncommanded_motion=[{"t_s": 100.0, "duration_ms": 150.0}],
        single_motor_pinned=[{"motor": 3, "t_s": 100.05, "duration_ms": 140.0}],
        accel={"impact_times_s": [101.2]}))
    d = doctor.diagnose(r)
    i = issue(d, "loss")
    assert i["severity"] == "critical" and "motor 3" in i["title"] and i["times_s"] == [100.0]
    assert d["verdict"]["level"] == "critical"


def test_a_motor_pinned_after_the_impact_is_the_crash_not_its_cause():
    r = result(anomalies=anomalies(
        gyro_clipping={"gyro": {"first_times_s": [100.0]}},
        single_motor_pinned=[{"motor": 2, "t_s": 100.6, "duration_ms": 150.0}],
        accel={"impact_times_s": [100.3]}))
    i = issue(doctor.diagnose(r), "crash")
    assert i["severity"] == "minor" and "motor 2" not in i["what"]


def test_gps_rescue_touchdown_is_not_a_drop_from_the_air():
    end = {"clean": True, "disarm_reason": "LANDING", "motors_above_idle_pct_at_end": 43.0}
    landed = doctor.diagnose(result(anomalies=anomalies(log_end={**end, "modes_at_end": ["GPSRESCUE", "AIRMODE"]})))
    assert not any(i["id"] == "auto_disarm" for i in landed["issues"])
    assert any("Automatic landing worked" in h for h in landed["healthy"])
    dropped = doctor.diagnose(result(anomalies=anomalies(log_end={**end, "modes_at_end": ["AIRMODE"]})))
    assert issue(dropped, "auto_disarm")["severity"] == "critical"


def test_failsafe_is_critical_and_hides_the_separate_rx_loss():
    r = result(anomalies=anomalies(failsafe=[{"t_s": 50.0, "duration_s": 2.0, "phase": "LANDING"}],
                                   rx_signal_lost={"episodes": 3, "total_s": 2.5, "first_times_s": [50.0]}))
    d = doctor.diagnose(r)
    assert d["issues"][0]["id"] == "failsafe"
    assert not any(i["id"] == "rx_loss" for i in d["issues"])


def test_bench_logs_get_a_no_flight_verdict():
    r = result()
    r["metadata"]["in_flight_s"] = 0.0
    r["findings"] = [{"severity": "info", "area": "flight", "message": "no real flight"}]
    r["step_response"]["roll"].update(overshoot_pct=60.0)
    d = doctor.diagnose(r)
    assert d["verdict"]["level"] == "no_flight" and not any(i["id"] == "overshoot" for i in d["issues"])


def test_logging_tip_picks_a_rate_near_2khz():
    r = result()
    r["metadata"].update(pid_rate_hz=8000.0, log_rate_hz=1000.0)
    tips = doctor.diagnose(r)["next_log"]
    assert any(t["cli"] == ["set blackbox_sample_rate = 1/4"] for t in tips)


def test_diagnosis_is_json_and_survives_odd_input():
    json.dumps(doctor.diagnose(result()))
    assert doctor.diagnose({"error": "boom"})["verdict"]["level"] == "error"
    r = copy.deepcopy(result())
    del r["step_response"], r["motors"], r["battery"]
    assert doctor.diagnose(r)["verdict"]["level"] in ("healthy", "minor")


@pytest.mark.skipif(not paths.DATA.joinpath("propwash.db").is_file(), reason="knowledge index not built")
def test_every_cli_line_is_checked_against_the_settings_table():
    from propwash.db import DB_PATH

    if not DB_PATH.is_file():
        pytest.skip("knowledge index not built")
    for version in ("4.3.1", "4.4.2", "4.5.1", "2025.12.2", "2026.6.1"):
        r = result(version, propwash={"throttle_chops": 20, "ratio": 6.0, "rms_after_chops": 8.0})
        r["step_response"]["roll"].update(overshoot_pct=35.0)
        d = doctor.diagnose(r)
        assert d["firmware"]["checked"] and d["plan"]["skipped"] == [], (version, d["plan"])
        table = doctor.SettingsTable(d["firmware"]["settings_table"])
        for line in d["plan"]["cli"]:
            if line.startswith("set "):
                name, value = line[4:].split(" = ")
                assert table.check(name, int(value) if value.isdigit() else value) is None, (version, line)
        table.close()


def test_a_log_that_stops_mid_air_on_a_full_flash_chip_is_not_a_brownout():
    end = {"clean": False, "disarm_reason": None, "motors_above_idle_pct_at_end": 40.0}
    r = result(anomalies=anomalies(log_end=end))
    r["metadata"].update(file_bytes=16 * 2 ** 20 - 4096, last_log_in_file=True)
    assert issue(doctor.diagnose(r), "flash_full")["severity"] == "minor"
    r["metadata"].update(file_bytes=5_000_000)
    assert issue(doctor.diagnose(r), "log_cut")["severity"] == "critical"
