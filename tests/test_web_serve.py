"""The web app as `propwash serve` runs it: uvicorn on a real socket, which TestClient skips.

uvicorn's proxy-headers middleware, on by default, swaps the peer address for X-Forwarded-For
on any connection from 127.0.0.1 before the app sees it. With it on, anything that reached the
app over loopback (a local reverse proxy, a forwarded codespace port, a DNS-rebinding page in
the host's own browser) named its own address and walked past every per-address limit, the
wrong-password lockout included, whatever PROPWASH_TRUST_PROXY said. Also here: Compose passes
the app every setting it reads."""

from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
# Straight to 127.0.0.1, whatever HTTP_PROXY the test environment has.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def test_serve_turns_off_uvicorns_proxy_headers(monkeypatch):
    import uvicorn

    from propwash import build, cli

    seen: dict = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(kw))
    monkeypatch.setattr(build, "index_ready", lambda path=None: True)
    monkeypatch.delenv("PORT", raising=False)
    for argv in (["serve"], ["serve", "--host", "0.0.0.0", "--reload"]):
        seen.clear()
        assert cli.main(argv) == 0
        assert seen["proxy_headers"] is False, argv


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def ready_index(tmp_path: Path) -> Path:
    """A data dir with the smallest index chat accepts: settings for every firmware."""
    from propwash.db import connect, upsert_params

    data = tmp_path / "data"
    data.mkdir()
    con = connect(data / "propwash.db")
    upsert_params(con, [{"firmware": fw, "version": "1.0", "name": "x"} for fw in ("betaflight", "inav", "ardupilot")])
    con.commit()
    con.close()
    return data


def post_chat(base: str, password: str, forwarded_for: str) -> int:
    req = urllib.request.Request(base + "/api/chat", data=json.dumps({"message": "hi"}).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "X-Propwash-Password": password,
                                          "X-Forwarded-For": forwarded_for})
    try:
        with OPENER.open(req, timeout=20) as r:  # a 200 is an event stream; its status is enough
            return r.status
    except urllib.error.HTTPError as e:
        e.read()
        return e.code


@pytest.mark.parametrize("trust_proxy", ["0", "1"])
def test_served_app_counts_wrong_passwords_by_the_real_peer(ready_index, tmp_path, trust_proxy):
    """Eleven wrong guesses from 127.0.0.1, each naming a different X-Forwarded-For. With no
    trusted proxy they are one client's, which the 11th locks out, the right password too.
    Behind a trusted proxy the header names the client, so they are eleven clients'."""
    password = secrets.token_urlsafe(18)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PROPWASH_", "ANTHROPIC_"))}
    env.update(PYTHONPATH=str(ROOT / "src"), PROPWASH_DATA=str(ready_index), PROPWASH_FAKE_LLM="1",
               PROPWASH_KEY_MODE="both", PROPWASH_SERVER_KEY_PASSWORD=password, PROPWASH_TRUST_PROXY=trust_proxy,
               FORWARDED_ALLOW_IPS="*")  # uvicorn's own list of proxies to believe: must not matter either
    port, log = free_port(), tmp_path / "serve.log"
    base = f"http://127.0.0.1:{port}"
    with log.open("wb") as out:
        proc = subprocess.Popen([sys.executable, "-m", "propwash.cli", "serve", "--port", str(port)],
                                env=env, cwd=tmp_path, stdout=out, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 60
        while True:
            assert proc.poll() is None, log.read_text()
            try:
                with OPENER.open(base + "/api/health", timeout=2):
                    break
            except OSError:
                assert time.monotonic() < deadline, "propwash serve didn't come up:\n" + log.read_text()
                time.sleep(0.1)
        guesses = [post_chat(base, f"wrong guess {i}", f"203.0.113.{i}") for i in range(1, 12)]
        right = post_chat(base, password, "198.51.100.99")
    finally:
        proc.terminate()
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    if trust_proxy == "0":
        assert (guesses, right) == ([401] * 10 + [429], 429)
    else:
        assert (guesses, right) == ([401] * 11, 200)
    served = log.read_text()
    assert '"POST /api/chat HTTP/1.1" 401' in served  # the access log ran...
    assert "203.0.113." not in served and "198.51.100." not in served  # ...and names the socket's peer
    assert password not in served


def test_compose_passes_every_setting_through():
    """A setting exported in the shell reaches the container only if the environment list
    names it. Missing, a lock fails open: the key arrives, its password doesn't."""
    from propwash.web.config import Settings

    read: set[str] = set()

    class Env(dict):
        def get(self, name, default=None):
            read.add(name)
            return default

    Settings.from_env(Env())
    svc = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["propwash"]
    missing = read - set(svc["environment"]) - {"PROPWASH_FAKE_LLM"}  # the demo model; .env still reaches it
    assert "PROPWASH_SERVER_KEY_PASSWORD" in read and not missing, missing
