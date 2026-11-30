"""Tool registry: input validation, the upload store's path confinement, output capping,
and the guards on arguments that reach paths or subprocesses. Index-backed checks skip when
the index isn't built."""

import asyncio
import json
import os
import random
import re
import time
from pathlib import Path

import pytest

import propwash.web.tools as tools_mod
from propwash import db, knowledge, paths
from propwash.tools import blackbox
from propwash.web.config import Settings
from propwash.web.tools import (
    MAX_BLACKBOX_LOGS,
    MAX_TOOL_RESULT_CHARS,
    PLOT_NAME_RE,
    SERVER_TOOLS,
    IsolatedError,
    ToolInputError,
    ToolRegistry,
    TooManyLogs,
    Uploads,
    blackbox_log_count,
    cap,
    index_stats,
    is_file_id,
    repo_url,
    run_isolated,
    sanitize_name,
    sniff_kind,
    validate,
)

INDEX = index_stats(paths.DB_PATH)
needs_index = pytest.mark.skipif(not INDEX["index_ready"], reason="knowledge index not built")
SAMPLES = paths.DATA / "samples"
LOG_HEADER = blackbox._LOG_START + b"H Firmware revision:Betaflight 4.5.1 (77d01ba3b) STM32F405\n"


def registry(tmp_path: Path, ready: bool = True, **settings) -> ToolRegistry:
    s = Settings(data=tmp_path, **settings)
    return ToolRegistry(s, Uploads(s.uploads_dir), index_ready=lambda: ready)


def run(coro):
    return asyncio.run(coro)


def pid_gone(pid: int, within: float = 3.0) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


# ------------------------------------------------------------------ definitions

def test_definitions_are_deterministic_and_pathless(tmp_path):
    a, b = registry(tmp_path).definitions(), registry(tmp_path).definitions()
    assert json.dumps(a) == json.dumps(b)
    names = [d["name"] for d in a]
    client = names[:-2]
    assert client == sorted(client) and names[-2:] == ["web_search", "web_fetch"]
    assert a[-2:] == [dict(t) for t in SERVER_TOOLS]
    assert {"list_usb_serial", "read_flight_controller", "read_ardupilot_params", "search_bardwell"}.isdisjoint(names)
    for d in a[:-2]:
        props = d["input_schema"]["properties"]
        assert "plots_dir" not in props
        if d["name"].startswith("analyze_"):
            assert "path" not in props and "file_id" in props
        assert set(d) == {"name", "description", "input_schema"} and d["description"]


def test_web_search_off_drops_server_tools(tmp_path):
    names = [d["name"] for d in registry(tmp_path, web_search=False).definitions()]
    assert "web_search" not in names and "web_fetch" not in names


def test_search_bardwell_needs_flag_and_index(tmp_path):
    s = Settings(data=tmp_path, enable_transcripts=True)
    up = Uploads(s.uploads_dir)
    assert "search_bardwell" not in ToolRegistry(s, up, index_ready=lambda: True, transcripts_indexed=False).tools
    assert "search_bardwell" in ToolRegistry(s, up, index_ready=lambda: True, transcripts_indexed=True).tools
    s_off = Settings(data=tmp_path, enable_transcripts=False)
    assert "search_bardwell" not in ToolRegistry(s_off, up, index_ready=lambda: True, transcripts_indexed=True).tools


# ------------------------------------------------------------------ validation

SCHEMA = {"type": "object", "properties": {
    "name": {"type": "string", "maxLength": 10},
    "fw": {"type": "string", "enum": ["betaflight", "inav"]},
    "v": {"type": "string", "pattern": r"^\d+$"},
    "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8},
}, "required": ["name"]}


