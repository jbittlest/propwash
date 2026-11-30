"""PROPWASH_DATA is one absolute dir for every consumer, whatever form it is given in."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from propwash import paths

SRC = Path(paths.__file__).resolve().parents[1]  # wherever this propwash was imported from


def _dirs(cwd: Path, **env: str) -> list[str]:
    """paths.DATA and bf_sitl.BUILD in a fresh interpreter: both are fixed at import."""
    code = "from propwash import paths; from propwash.ingest import bf_sitl; print(paths.DATA); print(bf_sitl.BUILD)"
    res = subprocess.run([sys.executable, "-c", code], cwd=cwd, capture_output=True, text=True, check=True,
                         env={**os.environ, "PYTHONPATH": str(SRC), **env})
    return res.stdout.split("\n")[:2]


def test_tilde_is_expanded(tmp_path):
    """An env file, compose or systemd pass ~ through as-is."""
    home, cwd = tmp_path / "home", tmp_path / "cwd"
    home.mkdir()
    cwd.mkdir()
    data, build = _dirs(cwd, HOME=str(home), PROPWASH_DATA="~/pwdata")
    assert data == str((home / "pwdata").resolve())
    assert build == str((home / "pwdata" / "build").resolve())
    assert (home / "pwdata" / "sources").is_dir()
    assert not (cwd / "~").exists()


def test_relative_value_is_made_absolute(tmp_path):
    """The SITL tooling runs make and the binary from other working dirs."""
    data, build = _dirs(tmp_path, PROPWASH_DATA="./rel/../pwdata ")
    assert data == str((tmp_path / "pwdata").resolve())
    assert Path(build).is_absolute()


def test_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert paths.data_dir("~/x") == (tmp_path / "x").resolve()
    monkeypatch.chdir(tmp_path)
    assert paths.data_dir("a/../b") == (tmp_path / "b").resolve()
    default = paths.data_dir(None)
    assert default.is_absolute() and paths.data_dir("") == paths.data_dir("  ") == default
