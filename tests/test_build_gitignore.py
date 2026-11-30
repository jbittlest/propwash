"""The repo must be safe to publish: data, sample logs, transcripts, the index,
uploads and secrets stay out of git; the committed SITL fixtures stay in."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(shutil.which("git") is None or not (ROOT / ".git").exists(),
                                reason="needs git and a git checkout")


def _ignored(path: str) -> bool:
    # --no-index: judge by .gitignore alone, even once files are tracked.
    res = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", path],
                         capture_output=True, text=True, check=False)
    assert res.returncode in (0, 1), res.stderr
    return res.returncode == 0


@pytest.mark.parametrize("path", [
    "data/propwash.db",
    "data/samples/blackbox/LOG00001.BFL",
    "data/samples/ardupilot/00000042.BIN",
    "data/samples/cli/diff_all.txt",
    "data/sources/betaflight-4.5.5/src/main/cli/settings.c",
    "data/downloads/releases/betaflight__betaflight.json",
    "data/downloads/betaflight-sitl/4.5.5.json",
    "data/youtube/JoshuaBardwell/dQw4w9WgXcQ.json",
    "src/propwash/youtube.py",  # a private local caption fetcher, not part of propwash
    "data/uploads/0123456789abcdef0123456789abcdef/log.bbl",
    "data/build/bf-4.5.5/Makefile",
    "data/bin/blackbox_decode",
    "uploads/0123456789abcdef0123456789abcdef/log.bbl",
    # flight logs anywhere, in either case
    "tests/fixtures/LOG00001.BFL", "tests/data/btfl_001.bbl", "docs/00000042.BIN", "x/flight.bin",
    "x/log.ulg", "x/flight.tlog",
    ".env", ".env.local",
    ".venv/bin/python",
    "src/propwash/__pycache__/paths.cpython-312.pyc",
    "propwash.egg-info/PKG-INFO",
    "evals/results-2026-09-13.json",
    ".pytest_cache/v/cache/nodeids",
    ".ruff_cache/0.16.7/x",
    "node_modules/dompurify/package.json",
])
def test_private_and_generated_paths_are_ignored(path):
    assert _ignored(path)


@pytest.mark.parametrize("path", [
    "src/propwash/fixtures/betaflight-sitl/4.5.5.json",
    "src/propwash/build.py",
    "tests/test_build_gitignore.py",
    ".env.example",
    "README.md",
    "docs/web-design.md",
    "evals/questions.json",
    # only the top-level data dir is private; a directory called data elsewhere is ours
    "tests/data/expected.json",
    "src/propwash/web/static/data/boards.json",
])
def test_publishable_paths_are_not_ignored(path):
    assert not _ignored(path)


@pytest.mark.parametrize("name", ["data", "uploads"])
def test_symlinked_data_dir_is_ignored(tmp_path, name):
    """Moving the data dir to another disk and linking it back must not commit the link,
    whose blob is the absolute target path (username, disk layout)."""
    repo, elsewhere = tmp_path / "repo", tmp_path / "elsewhere"
    elsewhere.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    shutil.copy(ROOT / ".gitignore", repo / ".gitignore")
    (repo / name).symlink_to(elsewhere, target_is_directory=True)
    added = subprocess.run(["git", "-C", str(repo), "add", "-A", "--dry-run"],
                           capture_output=True, text=True, check=True).stdout
    assert added.splitlines() == ["add '.gitignore'"]
    assert subprocess.run(["git", "-C", str(repo), "check-ignore", "-q", name], check=False).returncode == 0


def test_nothing_private_would_be_committed():
    """What `git add -A` would pick up right now: no data dir, index, logs or transcripts."""
    res = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--others", "--cached",
                          "--exclude-standard"], capture_output=True, text=True, check=True)
    files = res.stdout.splitlines()
    bad = [f for f in files if f.startswith(("data/", "uploads/")) or "/youtube/" in f
           or re.search(r"\.(db|sqlite3?|bbl|bfl|bin|ulg|tlog)$", f, re.IGNORECASE) or Path(f).name == ".env"]
    assert not bad, bad


def _publishable_files() -> list[str]:
    res = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--others", "--cached", "--exclude-standard"],
                         capture_output=True, text=True, check=True)
    return res.stdout.splitlines()


def test_nothing_published_depends_on_the_private_caption_fetcher():
    """src/propwash/youtube.py may exist in a maintainer's checkout but is never committed:
    no committed code may import it, and its yt-dlp is not a dependency."""
    files = _publishable_files()
    assert "src/propwash/youtube.py" not in files
    uses = re.compile(r"propwash\.youtube|from \.+ import youtube|from \.+youtube import|import yt_dlp|\byt[-_]dlp\b")
    this = Path(__file__).resolve().relative_to(ROOT).as_posix()
    offenders = [f for f in files if f != this and f.endswith((".py", ".toml", ".lock", ".sh", ".yml", ".yaml",
                                                               ".json", "Dockerfile"))
                 and (ROOT / f).is_file() and uses.search((ROOT / f).read_text(errors="replace"))]
    assert not offenders, offenders