def test_validate():
    assert validate(SCHEMA, {"name": " x "}) == {"name": "x", "limit": 8}
    assert validate(SCHEMA, {"name": "x", "limit": 500})["limit"] == 20  # clamped
    assert validate(SCHEMA, {"name": "x", "limit": "3"})["limit"] == 3
    assert validate(SCHEMA, {"name": "x", "limit": 4.0})["limit"] == 4
    for bad, msg in [({}, "missing required"), ({"name": ""}, "missing required"), ({"name": "x", "other": 1}, "unknown"),
                     ({"name": "x" * 11}, "too long"), ({"name": "x", "fw": "px4"}, "one of"),
                     ({"name": "x", "v": "4.5"}, "invalid format"), ({"name": "x", "limit": 0}, "at least"),
                     ({"name": "x", "limit": True}, "integer"), ({"name": 5}, "string"), ([1], "JSON object")]:
        with pytest.raises(ToolInputError, match=msg):
            validate(SCHEMA, bad)


# ------------------------------------------------------------------ uploads

@pytest.mark.parametrize("raw,expected", [
    ("../../etc/passwd", "passwd"), ("..\\..\\windows\\win.ini", "win.ini"), ("my log (1).BBL", "my_log_1_.BBL"),
    (".meta.json", "meta.json"), ("...", "upload"), ("", "upload"), (None, "upload"), ("plots", "plots_"),
    ("Überflug.bin", "Uberflug.bin"), ("a" * 300 + ".bbl", "a" * 90 + ".bbl"), ("x\x00y.txt", "x_y.txt"),
])
def test_sanitize_name(raw, expected):
    assert sanitize_name(raw) == expected


def test_sanitize_name_is_idempotent():
    """Uploads.get re-checks stored names with sanitize_name: a name that changed on a second
    pass would make its upload unreachable (truncation used to leave a trailing '_' or '.')."""
    rng = random.Random(7)
    alphabet = "ab.-_ Ü/\\()x9" + "." * 3
    names = ["a" * 99 + " b", "a" * 99 + ".abcdefghijkl", "a" * 89 + "_.bbl" + "x" * 20, "x" * 99 + " rest of name",
             "a" * 95 + "-" * 10 + ".log", "plots", "._plots_."]
    names += ["".join(rng.choice(alphabet) for _ in range(rng.randint(0, 140))) for _ in range(3000)]
    for raw in names:
        once = sanitize_name(raw)
        assert sanitize_name(once) == once, (raw, once)
        assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", once), (raw, once)


def test_long_names_stay_reachable(tmp_path):
    up = Uploads(tmp_path / "uploads")
    for name in ("x" * 99 + " rest of name", "a" * 99 + ".abcdefghijkl"):
        u = up.save_text(name, "# version\n")
        assert up.get(u.file_id) == u and not u.name.endswith(("_", ".", "-"))


def test_validation_regexes_reject_a_trailing_newline(tmp_path):
    assert is_file_id("a" * 32) and not is_file_id("a" * 32 + "\n")
    assert PLOT_NAME_RE.fullmatch("x.png") and not PLOT_NAME_RE.fullmatch("x.png\n")
    up = Uploads(tmp_path / "uploads")
    u = up.save_text("a.txt", "x")
    (u.dir / "plots").mkdir()
    (u.dir / "plots" / "a.png").write_bytes(b"\x89PNG")
    assert up.plot_file(u.file_id, "a.png") and up.plot_file(u.file_id, "a.png\n") is None
    with pytest.raises(ToolInputError):
        tools_mod._safe_version("4.5\n")
    with pytest.raises(ToolInputError):
        tools_mod._safe_path("src/main\n")


@pytest.mark.parametrize("head,kind", [
    (b"H Product:Blackbox flight data recorder by Nicholas Sherlock\nH Data version:2\n", "blackbox"),
    (b"\xa3\x95\x80\x80YFMT\x00BBnNZ", "ardupilot"),
    (b"9\r\n\r\nArduCopter V3.1\r\nFMT, 128, 89, FMT, BBnNZ, Type,Length\r\n", "ardupilot"),
    (b"# version\n# Betaflight / STM32F405 (S405) 4.5.1\n", "cli"),
    (b"feature OSD\nset gyro_lpf1_static_hz = 0\n", "cli"),
    (b"diff all\n", "cli"),
    (b"\x00\x01\x02 random bytes", "unknown"),
    (b"just some notes about my quad\n", "unknown"),
])
def test_sniff_kind(head, kind):
    assert sniff_kind(head) == kind


