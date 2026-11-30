"""`propwash mcp`: the stdio MCP server starts, answers the handshake, lists its tools, and
stops on stdin EOF (how clients end a session) or Ctrl-C.

Run in subprocesses: importing propwash.server builds the MCP server, which installs a log
handler on the root logger, and the command speaks JSON-RPC on stdin/stdout.
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def env(data: Path, **extra: str) -> dict[str, str]:
    """The developer's own PROPWASH_ENABLE_TRANSCRIPTS must not decide what a test sees."""
    base = {k: v for k, v in os.environ.items() if k != "PROPWASH_ENABLE_TRANSCRIPTS"}
    return {**base, "PYTHONPATH": str(ROOT / "src"), "PROPWASH_DATA": str(data), **extra}


def test_missing_analyzer_reports_an_error_instead_of_a_name_error(tmp_path):
    """The fallback's message used the except variable after the block ended (F821)."""
    code = "from propwash import server; print(server._optional_tool('no_such_analyzer', 'x')()['error'])"
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env(tmp_path),
                       timeout=60, check=False)
    assert r.returncode == 0 and "no_such_analyzer analyzer not installed" in r.stdout, r.stderr[-500:]


def start_mcp(data: Path, **extra_env: str) -> tuple[subprocess.Popen, Callable[[dict], dict | None]]:
    p = subprocess.Popen([sys.executable, "-m", "propwash.cli", "mcp"], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         env=env(data, **extra_env), cwd=data)

    def call(obj: dict) -> dict | None:
        p.stdin.write(json.dumps(obj) + "\n")
        p.stdin.flush()
        return json.loads(p.stdout.readline()) if "id" in obj else None

    return p, call


def initialize(call: Callable[[dict], dict | None]) -> dict:
    return call({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "pytest", "version": "0"}}})


def stop(p: subprocess.Popen) -> None:
    if p.poll() is None:
        p.kill()
        p.wait()


def session(call: Callable[[dict], dict | None]) -> tuple[str, set[str]]:
    """The server's instructions and tool names, as a client sees them."""
    instructions = initialize(call)["result"]["instructions"]
    call({"jsonrpc": "2.0", "method": "notifications/initialized"})
    names = {t["name"] for t in call({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]}
    return instructions, names


def call_tool(call: Callable[[dict], dict | None], name: str, arguments: dict) -> str:
    r = call({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
    return json.dumps(r["result"])


def write_transcript(data: Path) -> None:
    """One video in the private store's layout (DATA/youtube/<channel>/<id>.json)."""
    root = data / "youtube" / "JoshuaBardwell"
    root.mkdir(parents=True, exist_ok=True)
    (root / "abc123.json").write_text(json.dumps({
        "id": "abc123", "title": "Dynamic notch explained", "upload_date": "20250102", "kind": "video",
        "segments": [{"t": 42.0, "text": "the beta flight dynamic notch filter tracks motor noise " * 3}]}))


CHANNEL_SEARCH = "https://www.youtube.com/@JoshuaBardwell/search?query=<topic>"


def test_mcp_command_answers_initialize_and_lists_tools(tmp_path):
    p, call = start_mcp(tmp_path)
    try:
        init = initialize(call)
        assert "tools" in init["result"]["capabilities"] and init["result"]["instructions"]
        call({"jsonrpc": "2.0", "method": "notifications/initialized"})
        names = {t["name"] for t in call({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]}
        assert {"setting", "search_docs", "analyze_cli_dump", "analyze_blackbox", "read_flight_controller"} <= names
        p.stdin.close()  # EOF on stdin is how an MCP client ends the session
        assert p.wait(timeout=20) == 0
    finally:
        stop(p)


@pytest.mark.parametrize("value", [None, "0", "ture"])
def test_without_the_flag_there_is_no_bardwell_tool_or_index(tmp_path, value):
    """The transcript index is private and opt-in: a server started without
    PROPWASH_ENABLE_TRANSCRIPTS (or with a typo in it) neither offers search_bardwell nor
    tells the model it has his videos, even with a transcript store on disk."""
    write_transcript(tmp_path)
    p, call = start_mcp(tmp_path, **({} if value is None else {"PROPWASH_ENABLE_TRANSCRIPTS": value}))
    try:
        instructions, names = session(call)
        assert "search_bardwell" not in names and "setting" in names
        assert "search_bardwell" not in instructions and "index of Joshua Bardwell" not in instructions
        assert CHANNEL_SEARCH in instructions  # where to send people instead
        assert "videos_indexed" not in call_tool(call, "knowledge_status", {})
    finally:
        stop(p)
    con = sqlite3.connect(tmp_path / "propwash.db")
    try:  # knowledge_status opened the index; nothing folded the store into it
        assert con.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='indexed_videos'").fetchone() == (0,)
    finally:
        con.close()


def test_with_the_flag_search_bardwell_exists_and_searches_the_local_store(tmp_path):
    write_transcript(tmp_path)
    p, call = start_mcp(tmp_path, PROPWASH_ENABLE_TRANSCRIPTS="1")
    try:
        instructions, names = session(call)
        assert "search_bardwell" in names and "`search_bardwell`" in instructions
        assert "index of Joshua Bardwell's videos" in instructions
        found = call_tool(call, "search_bardwell", {"query": "dynamic notch"})
        assert "https://www.youtube.com/watch?v=abc123&t=42s" in found, found
    finally:
        stop(p)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_mcp_command_stops_on_ctrl_c_with_stdin_still_open(tmp_path):
    """Without the handler, SIGINT waited for stdin to close: the transport's reader thread
    sits in a read that KeyboardInterrupt can't interrupt."""
    p, call = start_mcp(tmp_path)
    try:
        initialize(call)
        p.send_signal(signal.SIGINT)
        assert p.wait(timeout=10) == 130
    finally:
        stop(p)
