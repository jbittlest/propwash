"""fetch.py without gh or the network: GitHub release pagination, auth, rate limits, git,
and clones of a local stand-in for GitHub (links, failed refreshes)."""

from __future__ import annotations

import json
import shutil
import subprocess
import types

import httpx
import pytest

from propwash import fetch

API = "https://api.github.com/repos/"
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _rel(tag: str, name: str | None = None, body: str | None = "notes " * 10) -> dict:
    return {"tag_name": tag, "name": name, "published_at": "2026-01-02T03:04:05Z",
            "prerelease": tag.endswith("rc"), "html_url": f"https://github.com/x/y/releases/tag/{tag}",
            "body": body, "author": {"login": "someone"}, "assets": []}


def _pages(slug: str, pages: list[list[dict]]):
    """A handler serving `pages` for one repo, linked the way GitHub links them."""
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/repos/{slug}/releases"
        assert request.url.params["per_page"] == "100"
        page = int(request.url.params.get("page", "1"))
        headers = {}
        if page < len(pages):
            nxt = f"{API}{slug}/releases?per_page=100&page={page + 1}"
            last = f"{API}{slug}/releases?per_page=100&page={len(pages)}"
            headers["Link"] = f'<{nxt}>; rel="next", <{last}>; rel="last"'
        return httpx.Response(200, json=pages[page - 1], headers=headers)
    return handler


def test_fetch_releases_follows_link_header():
    pages = [[_rel(f"v1.{i}") for i in range(100)], [_rel("v0.9"), _rel("v0.8rc", body=None)]]
    seen: list[str] = []
    handler = _pages("betaflight/betaflight", pages)

    def spy(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return handler(request)

    with httpx.Client(transport=httpx.MockTransport(spy)) as client:
        out = fetch.fetch_releases(client, "betaflight/betaflight")
    assert len(out) == 102 and len(seen) == 2
    assert seen[1].endswith("page=2")
    assert out[0] == {"body": "notes " * 10, "date": "2026-01-02T03:04:05Z", "name": "v1.0",
                      "prerelease": False, "tag": "v1.0",
                      "url": "https://github.com/x/y/releases/tag/v1.0"}
    assert out[-1]["body"] == "" and out[-1]["prerelease"] is True  # null body -> ""


def test_release_name_falls_back_to_tag():
    assert fetch._release(_rel("v2.0", name=None))["name"] == "v2.0"
    assert fetch._release(_rel("v2.0", name="Big one"))["name"] == "Big one"


@pytest.mark.parametrize("token", [None, "test-token-123"])
def test_authorization_only_when_token_set(monkeypatch, token):
    if token:
        monkeypatch.setenv("GITHUB_TOKEN", token)
    else:
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth.append(request.headers.get("Authorization"))
        return httpx.Response(200, json=[_rel("v1")])

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        fetch.fetch_releases(client, "EdgeTX/edgetx")
    assert auth == [f"Bearer {token}" if token else None]
    assert fetch._github_headers("https://example.com/x").get("Authorization") is None


def test_download_releases_writes_the_gh_format(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch, "RELEASE_REPOS", ["EdgeTX/edgetx"])
    with httpx.Client(transport=httpx.MockTransport(_pages("EdgeTX/edgetx", [[_rel("v2.12.4")]]))) as c:
        fetch.download_releases(c, tmp_path)
    text = (tmp_path / "EdgeTX__edgetx.json").read_text()
    rows = json.loads(text)
    assert text == json.dumps(rows, indent=1, sort_keys=True)
    assert list(rows[0]) == ["body", "date", "name", "prerelease", "tag", "url"]


@pytest.mark.parametrize("status,headers", [
    (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "9999999999"}),
    (429, {"retry-after": "60"}),
])
def test_rate_limit_warns_and_stops_without_raising(tmp_path, monkeypatch, capsys, status, headers):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(status, json={"message": "API rate limit exceeded"}, headers=headers)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        fetch.download_releases(client, tmp_path)
    err = capsys.readouterr().err
    assert "rate limit" in err and "GITHUB_TOKEN" in err
    assert len(calls) == 1  # every later repo would be refused too
    assert not list(tmp_path.glob("*.json"))


