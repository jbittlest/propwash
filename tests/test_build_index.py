"""Index build portability: SITL fixture precedence, index_ready, opt-in transcripts,
contained board failures, platform-aware SITL make flags."""

from __future__ import annotations

import json
import sqlite3
import types

import pytest

from propwash import build, db
from propwash.ingest import betaflight, bf_sitl, transcripts


def _harvest(version: str, **params) -> dict:
    return {"version": version, "params": {k: {"default": v, "scope": "master"} for k, v in params.items()},
            "dump_all": ""}


@pytest.fixture
def harvest_dirs(tmp_path, monkeypatch):
    fresh, fixtures = tmp_path / "downloads", tmp_path / "fixtures"
    fresh.mkdir()
    fixtures.mkdir()
    monkeypatch.setattr(bf_sitl, "OUT", fresh)
    monkeypatch.setattr(bf_sitl, "FIXTURE_DIR", fixtures)
    betaflight._sitl.cache_clear()
    yield fresh, fixtures
    betaflight._sitl.cache_clear()


def test_fresh_harvest_beats_fixture(harvest_dirs):
    fresh, fixtures = harvest_dirs
    (fixtures / "1.0.json").write_text(json.dumps(_harvest("1.0", a="fixture")))
    (fixtures / "2.0.json").write_text(json.dumps(_harvest("2.0", a="fixture")))
    (fresh / "2.0.json").write_text(json.dumps(_harvest("2.0", a="fresh")))
    paths = bf_sitl.harvest_paths()
    assert paths == {"1.0": fixtures / "1.0.json", "2.0": fresh / "2.0.json"}
    assert bf_sitl.load_harvest("2.0")["params"]["a"]["default"] == "fresh"
    assert bf_sitl.load_harvest("1.0")["params"]["a"]["default"] == "fixture"
    assert bf_sitl.load_harvest("3.0") is None
    rows = {(r["version"], r["name"]): r["default_value"] for r in bf_sitl.sitl_rows()}
    assert rows == {("1.0", "a"): "fixture", ("2.0", "a"): "fresh"}


def test_truncated_fresh_harvest_falls_back_to_fixture(harvest_dirs):
    fresh, fixtures = harvest_dirs
    (fixtures / "2.0.json").write_text(json.dumps(_harvest("2.0", a="fixture")))
    (fresh / "2.0.json").write_text('{"version": "2.0", "par')
    assert bf_sitl.load_harvest("2.0")["params"]["a"]["default"] == "fixture"


def test_betaflight_validation_reads_harvests_through_precedence(harvest_dirs):
    _, fixtures = harvest_dirs
    (fixtures / "9.9.json").write_text(json.dumps(_harvest("9.9", gyro_lpf1_static_hz="250")))
    assert betaflight._sitl("9.9") == {"gyro_lpf1_static_hz": {"default": "250", "scope": "master"}}
    assert betaflight._sitl("0.1") is None


def test_committed_fixtures_cover_the_sitl_versions():
    """The fixtures are what a fresh install validates Betaflight defaults against."""
    files = sorted(p.stem for p in bf_sitl.FIXTURE_DIR.glob("*.json"))
    assert files == ["2025.12.5", "2026.6.1", "2026.6.2", "4.4.3", "4.5.5"]
    for v in files:
        data = json.loads((bf_sitl.FIXTURE_DIR / f"{v}.json").read_text())
        assert data["version"] == v and len(data["params"]) >= 200
        assert v in data["firmware_banner"]


def _db(path, firmwares: list[str]) -> None:
    with db.session(path) as con:
        db.upsert_params(con, [{"firmware": fw, "version": "1", "name": f"{fw}_x"} for fw in firmwares])


def test_index_ready(tmp_path):
    missing = tmp_path / "none.db"
    assert build.index_ready(missing) is False
    assert not missing.exists()  # checking must not create it
    partial = tmp_path / "partial.db"
    _db(partial, ["betaflight", "inav"])
    assert build.index_ready(partial) is False
    full = tmp_path / "full.db"
    _db(full, ["betaflight", "inav", "ardupilot"])
    assert build.index_ready(full) is True
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"not a database" * 100)
    assert build.index_ready(junk) is False
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()
    assert build.index_ready(empty) is False


