"""Deployment files: the container entrypoint, the pinned decoder build, and the settings in
CI, Compose, the Render Blueprint, the dev container and .env.example that security rests on.
Docker isn't needed: the entrypoint's unprivileged path runs under sh with a stub `propwash`,
and the decoder script with stub git/make. The image itself is checked in CI's docker job."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ENTRYPOINT = ROOT / "docker" / "entrypoint.sh"
DECODER_SCRIPT = ROOT / "scripts" / "build-blackbox-decode.sh"
SHELLS = [s for s in ("sh", "dash", "bash") if shutil.which(s)]
posix_user = pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0,
                                reason="runs the entrypoint's unprivileged path")


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


# --- line endings ---------------------------------------------------------------------------

@pytest.mark.skipif(shutil.which("git") is None or not (ROOT / ".git").exists(), reason="needs a git checkout")
def test_shell_scripts_keep_lf_endings_on_windows_checkouts():
    """With core.autocrlf=true a CRLF entrypoint makes the container die with '/bin/sh^M'."""
    scripts = [p.relative_to(ROOT).as_posix() for p in ROOT.rglob("*.sh")
               if not {"data", ".venv", "node_modules"} & set(p.relative_to(ROOT).parts)]
    assert "docker/entrypoint.sh" in scripts and "scripts/build-blackbox-decode.sh" in scripts
    out = subprocess.run(["git", "-C", str(ROOT), "check-attr", "eol", "--", *scripts, "Dockerfile"],
                         capture_output=True, text=True, check=True).stdout
    assert out.count(": eol: lf") == len(scripts) + 1, out


# --- container entrypoint -------------------------------------------------------------------

def _run_entrypoint(shell: str, tmp_path: Path, *args: str,
                    setup_exit: int = 0) -> tuple[subprocess.CompletedProcess, list[str]]:
    bin_dir, log = tmp_path / "bin", tmp_path / "calls.log"
    bin_dir.mkdir(exist_ok=True)
    _stub(bin_dir / "propwash", f'printf "%s|%s\\n" "$*" "${{GITHUB_TOKEN-unset}}" >> "{log}"\n'
                                f'[ "$1" = setup ] && exit {setup_exit}\nexit 0\n')
    env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "HOME": str(tmp_path),
           "PROPWASH_DATA": str(tmp_path / "data"), "PORT": "8123", "GITHUB_TOKEN": "gh-token"}
    r = subprocess.run([shell, str(ENTRYPOINT), *args], capture_output=True, text=True, env=env, timeout=30,
                       check=False)
    return r, log.read_text().splitlines() if log.exists() else []


@posix_user
@pytest.mark.parametrize("shell", SHELLS)
def test_entrypoint_sets_up_then_serves_without_the_github_token(shell, tmp_path):
    r, calls = _run_entrypoint(shell, tmp_path)
    assert r.returncode == 0, r.stderr
    assert calls == ["setup --if-missing --status-host 0.0.0.0 --status-port 8123|gh-token",
                     "serve --host 0.0.0.0 --port 8123|unset"]


@posix_user
@pytest.mark.parametrize("shell", SHELLS)
def test_entrypoint_serves_even_when_setup_fails(shell, tmp_path):
    r, calls = _run_entrypoint(shell, tmp_path, setup_exit=1)
    assert r.returncode == 0 and "setup did not complete" in r.stderr
    assert calls[-1] == "serve --host 0.0.0.0 --port 8123|unset"


@posix_user
@pytest.mark.parametrize("shell", SHELLS)
def test_entrypoint_runs_a_given_command_instead(shell, tmp_path):
    r, calls = _run_entrypoint(shell, tmp_path, "propwash", "setup")
    assert r.returncode == 0 and calls == ["setup|gh-token"]  # a one-off setup may use the token


def test_entrypoint_repairs_ownership_below_the_top_of_the_volume():
    """The root branch can't run here (CI's docker job runs it for real). Pin its shape: a
    writable top-level dir used to pass while root-owned files deeper down broke setup."""
    text = ENTRYPOINT.read_text()
    assert re.search(r'find "\$data" \\! -user "\$APP_USER" -print -quit', text)
    assert 'chown -R "$APP_USER:$APP_USER" "$data"' in text
    assert "--no-new-privs" in text


# --- pinned decoder build ---------------------------------------------------------------------

def _decoder_stubs(tmp_path: Path, head: str) -> dict[str, str]:
    bin_dir = tmp_path / "stubs"
    bin_dir.mkdir()
    _stub(bin_dir / "git", f"""