def test_plain_403_is_not_a_rate_limit():
    r = httpx.Response(403, json={"message": "Resource not accessible"},
                       headers={"x-ratelimit-remaining": "4999"})
    assert fetch._rate_limit(r) is None


def test_one_failing_repo_does_not_stop_the_others(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fetch, "RELEASE_REPOS", ["gone/repo", "EdgeTX/edgetx"])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/repos/gone/"):
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(200, json=[_rel("v1")])

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        fetch.download_releases(client, tmp_path)
    assert (tmp_path / "EdgeTX__edgetx.json").exists()
    assert not (tmp_path / "gone__repo.json").exists()
    assert "gone/repo" in capsys.readouterr().err


def test_existing_release_files_are_not_refetched(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch, "RELEASE_REPOS", ["EdgeTX/edgetx"])
    (tmp_path / "EdgeTX__edgetx.json").write_text("[]")

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        fetch.download_releases(client, tmp_path)


def test_fetch_all_without_git_is_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch, "SOURCES", tmp_path)
    monkeypatch.setattr(fetch.shutil, "which", lambda name: None)
    with pytest.raises(fetch.FetchError, match="git was not found"):
        fetch.fetch_all(["betaflight-4.5.5"])


def test_git_vanishing_mid_run_is_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch, "SOURCES", tmp_path)

    def no_git(*a, **k):
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", no_git)
    with pytest.raises(fetch.FetchError, match="git was not found"):
        fetch.clone(fetch.Repo("x", "o/x", "main"))
    assert not (tmp_path / "x").exists() and not (tmp_path / "x.partial").exists()


@pytest.mark.parametrize("version,ok", [
    ("git version 2.17.1", False),  # Ubuntu 18.04: no `git sparse-checkout`
    ("git version 2.24.4", False),
    ("git version 2.25.1", True),  # Ubuntu 20.04
    ("git version 2.34.1", True),  # Ubuntu 22.04: `set` passes --no-cone through as a pattern
    ("git version 2.39.2.windows.1", True),
    ("git version 2.50.1 (Apple Git-155)", True),
    ("something unexpected", True),  # unparseable: let git itself decide
])
def test_git_version_floor(tmp_path, monkeypatch, version, ok):
    monkeypatch.setattr(fetch, "SOURCES", tmp_path)
    monkeypatch.setattr(fetch.shutil, "which", lambda name: "/usr/bin/git")
    calls: list[list[str]] = []

    def fake_run(cmd, *a, **k):
        calls.append(cmd)
        if cmd == ["git", "--version"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=version + "\n", stderr="")
        raise AssertionError(f"unexpected {cmd}")

    monkeypatch.setattr(fetch.subprocess, "run", fake_run)
    if ok:
        fetch._check_git()
    else:
        with pytest.raises(fetch.FetchError, match="too old"):
            fetch.fetch_all(["betaflight-4.5.5"])
        assert calls == [["git", "--version"]]  # refused before cloning anything


# ------------------------------------------------------------------ clones of a local "GitHub"

def _git(*args: str, cwd=None) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                    *args], cwd=cwd, check=True, capture_output=True, text=True)


@pytest.fixture
def upstream(tmp_path, monkeypatch):
    """o/docs on a file:// GitHub: nested docs, a file outside the sparse set, and a link
    to a secret outside the repo, as a hostile upstream commit would add."""
    secret = tmp_path / "outside-secret.txt"
    secret.write_text("ANTHROPIC_API_KEY=sk-ant-CANARY-not-a-real-key\n")
    work = tmp_path / "work"
    (work / "docs" / "sub").mkdir(parents=True)
    _git("init", "-q", str(work))
    _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=work)
    (work / "docs" / "a.md").write_text("# A\n")
    (work / "docs" / "sub" / "b.md").write_text("# B\n")
    (work / "top.txt").write_text("outside the sparse set\n")
    (work / "docs" / "troubleshooting.md").symlink_to(secret)
    _git("add", "-A", cwd=work)
    _git("commit", "-qm", "docs", cwd=work)
    bare = tmp_path / "gh" / "o" / "docs.git"
    _git("clone", "-q", "--bare", str(work), str(bare))
    _git("config", "uploadpack.allowFilter", "true", cwd=bare)  # what GitHub does for --filter
    monkeypatch.setattr(fetch, "GH", (tmp_path / "gh").as_uri() + "/")
    monkeypatch.setattr(fetch, "SOURCES", tmp_path / "sources")
    return types.SimpleNamespace(work=work, bare=bare, secret=secret, gone=(tmp_path / "gone").as_uri() + "/")