@pytest.fixture
def temp_index(tmp_path, monkeypatch):
    path = tmp_path / "index.db"
    ready = build.index_ready
    monkeypatch.setattr(build, "DB_PATH", path)
    monkeypatch.setattr(build, "session", lambda: db.session(path))
    monkeypatch.setattr(build, "index_ready", lambda: ready(path))
    monkeypatch.setattr(transcripts, "DATA", tmp_path / "data")
    return path


@pytest.mark.parametrize("value", [None, "0", "false", ""])
def test_transcripts_step_is_off_by_default(temp_index, monkeypatch, capsys, value):
    if value is None:
        monkeypatch.delenv("PROPWASH_ENABLE_TRANSCRIPTS", raising=False)
    else:
        monkeypatch.setenv("PROPWASH_ENABLE_TRANSCRIPTS", value)
    build.build(["transcripts"])
    assert "transcripts: skipped" in capsys.readouterr().out
    with db.session(temp_index) as con:
        assert con.execute("SELECT name FROM sqlite_master WHERE name='indexed_videos'").fetchone() is None


def test_transcripts_step_with_nothing_fetched(temp_index, monkeypatch, capsys):
    monkeypatch.setenv("PROPWASH_ENABLE_TRANSCRIPTS", "1")
    build.build(["transcripts"])
    assert "transcripts: +0 videos" in capsys.readouterr().out


def test_transcripts_step_indexes_and_skips_half_written_files(temp_index, monkeypatch, tmp_path):
    monkeypatch.setenv("PROPWASH_ENABLE_TRANSCRIPTS", "1")
    root = tmp_path / "data" / "youtube" / transcripts.DEFAULT_CHANNEL
    root.mkdir(parents=True)
    (root / "_index.json").write_text("[]")
    (root / "abc.json").write_text(json.dumps({
        "id": "abc", "title": "Filters", "upload_date": "20240102", "kind": "video",
        "segments": [{"t": 0.0, "text": "beta flight dynamic notch " * 5}]}))
    (root / "def.json").write_text('{"id": "def", "tit')
    build.build(["transcripts"])
    with db.session(temp_index) as con:
        assert [r[0] for r in con.execute("SELECT id FROM indexed_videos")] == ["abc"]
        assert "Betaflight" in con.execute("SELECT body FROM chunks WHERE kind='transcript'").fetchone()[0]


def test_default_build_leaves_transcripts_out(monkeypatch):
    monkeypatch.delenv("PROPWASH_ENABLE_TRANSCRIPTS", raising=False)
    ran: list[str] = []
    for step in ("params", "boards", "docs", "transcripts"):
        monkeypatch.setattr(build, f"_{step}", lambda con, s=step: ran.append(s))
    monkeypatch.setattr(build, "session", lambda: db.session(":memory:"))
    monkeypatch.setattr(build, "index_ready", lambda: True)
    build.build()
    assert ran == ["params", "boards", "docs"]
    monkeypatch.setenv("PROPWASH_ENABLE_TRANSCRIPTS", "1")
    ran.clear()
    build.build()
    assert ran == ["params", "boards", "docs", "transcripts"]


def test_unknown_step():
    with pytest.raises(build.UnknownStep, match="bogus"):
        build.build(["bogus"])


def test_readiness_rule():
    assert build.covers_all_firmwares(["ardupilot", "inav", "betaflight", "px4"])
    assert build.covers_all_firmwares({"betaflight": ["4.5.5"], "inav": [], "ardupilot": []})
    assert not build.covers_all_firmwares(["ardupilot"])  # a partial index is not ready
    assert not build.covers_all_firmwares([])