def test_upload_store_confines_paths(tmp_path):
    up = Uploads(tmp_path / "uploads")
    u = up.save_text("../../fc read.txt", "# version\nset x = 1\n")
    assert u.path.parent == tmp_path / "uploads" / u.file_id and u.name == "fc_read.txt"
    assert up.get(u.file_id) == u
    with pytest.raises(ToolInputError):
        up.get("../../etc")
    with pytest.raises(ToolInputError):
        up.require("A" * 32)
    assert up.get("0" * 32) is None
    # a tampered meta file can't point outside the upload dir
    meta = u.dir / ".meta.json"
    meta.write_text(json.dumps({**json.loads(meta.read_text()), "name": "../../../etc/passwd"}))
    assert up.get(u.file_id) is None

    (u.dir / "plots").mkdir()
    (u.dir / "plots" / "a.png").write_bytes(b"\x89PNG")
    (tmp_path / "secret.png").write_bytes(b"no")
    assert up.plot_file(u.file_id, "a.png") == (u.dir / "plots" / "a.png").resolve()
    for name in ("../../../secret.png", "..%2Fsecret.png", ".meta.json", "a.txt", "", "a.png/"):
        assert up.plot_file(u.file_id, name) is None
    assert up.plot_file("not-an-id", "a.png") is None


def test_upload_cleanup(tmp_path):
    up = Uploads(tmp_path / "uploads")
    old, new = up.save_text("a.txt", "x"), up.save_text("b.txt", "y")
    meta = old.dir / ".meta.json"
    meta.write_text(json.dumps({**json.loads(meta.read_text()), "created": time.time() - 7200}))
    (tmp_path / "uploads" / "not-an-upload").mkdir()
    assert up.cleanup(3600) == 1
    assert not old.dir.exists() and new.dir.exists() and (tmp_path / "uploads" / "not-an-upload").exists()


def test_upload_quota_evicts_the_oldest(tmp_path):
    up = Uploads(tmp_path / "uploads")
    made = []
    for i in range(4):
        u = up.save_text(f"{i}.txt", "x" * 1000)
        meta = u.dir / ".meta.json"
        meta.write_text(json.dumps({**json.loads(meta.read_text()), "created": 1000.0 + i}))
        made.append(u)
    (made[1].dir / "plots").mkdir()
    (made[1].dir / "plots" / "p.png").write_bytes(b"x" * 5000)  # plots count toward the quota
    assert up.enforce_quota(100_000) == 0
    # 4 uploads of ~1.1 KB, one with a 5 KB plot; 3.5 KB left: the oldest go first, `keep` stays
    assert up.enforce_quota(3500, keep={made[0].file_id}) == 1
    assert [u.dir.exists() for u in made] == [True, False, True, True]
    assert up.enforce_quota(10**9, max_count=2, keep={made[0].file_id}) == 1
    assert [u.dir.exists() for u in made] == [True, False, False, True]


# ------------------------------------------------------------------ output

def test_cap():
    assert cap("short") == "short"
    long = "x" * 100_000
    out = cap(long)
    assert len(out) <= MAX_TOOL_RESULT_CHARS and out.startswith("x" * 1000)
    assert "[truncated: the result was 100,000 characters" in out


def test_repo_url():
    assert repo_url("betaflight-4.5.5/src/main/cli/settings.c:695") == \
        "https://github.com/betaflight/betaflight/blob/4.5.5/src/main/cli/settings.c#L695"
    assert repo_url("betaflight-config/configs/AEDR/AEDROXH7/config.h") == \
        "https://github.com/betaflight/config/blob/master/configs/AEDR/AEDROXH7/config.h"
    assert repo_url("https://ardupilot.org/copter/docs/parameters.html#x") == "https://ardupilot.org/copter/docs/parameters.html#x"
    assert repo_url("nosuchrepo/a.c:1") is None and repo_url(None) is None and repo_url("betaflight-4.5.5") is None