def _files(d) -> list[str]:
    return sorted(p.relative_to(d).as_posix() for p in d.rglob("*")
                  if ".git" not in p.relative_to(d).parts and not p.is_dir())


@needs_git
@pytest.mark.parametrize("sparse,expected", [
    (["/docs/**/*.md"], ["docs/a.md", "docs/sub/b.md", "docs/troubleshooting.md"]),
    ([], ["docs/a.md", "docs/sub/b.md", "docs/troubleshooting.md", "top.txt"]),  # like elrs-targets
])
def test_clone_writes_links_as_plain_files(upstream, sparse, expected):
    repo = fetch.Repo("docs", "o/docs", "main", sparse)
    fetch.clone(repo)
    assert _files(repo.dir) == expected
    link = repo.dir / "docs" / "troubleshooting.md"
    assert not link.is_symlink()
    assert link.read_text() == str(upstream.secret)  # the link's target path, not the secret
    cfg = subprocess.run(["git", "-C", str(repo.dir), "config", "core.symlinks"],
                         capture_output=True, text=True, check=False).stdout.strip()
    assert cfg == "false"  # saved in the clone, so later checkouts behave the same


@needs_git
def test_failed_refresh_keeps_the_working_copy(upstream, monkeypatch, capsys):
    repo = fetch.Repo("docs", "o/docs", "main", ["/docs/**/*.md"])
    monkeypatch.setattr(fetch, "REPOS", [repo])
    fetch.clone(repo)
    monkeypatch.setattr(fetch, "GH", upstream.gone)  # offline, repo gone, tag deleted...
    with pytest.raises(subprocess.CalledProcessError):
        fetch.clone(repo, force=True)
    assert (repo.dir / "docs" / "a.md").read_text() == "# A\n"
    fetch.fetch_all(["docs"], force=True)
    assert "kept the existing copy" in capsys.readouterr().err
    assert (repo.dir / "docs" / "a.md").read_text() == "# A\n"
    assert sorted(p.name for p in repo.dir.parent.iterdir()) == ["docs"]  # no .partial/.old left


@needs_git
def test_refresh_replaces_the_clone(upstream):
    repo = fetch.Repo("docs", "o/docs", "main", ["/docs/**/*.md"])
    fetch.clone(repo)
    (upstream.work / "docs" / "a.md").write_text("# A, revised\n")
    _git("commit", "-qam", "revise", cwd=upstream.work)
    _git("push", "-q", str(upstream.bare), "main", cwd=upstream.work)
    fetch.clone(repo)  # without force an existing clone is left alone
    assert (repo.dir / "docs" / "a.md").read_text() == "# A\n"
    fetch.clone(repo, force=True)
    assert (repo.dir / "docs" / "a.md").read_text() == "# A, revised\n"
    assert sorted(p.name for p in repo.dir.parent.iterdir()) == ["docs"]


@needs_git
def test_refresh_interrupted_between_renames_is_recovered(upstream, monkeypatch):
    repo = fetch.Repo("docs", "o/docs", "main", ["/docs/**/*.md"])
    fetch.clone(repo)
    repo.dir.rename(repo.dir.with_name("docs.old"))  # killed after moving the old copy aside
    monkeypatch.setattr(fetch, "GH", upstream.gone)
    fetch.clone(repo)  # restores the old copy instead of needing the network
    assert (repo.dir / "docs" / "a.md").read_text() == "# A\n"
    assert sorted(p.name for p in repo.dir.parent.iterdir()) == ["docs"]
