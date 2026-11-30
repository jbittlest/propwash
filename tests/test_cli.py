"""The `propwash` command: what setup/build/serve do with their flags, the first-start status
page, and --env-file ordering. Fetch, build and uvicorn are faked; nothing touches the network
or the real index (subprocess runs point PROPWASH_DATA at a temp dir)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def run_cli(*args: str, data: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    e = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PROPWASH_DATA": str(data), **(env or {})}
    return subprocess.run([sys.executable, "-m", "propwash.cli", *args], capture_output=True, text=True,
                          env=e, cwd=ROOT, timeout=120, check=False)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_help_does_not_create_data_dir(tmp_path):
    data = tmp_path / "d"
    r = run_cli("--help", data=data)
    assert r.returncode == 0 and "COMMAND" in r.stdout and "--env-file" in r.stdout
    assert not data.exists()


def test_status_without_index_is_exit_1_and_creates_no_db(tmp_path):
    r = run_cli("status", data=tmp_path)
    assert r.returncode == 1 and "run `propwash setup`" in r.stderr
    assert not (tmp_path / "propwash.db").exists()


def test_status_on_partial_index_reports_incomplete(tmp_path):
    from propwash.db import connect, upsert_params

    con = connect(tmp_path / "propwash.db")  # real schema, betaflight only: not ready
    upsert_params(con, [{"firmware": "betaflight", "version": "4.5.5", "name": "dshot_bidir"}])
    con.commit()
    con.close()
    r = run_cli("status", data=tmp_path)
    assert r.returncode == 1 and "index incomplete" in r.stderr, (r.stdout, r.stderr)
    assert "betaflight  4.5.5 1" in r.stdout
    r = run_cli("status", "--json", data=tmp_path)
    assert r.returncode == 1 and json.loads(r.stdout)["settings"][0]["count"] == 1


def test_build_unknown_step_is_a_clean_error(tmp_path):
    r = run_cli("build", "--steps", "bogus", data=tmp_path)
    assert r.returncode == 1 and "unknown build step" in r.stderr and "Traceback" not in r.stderr


def test_fetch_without_git_is_a_clean_error(tmp_path):
    r = run_cli("fetch", "--only", "am32", data=tmp_path, env={"PATH": "/nonexistent"})
    assert r.returncode == 1 and "git was not found" in r.stderr and "Traceback" not in r.stderr, r.stderr


# --- --env-file -------------------------------------------------------------------------------

@pytest.mark.parametrize("where", ["before", "after"])
def test_env_file_applies_to_every_subcommand_before_paths_are_read(tmp_path, where):
    """PROPWASH_DATA from the file must decide where `status` (and setup, fetch...) look,
    whether the flag comes before or after the subcommand."""
    data = tmp_path / "from-env-file"
    env_file = tmp_path / "x.env"
    env_file.write_text(f"PROPWASH_DATA={data}\n")
    args = ["--env-file", str(env_file), "status"] if where == "before" else ["status", "--env-file", str(env_file)]
    e = {k: v for k, v in os.environ.items() if k != "PROPWASH_DATA"}
    r = subprocess.run([sys.executable, "-m", "propwash.cli", *args], capture_output=True, text=True,
                       env={**e, "PYTHONPATH": str(ROOT / "src")}, cwd=tmp_path, timeout=60, check=False)
    assert r.returncode == 1 and f"no index at {data / 'propwash.db'}" in r.stderr, r.stderr


def test_env_file_does_not_override_the_environment(tmp_path):
    env_file = tmp_path / "x.env"
    env_file.write_text(f"PROPWASH_DATA={tmp_path / 'from-file'}\n")
    r = run_cli("--env-file", str(env_file), "status", data=tmp_path / "from-env")
    assert str(tmp_path / "from-env" / "propwash.db") in r.stderr, r.stderr


def test_missing_env_file_is_a_clean_error(tmp_path):
    missing = str(tmp_path / "nope.env")
    for args in (("--env-file", missing, "setup"), ("serve", "--env-file", missing)):
        r = run_cli(*args, data=tmp_path)
        assert r.returncode == 1 and "no such env file" in r.stderr and "Traceback" not in r.stderr


def test_serve_passes_args_to_uvicorn(monkeypatch, tmp_path):
    import uvicorn

    from propwash import build, cli

    seen: dict = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(app=app, **kw))
    monkeypatch.setattr(build, "index_ready", lambda path=None: True)
    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.delenv("PROPWASH_TEST_FROM_ENV_FILE", raising=False)  # restored at teardown
    assert cli.main(["serve"]) == 0
    assert seen["app"] == "propwash.web.app:app" and seen["host"] == "127.0.0.1" and seen["port"] == 8000
    assert seen["reload"] is False and seen["reload_dirs"] is None

    monkeypatch.setenv("PORT", "10000")
    cli.main(["serve", "--host", "0.0.0.0"])
    assert seen["host"] == "0.0.0.0" and seen["port"] == 10000
    cli.main(["serve", "--port", "9001", "--reload"])
    assert seen["port"] == 9001 and seen["reload"] is True and seen["reload_dirs"][0].endswith("propwash")

    env = tmp_path / "x.env"
    env.write_text("PORT=9555\nPROPWASH_TEST_FROM_ENV_FILE=yes\n")
    monkeypatch.delenv("PORT")
    cli.main(["--env-file", str(env), "serve"])
    assert seen["port"] == 9555 and os.environ["PROPWASH_TEST_FROM_ENV_FILE"] == "yes"


# --- setup / build ------------------------------------------------------------------------------

def test_setup_flow_with_fakes(monkeypatch):
    from propwash import build, cli, fetch
    from propwash.tools import blackbox

    calls: list = []
    ready = {"v": False}
    monkeypatch.setattr(fetch, "fetch_all", lambda only=None, force=False: calls.append(("fetch", only, force)))
    monkeypatch.setattr(build, "build", lambda steps=None: (calls.append(("build", steps)), ready.update(v=True)))
    monkeypatch.setattr(build, "index_ready", lambda path=None: ready["v"])
    monkeypatch.setattr(blackbox, "ensure_decoder", lambda: (calls.append(("decoder",)), Path("/x/blackbox_decode"))[1])

    assert cli.main(["setup", "--if-missing", "--blackbox-decoder"]) == 0
    assert calls == [("fetch", None, False), ("build", None), ("decoder",)]
    calls.clear()
    assert cli.main(["setup", "--if-missing"]) == 0
    assert calls == []  # index present: nothing to do
    assert cli.main(["build", "--if-missing"]) == 0 and calls == []
    assert cli.main(["build", "--steps", "docs", "boards"]) == 0 and calls == [("build", ["docs", "boards"])]
    calls.clear()
    assert cli.main(["fetch", "--only", "inav", "releases", "--force"]) == 0
    assert calls == [("fetch", ["inav", "releases"], True)]


def test_setup_reports_decoder_failure_and_incomplete_index(monkeypatch):
    from propwash import build, cli, fetch
    from propwash.tools import blackbox

    monkeypatch.setattr(fetch, "fetch_all", lambda only=None, force=False: None)
    monkeypatch.setattr(build, "build", lambda steps=None: None)
    monkeypatch.setattr(build, "index_ready", lambda path=None: False)

    def boom():
        raise RuntimeError("make failed")

    monkeypatch.setattr(blackbox, "ensure_decoder", boom)
    assert cli.main(["setup", "--blackbox-decoder"]) == 1
    assert cli.main(["setup"]) == 1  # build ran but the index is still not ready


# --- first-start status page --------------------------------------------------------------------

def _request(url: str, method: str = "GET", body: bytes | None = None) -> tuple[int, str, bytes]:
    req = urllib.request.Request(url, data=body, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.headers["Content-Type"], r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers["Content-Type"], e.read()


def test_status_page_serves_health_and_hands_over_port():
    from propwash.cli import _status_page

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    with _status_page("127.0.0.1", port):
        code, ctype, body = _request(base + "/api/health?x=1")
        h = json.loads(body)
        assert code == 200 and ctype == "application/json"
        assert h["ok"] is True and h["index_ready"] is False and h["setup"] == "running"
        for path in ("/", "/../../etc/passwd"):
            code, ctype, body = _request(base + path)
            assert code == 503 and ctype.startswith("text/html") and b"first start" in body and b"passwd" not in body
        code, _, body = _request(base + "/", method="HEAD")
        assert code == 503 and body == b""
    # The port is free at once: uvicorn binds it right after setup.
    with pytest.raises(OSError):
        urllib.request.urlopen(base + "/api/health", timeout=2)
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))


def test_status_page_answers_every_api_method_with_json():
    """A tab that loaded the app before a restart posts chats and uploads to the status page:
    they must get the API's JSON error shape, not http.server's HTML 501, and not a
    connection reset (answering without reading a 2 MB body gives EPIPE/ECONNRESET)."""
    from propwash.cli import _status_page

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    upload = b"\0" * (2 << 20)
    with _status_page("127.0.0.1", port):
        for method, path, body in (("GET", "/api/config", None), ("POST", "/api/chat", b'{"message": "hi"}'),
                                   ("POST", "/api/upload", upload), ("PUT", "/api/x", b"{}"),
                                   ("DELETE", "/api/x", None), ("OPTIONS", "/api/chat", None)):
            code, ctype, raw = _request(base + path, method, body)
            assert (code, ctype) == (503, "application/json"), (method, path, code, ctype, raw[:80])
            assert json.loads(raw)["error"]["code"] == "index_building"
        code, ctype, _ = _request(base + "/", "POST", b"x=1")
        assert code == 503 and ctype.startswith("text/html")


def test_status_page_port_in_use_is_not_fatal(capsys):
    from propwash.cli import _status_page

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        with _status_page("127.0.0.1", s.getsockname()[1]):
            pass
    assert "not serving a status page" in capsys.readouterr().err