def test_index_stats_never_creates_the_db(tmp_path):
    missing = tmp_path / "propwash.db"
    assert index_stats(missing)["index_ready"] is False and not missing.exists()
    con = db.connect(tmp_path / "built.db")
    db.upsert_params(con, [{"firmware": "betaflight", "version": "4.5.5", "name": "dyn_notch_count",
                            "default_value": "3"}])
    con.commit()
    s = index_stats(tmp_path / "built.db")
    # a partial index (a build that stopped after one firmware) isn't ready: the same rule as
    # `propwash status` (build.covers_all_firmwares)
    assert not s["index_ready"] and s["settings"] == 1 and s["firmwares"] == {"betaflight": ["4.5.5"]}
    db.upsert_params(con, [{"firmware": "inav", "version": "9.1.0", "name": "nav_rth_altitude"},
                           {"firmware": "ardupilot", "version": "4.6", "vehicle": "Copter", "name": "ATC_RAT_RLL_P"}])
    con.commit()
    con.close()
    s = index_stats(tmp_path / "built.db")
    assert s["index_ready"] and s["settings"] == 3 and set(s["firmwares"]) == {"betaflight", "inav", "ardupilot"}


# ------------------------------------------------------------------ guards (no index needed)

def test_index_tools_refuse_without_index(tmp_path):
    r = run(registry(tmp_path, ready=False).execute("setting", {"name": "dyn_notch_count"}))
    assert r.is_error and "index isn't built" in r.content


def test_unknown_tool_and_bad_input_are_tool_errors(tmp_path):
    reg = registry(tmp_path)
    assert run(reg.execute("list_usb_serial", {})).is_error
    r = run(reg.execute("setting", {"nme": "x"}))
    assert r.is_error and "unknown argument" in r.summary


