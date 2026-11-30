"""Fetch the primary sources propwash is grounded in.

Everything here is authoritative: firmware source at release tags, the
projects' own docs and wikis, board definitions, and machine-generated
parameter metadata. Clones are shallow and sparse so the whole set stays
a few hundred megabytes.

Needs only git (2.25+, the first with `git sparse-checkout`) and HTTPS. Release
notes come from the GitHub REST API: unauthenticated that allows 60 requests an
hour, which a full fetch stays well under; set GITHUB_TOKEN to lift it. A rate
limit or an unreachable host is reported and skipped, never fatal: rerunning
fetch picks up whatever is still missing.

Upstream trees are data, not code we trust: clones check links out as plain files
(see clone()), so nothing outside the clone can end up in the index.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .paths import DOWNLOADS, SOURCES

GH = "https://github.com/"
GH_API = "https://api.github.com/"


class FetchError(RuntimeError):
    """A problem the user has to fix (e.g. git missing); the message says how."""


@dataclass
class Repo:
    key: str
    slug: str
    ref: str
    sparse: list[str] = field(default_factory=list)  # empty = whole tree

    @property
    def dir(self) -> Path:
        return SOURCES / self.key


# The newest release of each line (a pilot on 4.2.5 gets 4.2.11's table), and 2026.6.1, kept beside
# 2026.6.2 because its simulator harvest verifies it. Oldest first.
BF_VERSIONS = ["3.5.7", "4.0.6", "4.1.7", "4.2.11", "4.3.2", "4.4.3", "4.5.5", "2025.12.5", "2026.6.1", "2026.6.2"]
INAV_VERSIONS = ["2.6.1", "3.0.2", "4.1.0", "5.1.0", "6.1.1", "7.1.2", "8.0.1", "9.1.0"]
# ArduPilot's versioned parameter metadata (autotest.ardupilot.org/Parameters/versioned) starts at 4.1.
AP_PARAM_VERSIONS = {"Copter": ["stable-4.1.6", "stable-4.2.4", "stable-4.3.8", "stable-4.4.4", "stable-4.5.7",
                                "stable-4.6.3", "stable-4.7.1"],
                     "Plane": ["stable-4.1.7", "stable-4.2.2", "stable-4.3.8", "stable-4.4.4", "stable-4.5.7",
                               "stable-4.6.3", "stable-4.7.1"],
                     "Rover": ["stable-4.1.5", "stable-4.2.3", "stable-4.4.0", "stable-4.5.7", "stable-4.6.3",
                               "stable-4.7.1"]}

REPOS: list[Repo] = [
    *[Repo(f"betaflight-{v}", "betaflight/betaflight", v, ["/src/main/", "/src/platform/"]) for v in BF_VERSIONS],
    Repo("betaflight-config", "betaflight/config", "master", ["/configs/**/config.h", "/Manufacturers.md"]),
    Repo("betaflight-docs", "betaflight/betaflight.com", "master", ["/docs/**/*.md", "/docs/**/*.mdx"]),
    Repo("betaflight-presets", "betaflight/firmware-presets", "master", ["/presets/"]),
    Repo("betaflight-wiki", "betaflight/betaflight.wiki", "master", ["/*.md"]),
    *[Repo(f"inav-{v}", "iNavFlight/inav", v, ["/src/main/", "/docs/**/*.md"]) for v in INAV_VERSIONS],
    Repo("inav-wiki", "iNavFlight/inav.wiki", "master", ["/*.md"]),
    Repo("ardupilot", "ArduPilot/ardupilot", "master", [
        "/libraries/AP_HAL_ChibiOS/hwdef/**/hwdef.dat",
        "/libraries/AP_HAL_ChibiOS/hwdef/**/README.md",
        "/libraries/AP_HAL_ChibiOS/hwdef/**/defaults.parm",
        "/libraries/AP_HAL_ChibiOS/hwdef/**/*.inc",
        "/libraries/AP_HAL_ChibiOS/hwdef/include/*",
        "/ArduCopter/*.cpp", "/ArduCopter/*.h",
        "/ArduPlane/*.cpp", "/ArduPlane/*.h",
        "/Rover/*.cpp", "/Rover/*.h",
        "/libraries/**/*.cpp", "/libraries/**/*.h",
    ]),
    Repo("ardupilot-wiki", "ArduPilot/ardupilot_wiki", "master", [
        "/common/source/docs/*.rst", "/copter/source/docs/*.rst",
        "/plane/source/docs/*.rst", "/rover/source/docs/*.rst",
    ]),
    Repo("elrs-docs", "ExpressLRS/Docs", "master", ["/docs/**/*.md"]),
    Repo("elrs-targets", "ExpressLRS/targets", "master", []),
    Repo("edgetx-manual", "EdgeTX/edgetx-user-manual", "2.12", ["/**/*.md"]),
    Repo("bluejay", "bird-sanctuary/bluejay", "main", ["/*.md", "/docs/**/*.md"]),
    Repo("am32", "am32-firmware/AM32", "main", ["/*.md", "/Inc/targets.h"]),
    Repo("hdzero-docs", "hd-zero/hdzero-docs", "main", ["/docs/**/*.md", "/*.md"]),
]

RELEASE_REPOS = ["betaflight/betaflight", "iNavFlight/inav", "ExpressLRS/ExpressLRS",
                 "EdgeTX/edgetx", "ArduPilot/ardupilot"]

MIN_GIT = (2, 25)  # the first with `git sparse-checkout`
_NO_GIT = (f"git was not found on PATH. propwash fetch clones the firmware sources with git "
           f"({MIN_GIT[0]}.{MIN_GIT[1]} or newer). Install it (Debian/Ubuntu: apt-get install git; "
           "macOS: xcode-select --install or brew install git) and run fetch again.")


def _check_git() -> None:
    """Fail before cloning anything: with no git, or one too old for `git sparse-checkout`,
    every clone would fail and the build would quietly lack Betaflight and iNav."""
    if shutil.which("git") is None:
        raise FetchError(_NO_GIT)
    try:
        out = subprocess.run(["git", "--version"], capture_output=True, text=True, check=False).stdout.strip()
    except OSError as e:
        raise FetchError(_NO_GIT) from e
    if (m := re.search(r"(\d+)\.(\d+)", out)) and (int(m[1]), int(m[2])) < MIN_GIT:
        raise FetchError(f"{out} is too old: propwash fetch needs git {MIN_GIT[0]}.{MIN_GIT[1]} or "
                         "newer for sparse checkouts. Install a newer git (older Ubuntu: "
                         "ppa:git-core/ppa; Debian: backports) or use the Docker image, then run fetch again.")


def _git(*args: str, cwd: Path | None = None) -> None:
    # Never wait on a credential prompt: every repo here is public.
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        subprocess.run(["git", *args], cwd=cwd, check=True, env=env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    except FileNotFoundError as e:
        raise FetchError(_NO_GIT) from e


def clone(repo: Repo, force: bool = False) -> None:
    """Shallow, usually sparse, clone of repo.ref into repo.dir.

    The clone is made beside the target and swapped in only once complete, so an
    interrupted clone is never mistaken for a finished one, and a refresh that fails
    (offline, tag gone) keeps the working copy.

    core.symlinks=false (saved in the clone, so the sparse checkout honours it too)
    writes each link as a plain file holding its target path. The index build reads
    these trees, and a link in an upstream docs repo pointing at, say,
    /proc/self/environ would otherwise put this machine's secrets in a public index.
    """
    tmp, old = (repo.dir.with_name(repo.dir.name + s) for s in (".partial", ".old"))
    if not repo.dir.exists() and old.exists():  # a refresh died between its two renames
        old.rename(repo.dir)
    if repo.dir.exists() and not force:
        return
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.rmtree(old, ignore_errors=True)
    url = f"{GH}{repo.slug}.git"
    no_links = ("--config", "core.symlinks=false")
    try:
        if repo.sparse:
            _git("clone", "--quiet", "--depth", "1", "--branch", repo.ref, "--filter=blob:none",
                 "--no-checkout", *no_links, url, str(tmp))
            # git 2.35+ parses --no-cone (2.37+ needs it); 2.25-2.34 keep unknown options as
            # patterns, so there it is one more non-cone pattern that matches nothing.
            _git("sparse-checkout", "set", "--no-cone", *repo.sparse, cwd=tmp)
            _git("checkout", "--quiet", repo.ref, cwd=tmp)
        else:
            _git("clone", "--quiet", "--depth", "1", "--branch", repo.ref, *no_links, url, str(tmp))
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    if repo.dir.exists():
        repo.dir.rename(old)
    tmp.rename(repo.dir)
    shutil.rmtree(old, ignore_errors=True)


def _write(path: Path, data: bytes) -> None:
    # Existing files are skipped on the next run, so a half-written one must never exist.
    tmp = path.with_name(path.name + ".partial")
    tmp.write_bytes(data)
    tmp.replace(path)


def download_ardupilot_metadata(client: httpx.Client) -> None:
    base = "https://autotest.ardupilot.org"
    jobs = [(f"{base}/Parameters/versioned/{vehicle}/{v}/apm.pdef.xml",
             DOWNLOADS / "ardupilot-params" / f"{vehicle}-{v.removeprefix('stable-')}.xml")
            for vehicle, versions in AP_PARAM_VERSIONS.items() for v in versions]
    jobs += [(f"{base}/LogMessages/{vehicle}/LogMessages.xml",
              DOWNLOADS / "ardupilot-logmessages" / f"{vehicle}.xml")
             for vehicle in ("Copter", "Plane", "Rover")]
    for url, out in jobs:
        if out.exists():
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            r = client.get(url)
            r.raise_for_status()
        except httpx.HTTPError as e:
            print(f"  ! {url}: {e}", file=sys.stderr)
            continue
        _write(out, r.content)
        print(f"[fetch] {out.relative_to(DOWNLOADS)}", flush=True)


# ------------------------------------------------------------------ releases

class RateLimited(RuntimeError):
    """GitHub asked us to back off; every further request would be refused too."""


def _github_headers(url: str) -> dict[str, str]:
    h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
         "User-Agent": "propwash"}
    if (token := os.environ.get("GITHUB_TOKEN")) and url.startswith(GH_API):
        h["Authorization"] = f"Bearer {token}"
    return h


def _rate_limit(r: httpx.Response) -> str | None:
    """A readable reason when the response is a primary or secondary rate limit."""
    if r.status_code not in (403, 429):
        return None
    remaining, reset = r.headers.get("x-ratelimit-remaining"), r.headers.get("x-ratelimit-reset")
    retry_after = r.headers.get("retry-after")
    if r.status_code == 403 and remaining != "0" and retry_after is None \
            and "rate limit" not in r.text.lower():
        return None  # a plain 403 (e.g. a token without access) is not a rate limit
    if retry_after and retry_after.isdigit():
        when = f"retry in {int(retry_after)} s"
    elif reset and reset.isdigit():
        when = f"resets in {max(0, int(reset) - int(time.time())) // 60 + 1} min"
    else:
        when = "retry later"
    hint = "" if os.environ.get("GITHUB_TOKEN") else "; set GITHUB_TOKEN to raise the limit"
    return f"GitHub API rate limit ({when}{hint})"


def _release(r: dict) -> dict:
    # The record the old `gh api --jq` filter produced (gh printed keys sorted).
    return {"body": r.get("body") or "", "date": r.get("published_at"),
            "name": r.get("name") or r.get("tag_name"), "prerelease": r.get("prerelease"),
            "tag": r.get("tag_name"), "url": r.get("html_url")}


def fetch_releases(client: httpx.Client, slug: str) -> list[dict]:
    """Every release of a repo, following the Link header 100 at a time."""
    url: str | None = f"{GH_API}repos/{slug}/releases?per_page=100"
    out: list[dict] = []
    while url:
        r = client.get(url, headers=_github_headers(url))
        if reason := _rate_limit(r):
            raise RateLimited(reason)
        r.raise_for_status()
        out += [_release(x) for x in r.json()]
        url = r.links.get("next", {}).get("url")
    return out


def download_releases(client: httpx.Client | None = None, outdir: Path | None = None) -> None:
    """Release notes carry the 'what changed and why' that docs lag behind on."""
    outdir = outdir or DOWNLOADS / "releases"
    outdir.mkdir(parents=True, exist_ok=True)
    own = client is None
    client = client or httpx.Client(timeout=60, follow_redirects=True)
    try:
        for i, slug in enumerate(RELEASE_REPOS):
            out = outdir / (slug.replace("/", "__") + ".json")
            if out.exists():
                continue
            try:
                releases = fetch_releases(client, slug)
            except RateLimited as e:
                left = ", ".join(s for s in RELEASE_REPOS[i:]
                                 if not (outdir / (s.replace("/", "__") + ".json")).exists())
                print(f"  ! {e}; skipped releases for {left}. Run fetch again later.",
                      file=sys.stderr)
                return
            except (httpx.HTTPError, ValueError) as e:
                print(f"  ! releases for {slug}: {e}", file=sys.stderr)
                continue
            _write(out, json.dumps(releases, indent=1, sort_keys=True).encode())
            print(f"[fetch] releases {slug}: {len(releases)}", flush=True)
    finally:
        if own:
            client.close()


def fetch_all(only: list[str] | None = None, force: bool = False) -> None:
    repos = [r for r in REPOS if not only or any(o in r.key for o in only)]
    if any(force or not r.dir.exists() for r in repos):
        _check_git()
    for repo in repos:
        state = "refresh" if force and repo.dir.exists() else ("have" if repo.dir.exists() else "clone")
        print(f"[{state}] {repo.key:24s} {repo.slug}@{repo.ref}", flush=True)
        try:
            clone(repo, force=force)
        except subprocess.CalledProcessError as e:
            kept = "; kept the existing copy" if repo.dir.exists() else ""
            print(f"  ! failed: {(e.stderr or '').strip()[:300]}{kept}", file=sys.stderr)
    if not only or "ardupilot" in only:
        with httpx.Client(timeout=120, follow_redirects=True) as client:
            download_ardupilot_metadata(client)
    if not only or "releases" in only:
        download_releases()


if __name__ == "__main__":
    try:
        fetch_all(sys.argv[1:] or None)
    except FetchError as e:
        sys.exit(f"error: {e}")