@pytest.fixture
def fake_params(monkeypatch):
    """Point the params step at canned rows per firmware instead of the real parsers."""
    from propwash.ingest import ardupilot, bf_reference, inav

    monkeypatch.setattr(bf_reference, "enrich", lambda rows: {
        "descriptions": 0, "defaults_from_docs": 0, "static_agree": 0, "static_disagree": []})

    def rows(fw: str, names: list[str]) -> list[dict]:
        return [{"firmware": fw, "version": "1", "name": n} for n in names]

    def use(betaflight: list[str], inav_names: list[str], ardupilot_names: list[str]) -> None:
        monkeypatch.setattr(inav, "all_params", lambda: rows("inav", inav_names))
        monkeypatch.setattr(ardupilot, "all_params", lambda: rows("ardupilot", ardupilot_names))
        monkeypatch.setattr(build, "_optional", lambda name: types.SimpleNamespace(
            all_params=lambda: rows("betaflight", betaflight)))
    return use


def _stored(path) -> set[tuple[str, str]]:
    with db.session(path) as con:
        return {(r["firmware"], r["name"]) for r in con.execute("SELECT firmware, name FROM params")}


def test_params_line_counts_rows_stored(temp_index, fake_params, capsys):
    fake_params(["a"], ["x"], ["P", "P", "P"])  # INSERT OR REPLACE merges the repeats
    build.build(["params"])
    out = capsys.readouterr().out
    assert "ardupilot: 3 rows parsed" in out
    assert "params: 3 settings stored (betaflight 1, inav 1, ardupilot 1)" in out


def test_firmware_without_settings_keeps_the_previous_ones(temp_index, fake_params, capsys):
    fake_params(["a", "b"], ["x"], ["P"])
    build.build(["params"])
    fake_params([], ["y"], ["Q"])  # e.g. the Betaflight clones are missing
    build.build(["params"])
    out = capsys.readouterr().out
    assert "no betaflight settings" in out and "keeping the 2 from the previous build" in out
    assert _stored(temp_index) == {("betaflight", "a"), ("betaflight", "b"), ("inav", "y"), ("ardupilot", "Q")}
    assert "index not ready" not in out


def test_first_build_without_a_firmware_says_so(temp_index, fake_params, capsys):
    fake_params([], ["x"], ["P"])
    build.build(["params"])
    out = capsys.readouterr().out
    assert "no betaflight settings: are its sources fetched?" in out and "keeping" not in out
    assert "index not ready" in out


def test_boards_line_counts_boards_stored(temp_index, monkeypatch, capsys):
    rows = [{"firmware": "ardupilot", "name": "CubeOrange"}] * 2 + [{"firmware": "betaflight", "name": "X"}]
    monkeypatch.setattr(build, "_optional", lambda name: types.SimpleNamespace(
        all_boards=lambda: rows, board_chunks=list))
    build.build(["boards"])
    assert "boards: 2 boards, 0 chunks" in capsys.readouterr().out


def test_board_failure_keeps_previous_boards(temp_index, monkeypatch, capsys):
    with db.session(temp_index) as con:
        db.upsert_boards(con, [{"firmware": "ardupilot", "name": "CubeOrange"}])

    def explode():
        raise RuntimeError("git cat-file: could not fetch blob")

    fake = types.SimpleNamespace(all_boards=explode, board_chunks=list)
    monkeypatch.setattr(build, "_optional", lambda name: fake)
    build.build(["boards"])
    assert "boards: FAILED (RuntimeError: git cat-file" in capsys.readouterr().out
    with db.session(temp_index) as con:
        assert [r["name"] for r in con.execute("SELECT name FROM boards")] == ["CubeOrange"]


def test_sitl_make_flags_are_platform_aware():
    linux = " ".join(bf_sitl.make_overrides("linux"))
    mac = " ".join(bf_sitl.make_overrides("darwin"))
    assert "TARGET=SITL" in linux and "TARGET=SITL" in mac
    for apple_only in ("LD_FLAGS", "-dead_strip", "-no_fixup_chains", "-Wno-unknown-warning-option",
                       "-Wno-deprecated-ofast", "OPTIMISATION_BASE"):
        assert apple_only not in linux
        assert apple_only in mac


def test_sitl_source_patches_are_macos_only(tmp_path):
    rel, old, new = bf_sitl.PATCHES[0]
    f = tmp_path / rel
    f.parent.mkdir(parents=True)
    f.write_text(old)
    bf_sitl.patch(tmp_path, platform="linux")
    assert f.read_text() == old
    bf_sitl.patch(tmp_path, platform="darwin")
    assert f.read_text() == new