def test_version_and_path_traversal_rejected(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(knowledge, "read_source", lambda *a, **k: called.append(a) or {})
    monkeypatch.setattr(knowledge, "grep_source", lambda *a, **k: called.append(a) or {})
    reg = registry(tmp_path)
    for name, args in [("firmware_read", {"firmware": "betaflight", "path": "src/x.c", "version": "4.5/../../.."}),
                       ("firmware_read", {"firmware": "betaflight", "path": "../../../etc/passwd"}),
                       ("firmware_read", {"firmware": "betaflight", "path": "src/../../../etc/passwd"}),
                       ("firmware_read", {"firmware": "betaflight", "path": "/etc/passwd"}),
                       ("firmware_grep", {"pattern": "x", "firmware": "betaflight", "version": ".."}),
                       ("firmware_grep", {"pattern": "x", "firmware": "betaflight", "path": "-O/bin/sh"}),
                       ("firmware_grep", {"pattern": "x" * 201, "firmware": "betaflight"}),
                       ("setting", {"name": "x", "version": "../../x"})]:
        r = run(reg.execute(name, args))
        assert r.is_error, (name, args)
    assert called == []


def test_grep_pattern_cannot_become_a_git_option(tmp_path, monkeypatch):
    seen = {}

    def fake_grep(pattern, firmware, version=None, path=None):
        seen["pattern"] = pattern
        return {"firmware": firmware, "version": "4.5.5", "matches": [], "truncated": False, "total_matches": 0}

    monkeypatch.setattr(knowledge, "grep_source", fake_grep)
    r = run(registry(tmp_path).execute("firmware_grep", {"pattern": "-Otouch /tmp/pwned", "firmware": "betaflight",
                                                         "version": "4.5"}))
    assert not r.is_error and seen["pattern"] == "[-]Otouch /tmp/pwned"
    assert "0 matches in Betaflight 4.5.5" == r.summary


def test_analyzer_refuses_the_wrong_kind(tmp_path):
    reg = registry(tmp_path)
    u = reg.uploads.save_text("diff.txt", "# version\nset x = 1\n")
    r = run(reg.execute("analyze_blackbox", {"file_id": u.file_id}))
    assert r.is_error and "analyze_cli_dump" in r.content
    r = run(reg.execute("analyze_ardupilot_log", {"file_id": "0" * 32}))
    assert r.is_error and "no upload" in r.content
    r = run(reg.execute("analyze_cli_dump", {}))
    assert r.is_error and "exactly one" in r.content


def test_tool_timeout(tmp_path, monkeypatch):
    reg = registry(tmp_path)
    monkeypatch.setattr(knowledge, "status", lambda: time.sleep(0.5) or {})
    tool = reg.tools["knowledge_status"]
    reg.tools["knowledge_status"] = tools_mod.Tool(tool.name, tool.description, tool.schema, tool.run, timeout=0.05)
    r = run(reg.execute("knowledge_status", {}))
    assert r.is_error and "timed out" in r.summary


# ------------------------------------------------------------------ isolated analyzer runs

def slow_decoder(pidfile: Path) -> tuple[str, list[str]]:
    """A run_isolated target that starts a long-running grandchild (like a spinning
    blackbox_decode) and records its pid."""
    return "subprocess:run", ["sh", "-c", f"sleep 30 & echo $! > {pidfile}; wait"]


def wait_for_file(p: Path, within: float = 5.0) -> None:
    deadline = time.monotonic() + within
    while not (p.exists() and p.read_text().strip()) and time.monotonic() < deadline:
        time.sleep(0.02)


def test_run_isolated_returns_json_and_reports_errors(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-secret")
    monkeypatch.setenv("PROPWASH_ACCESS_TOKEN", "letmein")
    assert run(run_isolated("json:loads", '{"a": [1, 2.5, null]}')) == {"a": [1, 2.5, None]}
    assert run(run_isolated("builtins:print", "stray output")) is None  # prints can't corrupt the reply
    assert run(run_isolated("os:getenv", "ANTHROPIC_API_KEY")) is None  # the child sees no secrets
    assert run(run_isolated("os:getenv", "PROPWASH_ACCESS_TOKEN")) is None
    with pytest.raises(IsolatedError, match="JSONDecodeError"):
        run(run_isolated("json:loads", "not json"))
    with pytest.raises(RuntimeError, match="died"):
        run(run_isolated("os:_exit", 3))


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="process groups are POSIX")
def test_run_isolated_timeout_kills_the_whole_process_group(tmp_path):
    pidfile = tmp_path / "pid"
    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        run(run_isolated(*slow_decoder(pidfile), timeout=2.0))
    assert time.monotonic() - t0 < 4
    wait_for_file(pidfile)
    assert pid_gone(int(pidfile.read_text()))  # the grandchild too, not just the interpreter


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="process groups are POSIX")
def test_run_isolated_cancellation_kills_the_child(tmp_path):
    pidfile = tmp_path / "pid"

    async def go():
        task = asyncio.create_task(run_isolated(*slow_decoder(pidfile)))
        while not (pidfile.exists() and pidfile.read_text().strip()):
            await asyncio.sleep(0.02)
        task.cancel()  # the browser went away mid-analysis
        with pytest.raises(asyncio.CancelledError):
            await task

    run(asyncio.wait_for(go(), 10))
    assert pid_gone(int(pidfile.read_text()))