while [ $# -gt 0 ]; do case "$1" in -C|-c) shift 2 ;; *) break ;; esac; done
case "$1" in
  fetch) printf '%s\\n' "$*" >> "{tmp_path / 'fetch.log'}" ;;
  rev-parse) echo "{head}" ;;
esac
""")
    _stub(bin_dir / "make", f"""env > "{tmp_path / 'make.env'}"
mkdir -p obj && printf decoder > obj/blackbox_decode
""")
    return {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "HOME": str(tmp_path),
            "ANTHROPIC_API_KEY": "sk-ant-secret", "GITHUB_TOKEN": "gh-secret", "PROPWASH_ACCESS_TOKEN": "tok"}


def _pinned_commit() -> str:
    m = re.search(r"^COMMIT=([0-9a-f]{40})$", DECODER_SCRIPT.read_text(), re.MULTILINE)
    assert m, "scripts/build-blackbox-decode.sh must pin a full commit SHA"
    return m[1]


@pytest.mark.skipif(os.name != "posix", reason="POSIX shell script")
def test_decoder_build_is_pinned_and_keeps_secrets_from_upstream_make(tmp_path):
    commit = _pinned_commit()
    env = _decoder_stubs(tmp_path, commit)
    dest = tmp_path / "data" / "bin" / "blackbox_decode"
    target = tmp_path / "elsewhere"
    target.write_text("untouched")
    dest.parent.mkdir(parents=True)
    dest.symlink_to(target)  # an older link: replaced, never written through

    r = subprocess.run(["sh", str(DECODER_SCRIPT), str(dest)], capture_output=True, text=True, env=env,
                       timeout=30, check=False)
    assert r.returncode == 0, r.stderr
    assert f"blackbox-tools.git {commit}" in (tmp_path / "fetch.log").read_text()
    assert not dest.is_symlink() and dest.read_text() == "decoder" and target.read_text() == "untouched"
    assert stat.S_IMODE(dest.stat().st_mode) == 0o755
    make_env = dict(line.split("=", 1) for line in (tmp_path / "make.env").read_text().splitlines() if "=" in line)
    assert {"ANTHROPIC_API_KEY", "GITHUB_TOKEN", "PROPWASH_ACCESS_TOKEN"}.isdisjoint(make_env), make_env
    assert make_env["PATH"] == env["PATH"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX shell script")
def test_decoder_build_refuses_a_different_commit(tmp_path):
    env = _decoder_stubs(tmp_path, "0" * 40)
    dest = tmp_path / "blackbox_decode"
    r = subprocess.run(["sh", str(DECODER_SCRIPT), str(dest)], capture_output=True, text=True, env=env,
                       timeout=30, check=False)
    assert r.returncode == 1 and "expected" in r.stderr and not dest.exists()


# `propwash setup --blackbox-decoder` and the analyzer's first use build through ensure_decoder
# instead of the script: the same commit, and nothing from the caller's environment but PATH.

def test_ensure_decoder_pins_the_scripts_commit():
    from propwash.tools import blackbox

    assert blackbox.DECODER_COMMIT == _pinned_commit()


SECRETS = {"ANTHROPIC_API_KEY": "sk-ant-secret", "GITHUB_TOKEN": "gh-secret", "PROPWASH_ACCESS_TOKEN": "tok"}


@pytest.fixture
def decoder_build(tmp_path, monkeypatch):
    """ensure_decoder against a fake git/make. Yields the module, the calls made, and the
    commits `git rev-parse HEAD` reports in turn (the last one repeats)."""
    from propwash.tools import blackbox

    monkeypatch.setattr(blackbox, "BIN", tmp_path / "bin")
    monkeypatch.setattr(blackbox, "DECODER", tmp_path / "bin" / "blackbox_decode")
    monkeypatch.setattr(blackbox, "BUILD_DIR", tmp_path / "build" / "blackbox-tools")
    for k, v in SECRETS.items():
        monkeypatch.setenv(k, v)
    calls: list[tuple[list[str], dict[str, str]]] = []
    heads = [blackbox.DECODER_COMMIT]

    def run(cmd, cwd=None, env=None, **kw):
        calls.append((cmd, env))
        out = ""
        if cmd[:2] == ["git", "init"]:
            (Path(cwd) / ".git").mkdir()
        elif cmd[:2] == ["git", "rev-parse"]:
            out = heads.pop(0) if len(heads) > 1 else heads[0]
        elif cmd[0] == "make":
            (Path(cwd) / "obj").mkdir(exist_ok=True)
            (Path(cwd) / "obj" / "blackbox_decode").write_text("decoder")
        return subprocess.CompletedProcess(cmd, 0, out + "\n", "")

    monkeypatch.setattr(blackbox.subprocess, "run", run)
    return blackbox, calls, heads


def _commands(calls: list[tuple[list[str], dict[str, str]]]) -> list[str]:
    return [" ".join(c[:2]) for c, _ in calls]


def test_ensure_decoder_fetches_the_pinned_commit_with_a_minimal_env(decoder_build, tmp_path):
    blackbox, calls, _ = decoder_build
    path = blackbox.ensure_decoder()
    assert path == blackbox.DECODER and path.read_text() == "decoder" and os.access(path, os.X_OK)
    assert _commands(calls) == ["git init", "git fetch", "git -c", "git rev-parse", "make obj/blackbox_decode"]
    fetch = calls[1][0]
    assert fetch[-2:] == ["https://github.com/betaflight/blackbox-tools.git", blackbox.DECODER_COMMIT]
    assert "FETCH_HEAD" in calls[2][0] and not any("clone" in c for c, _ in calls)
    for _, env in calls:
        assert set(env) <= {"PATH", "HOME", "LANG", "GIT_TERMINAL_PROMPT"} and SECRETS.keys().isdisjoint(env)
        assert env["HOME"] == str(tmp_path / "build") and env["LANG"] == "C" and env["PATH"] == os.environ["PATH"]


def test_ensure_decoder_refetches_a_build_dir_left_at_another_commit(decoder_build):
    """An older propwash cloned upstream HEAD into the same build dir."""
    blackbox, calls, heads = decoder_build
    (blackbox.BUILD_DIR / ".git").mkdir(parents=True)
    (blackbox.BUILD_DIR / "obj").mkdir()
    (blackbox.BUILD_DIR / "obj" / "stale.o").write_text("built from HEAD")
    heads[:] = ["1" * 40, blackbox.DECODER_COMMIT]
    blackbox.ensure_decoder()
    assert _commands(calls) == ["git rev-parse", "git init", "git fetch", "git -c", "git rev-parse",
                                "make obj/blackbox_decode"]
    assert not (blackbox.BUILD_DIR / "obj" / "stale.o").exists()


def test_ensure_decoder_reuses_a_build_dir_at_the_pinned_commit(decoder_build):
    blackbox, calls, _ = decoder_build
    (blackbox.BUILD_DIR / ".git").mkdir(parents=True)
    blackbox.ensure_decoder()
    assert _commands(calls) == ["git rev-parse", "make obj/blackbox_decode"]


def test_ensure_decoder_refuses_a_different_fetched_commit(decoder_build):
    blackbox, calls, heads = decoder_build
    heads[:] = ["0" * 40]
    with pytest.raises(RuntimeError, match="expected " + blackbox.DECODER_COMMIT):
        blackbox.ensure_decoder()
    assert "make obj/blackbox_decode" not in _commands(calls) and not blackbox.DECODER.exists()


def test_ensure_decoder_keeps_an_existing_decoder(decoder_build):
    """The image links its pinned build into the volume, and the runtime has no compiler."""
    blackbox, calls, _ = decoder_build
    blackbox.BIN.mkdir()
    blackbox.DECODER.write_text("linked")
    blackbox.DECODER.chmod(0o755)
    assert blackbox.ensure_decoder() == blackbox.DECODER and calls == []


def test_image_builds_the_pinned_decoder_and_ships_no_compiler():
    stages = re.split(r"^FROM ", (ROOT / "Dockerfile").read_text(), flags=re.MULTILINE)[1:]
    build, runtime = stages[-2], stages[-1]
    assert "COPY scripts/build-blackbox-decode.sh" in build
    assert "build-blackbox-decode.sh /usr/local/bin/blackbox_decode" in build
    assert "COPY --from=build /usr/local/bin/blackbox_decode" in runtime
    assert not re.search(r"\b(build-essential|gcc|g\+\+|make|clang)\b", runtime.split("COPY", 1)[0])
    entry = ENTRYPOINT.read_text()
    assert "--blackbox-decoder" not in entry and 'ln -sfn "$DECODER" "$data/bin/blackbox_decode"' in entry


# --- supply chain -----------------------------------------------------------------------------

def test_workflow_actions_are_pinned_to_commit_shas():
    """A tag can be moved or, as with setup-uv v8+, never exist as a floating major."""
    uses = [u for wf in (ROOT / ".github" / "workflows").glob("*.y*ml")
            for u in re.findall(r"^\s*-?\s*uses:\s*(\S+)", wf.read_text(), re.MULTILINE)]
    assert uses
    for u in uses:
        assert u.startswith("./") or re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", u), u


def test_base_images_are_pinned_by_digest():
    froms = re.findall(r"^FROM\s+(\S+)", (ROOT / "Dockerfile").read_text(), re.MULTILINE)
    assert froms and all(re.search(r"@sha256:[0-9a-f]{64}$", f) for f in froms), froms
    dependabot = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text())
    assert {u["package-ecosystem"] for u in dependabot["updates"]} >= {"github-actions", "docker"}


# --- deployment settings ------------------------------------------------------------------------

def test_codespaces_opens_a_real_tab_for_a_page_that_refuses_framing():
    """VS Code's preview is an iframe; the app's CSP forbids being framed."""
    from propwash.web.app import CSP

    dc = json.loads((ROOT / ".devcontainer" / "devcontainer.json").read_text())
    actions = {p: a.get("onAutoForward") for p, a in dc["portsAttributes"].items()}
    if "frame-ancestors 'none'" in CSP:
        assert "openPreview" not in actions.values(), actions
    assert set(dc["secrets"]) >= {"ANTHROPIC_API_KEY", "PROPWASH_ACCESS_TOKEN"}


def test_compose_keeps_the_github_token_and_privileges_out():
    svc = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["propwash"]
    assert "GITHUB_TOKEN" not in svc["environment"]
    assert "no-new-privileges:true" in svc["security_opt"]
    assert all(p.startswith("127.0.0.1:") for p in svc["ports"])


def _render_env() -> dict[str, dict]:
    svc = yaml.safe_load((ROOT / "render.yaml").read_text())["services"][0]
    return {e["key"]: e for e in svc["envVars"]}


def test_render_blueprint_is_locked_by_default():
    env = _render_env()
    assert env["PROPWASH_ACCESS_TOKEN"].get("generateValue") is True
    assert env["PROPWASH_KEY_MODE"]["value"] == "byok" and env["ANTHROPIC_API_KEY"]["sync"] is False


def test_render_trust_proxy_finds_the_client_in_renders_forwarded_chain():
    """The chain's shape as observed on Render: '<client>, <Cloudflare edge>, <Render proxy>',
    appended to any client-supplied value. The configured hop count must pick the client,
    spoofed or not. Addresses are RFC 5737 documentation and private ranges."""
    from starlette.requests import Request

    from propwash.web.app import client_ip
    from propwash.web.config import parse_hops

    hops = parse_hops(_render_env()["PROPWASH_TRUST_PROXY"]["value"])
    edge, proxy = "198.51.100.123", "10.0.0.65"

    def ip(xff: str) -> str:
        return client_ip(Request({"type": "http", "headers": [(b"x-forwarded-for", xff.encode())],
                                  "client": (proxy, 1234)}), hops)

    assert ip(f"203.0.113.24, {edge}, {proxy}") == "203.0.113.24"
    assert ip(f"192.0.2.66, 203.0.113.9, {edge}, {proxy}") == "203.0.113.9"  # the first entry is spoofed


def test_env_example_empty_values_mean_the_default():
    """.env.example says a commented-out line and an empty value both mean the default."""
    from propwash.web.config import Settings

    names = re.findall(r"^#\s*((?:ANTHROPIC|PROPWASH)_[A-Z_]+)=", (ROOT / ".env.example").read_text(), re.MULTILINE)
    assert "PROPWASH_RATE_LIMIT" in names
    default = Settings.from_env({})
    for name in names:
        assert Settings.from_env({name: ""}) == default, name