def blackbox_upload(reg: ToolRegistry, data: bytes, kind: str = "blackbox", name: str = "log.bbl") -> str:
    file_id, d = reg.uploads.reserve()
    (d / name).write_bytes(data)
    reg.uploads.commit(file_id, name, len(data), kind)
    return file_id


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="process groups are POSIX")
def test_a_timed_out_analysis_frees_the_analyzer_slot(tmp_path, monkeypatch):
    """A worker thread ran on after its timeout and kept the single analyzer slot, so the next
    analysis (anyone's) timed out too. The child is killed and the slot is free at once."""
    monkeypatch.setattr(tools_mod, "decoder_ready", lambda: True)
    pidfile, calls = tmp_path / "pid", []

    async def runner(target, *args):
        calls.append(target)
        if len(calls) == 1:  # a hostile file: the decoder never finishes
            return await run_isolated(*slow_decoder(pidfile))
        return {"file": args[0], "log_index": 1, "logs_in_file": 1, "findings": []}

    reg = ToolRegistry(Settings(data=tmp_path), Uploads(tmp_path / "uploads"), index_ready=lambda: True,
                       runner=runner)
    t = reg.tools["analyze_blackbox"]
    reg.tools["analyze_blackbox"] = tools_mod.Tool(t.name, t.description, t.schema, t.run, timeout=2.0,
                                                   needs_index=False)
    file_id = blackbox_upload(reg, LOG_HEADER + b"\x00" * 100)

    async def one_after_the_other():
        first = await reg.execute("analyze_blackbox", {"file_id": file_id})
        t0 = time.monotonic()
        second = await reg.execute("analyze_blackbox", {"file_id": file_id})
        return first, second, time.monotonic() - t0

    first, second, took = run(one_after_the_other())
    assert first.is_error and "timed out" in first.summary
    assert not second.is_error and took < 1.0, (second.summary, took)
    assert calls == ["propwash.tools.blackbox:analyze_blackbox"] * 2
    wait_for_file(pidfile)
    assert pid_gone(int(pidfile.read_text()))


def test_blackbox_files_with_too_many_logs_are_refused_before_decoding(tmp_path, monkeypatch):
    monkeypatch.setattr(tools_mod, "decoder_ready", lambda: True)
    ran = []

    async def runner(target, *args):
        ran.append(target)
        return []

    reg = ToolRegistry(Settings(data=tmp_path), Uploads(tmp_path / "uploads"), index_ready=lambda: True,
                       runner=runner)
    crafted = (LOG_HEADER + b"\x00" * 8) * (MAX_BLACKBOX_LOGS + 50)  # 30 KB, 306 "logs"
    for kind in ("blackbox", "unknown"):  # a header past the sniff window leaves the kind unknown
        file_id = blackbox_upload(reg, crafted, kind)
        path = reg.uploads.get(file_id).path
        assert blackbox_log_count(path) == MAX_BLACKBOX_LOGS + 1  # stops counting past the cap
        assert blackbox_log_count(path, 10**6) == MAX_BLACKBOX_LOGS + 50
        with pytest.raises(TooManyLogs):
            run(reg.blackbox_logs(path))
        r = run(reg.execute("analyze_blackbox", {"file_id": file_id}))
        assert r.is_error and f"more than {MAX_BLACKBOX_LOGS} blackbox logs" in r.content
    assert ran == []
    at_cap = blackbox_upload(reg, (LOG_HEADER + b"\x00" * 8) * MAX_BLACKBOX_LOGS)
    assert run(reg.blackbox_logs(reg.uploads.get(at_cap).path)) == [] and ran == ["propwash.tools.blackbox:list_logs"]
    empty = blackbox_upload(reg, b"", "unknown")
    assert blackbox_log_count(reg.uploads.get(empty).path) == 0
    assert "no Betaflight/iNav blackbox log header" in run(reg.execute("analyze_blackbox", {"file_id": empty})).content


def test_without_the_decoder_nothing_is_built_or_run(tmp_path, monkeypatch):
    monkeypatch.setattr(tools_mod, "decoder_ready", lambda: False)
    ran = []

    async def runner(target, *args):
        ran.append(target)

    reg = ToolRegistry(Settings(data=tmp_path), Uploads(tmp_path / "uploads"), index_ready=lambda: True,
                       runner=runner)
    file_id = blackbox_upload(reg, (LOG_HEADER + b"H Craft name:tiny\n" + b"\x00" * 50) * 2)
    logs = run(reg.blackbox_logs(reg.uploads.get(file_id).path))
    assert [(g["index"], g["craft"]) for g in logs] == [(1, "tiny"), (2, "tiny")]  # from the headers
    r = run(reg.execute("analyze_blackbox", {"file_id": file_id}))
    assert r.is_error and "propwash setup --blackbox-decoder" in r.content
    assert ran == []


@pytest.mark.skipif(not (SAMPLES / "ardupilot" / "copter_quad_px4v2_crash_3.5.7.bin").is_file(),
                    reason="sample log missing")
def test_ardupilot_analysis_runs_in_a_child(tmp_path):
    reg = registry(tmp_path)
    data = (SAMPLES / "ardupilot" / "copter_quad_px4v2_crash_3.5.7.bin").read_bytes()
    file_id = blackbox_upload(reg, data, "ardupilot", "crash.bin")
    r = run(reg.execute("analyze_ardupilot_log", {"file_id": file_id}))
    assert not r.is_error, r.content[:300]
    assert r.summary.startswith("ArduPilot log:") and str(tmp_path) not in r.content
    assert r.plots and all(p.startswith(f"/api/files/{file_id}/plots/") for p in r.plots)
    assert all((tmp_path / "uploads" / file_id / "plots" / p.rsplit("/", 1)[1]).is_file() for p in r.plots)


# ------------------------------------------------------------------ against the real index

@needs_index
def test_setting_summary_and_sources(tmp_path):
    r = run(registry(tmp_path).execute("setting", {"name": "dyn_notch_count", "firmware": "betaflight",
                                                   "version": "4.5"}))
    assert not r.is_error and r.summary == "Betaflight 4.5.5: dyn_notch_count = 3 (0..5)"
    assert r.sources == [{"title": "src/main/cli/settings.c:695 (betaflight 4.5.5)",
                          "url": "https://github.com/betaflight/betaflight/blob/4.5.5/src/main/cli/settings.c#L695",
                          "kind": "source"}]
    data = json.loads(r.content)
    assert data["results"][0]["details"][0]["source_url"].endswith("#L695")


@needs_index
def test_search_docs_cites_urls(tmp_path):
    r = run(registry(tmp_path).execute("search_docs", {"query": "rpm filter", "firmware": "betaflight", "limit": 3}))
    assert r.summary == "3 doc results" and r.sources and all(s["url"].startswith("https://") for s in r.sources)


@needs_index
def test_knowledge_status_hides_transcripts_when_disabled(tmp_path):
    r = run(registry(tmp_path).execute("knowledge_status", {}))
    data = json.loads(r.content)
    assert "transcripts" not in data and all(c["kind"] != "transcript" for c in data["chunks"])


@needs_index
@pytest.mark.skipif(not (SAMPLES / "blackbox" / "bf451_furyf4_btfl_003.bbl").is_file()
                    or not (paths.BIN / "blackbox_decode").is_file(), reason="sample log or decoder missing")
def test_blackbox_analysis_localizes_paths(tmp_path):
    reg = registry(tmp_path)
    file_id, d = reg.uploads.reserve()
    (d / "furyf4.bbl").write_bytes((SAMPLES / "blackbox" / "bf451_furyf4_btfl_003.bbl").read_bytes())
    reg.uploads.commit(file_id, "furyf4.bbl", 1, "blackbox")
    r = run(reg.execute("analyze_blackbox", {"file_id": file_id}))
    assert not r.is_error, r.content[:300]
    assert r.plots and all(p.startswith(f"/api/files/{file_id}/plots/") for p in r.plots)
    assert str(tmp_path) not in r.content and '"file":"furyf4.bbl"' in r.content
    assert r.summary.startswith("Blackbox log 1:")
    assert r.content.startswith('{"diagnosis":{"verdict":')  # the doctor's verdict leads, so truncation spares it
