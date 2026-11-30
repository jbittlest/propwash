"""The `propwash` command: fetch sources, build the index, serve the web app or MCP server.

Every subcommand imports what it needs when it runs. The ingest pipeline, uvicorn and the
web app are heavy, and importing `propwash.paths` creates the data directories, so
`propwash --help` does neither.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from collections import defaultdict
from contextlib import contextmanager, suppress
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator
    from multiprocessing.connection import Connection

DEFAULT_STEPS = ("params", "boards", "docs", "transcripts")
BUILDING = ("propwash is fetching its sources and building its index. This happens once, on "
            "first start, and takes a few minutes. This page reloads by itself.")
STATUS_DRAIN_BYTES = 16 * 1024 * 1024  # the app's own cap on a chat body


def index_ready() -> bool:
    from .build import index_ready as ready

    return ready()


def _version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("propwash")
    except PackageNotFoundError:
        return "unknown"


def _serve_status(host: str, port: int, bodies: dict[str, bytes], conn: Connection) -> None:
    """Child process for `_status_page`. A process, not a thread: the index build holds the
    GIL for seconds at a time, long enough to fail a 5-second health check. Serves until the
    parent says stop or goes away (its end of the pipe closes), so an OOM-killed setup can't
    leave this holding the port."""
    import signal
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl-C is the parent's to handle

    class Handler(BaseHTTPRequestHandler):
        timeout = 10  # per socket read: a stalled client ties up only its own thread, briefly

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/api/health":
                self._send(200, "application/json", bodies["health"])
            elif path.startswith("/api/"):
                self._send(503, "application/json", bodies["error"])
            else:
                self._send(503, "text/html; charset=utf-8", bodies["page"])

        do_HEAD = do_GET

        def do_POST(self) -> None:
            # A tab that loaded the app before a restart still posts chats and uploads here;
            # they get the same JSON error as any other API call. The body is read first
            # because closing a socket with unread data resets the connection, and the client
            # would then see a network error instead of the response.
            try:
                left = min(int(self.headers.get("Content-Length") or 0), STATUS_DRAIN_BYTES)
            except ValueError:
                left = 0
            while left > 0 and (chunk := self.rfile.read(min(left, 1 << 16))):
                left -= len(chunk)
            self.do_GET()

        do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_POST

        def _send(self, code: int, ctype: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Retry-After", "30")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    class Server(ThreadingHTTPServer):
        def handle_error(self, request: object, client_address: object) -> None:
            pass  # a client hanging up early isn't worth a traceback

    try:
        server = Server((host, port), Handler)
    except OSError as e:
        conn.send(str(e))
        return
    conn.send("")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with suppress(EOFError):  # EOF: the parent is gone
        conn.recv()
    server.shutdown()
    server.server_close()


@contextmanager
def _status_page(host: str, port: int | None) -> Iterator[None]:
    """Answer on the web port while setup runs: /api/health says the index isn't ready, every
    other path explains why. Hosts with a startup deadline (Render cancels a deploy that isn't
    healthy within 15 minutes) then see a live service, and visitors get a page instead of a
    connection error. Static responses only; nothing from the request is echoed."""
    if not port:
        yield
        return
    import multiprocessing

    bodies = {
        "health": json.dumps({"ok": True, "index_ready": False, "settings": 0, "boards": 0, "chunks": 0,
                              "version": _version(), "setup": "running"}).encode(),
        "error": json.dumps({"error": {"code": "index_building", "message": BUILDING}}).encode(),
        "page": ('<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="20">'
                 f"<title>propwash: first start</title><p>{BUILDING}</p>").encode(),
    }
    ctx = multiprocessing.get_context("spawn")
    conn, child_conn = ctx.Pipe()
    proc = ctx.Process(target=_serve_status, args=(host, port, bodies, child_conn), daemon=True)
    proc.start()
    child_conn.close()
    try:
        error = conn.recv() if conn.poll(30) else "it did not start"
    except EOFError:
        error = "it exited"
    if error:
        print(f"setup: not serving a status page on {host}:{port} ({error})", file=sys.stderr)
        proc.join(5)
        yield
        return
    print(f"setup: status page on http://{host}:{port}/ until setup finishes", flush=True)
    try:
        yield
    finally:
        with suppress(OSError):
            conn.send("stop")
        proc.join(10)
        if proc.is_alive():
            proc.kill()
            proc.join()


def _fetch(only: list[str] | None, force: bool = False) -> None:
    from .fetch import FetchError, fetch_all

    t = time.time()
    try:
        fetch_all(only=only, force=force)
    except FetchError as e:
        raise SystemExit(f"fetch: {e}") from None
    print(f"fetch: done ({time.time() - t:.0f}s)", flush=True)


def _build(steps: list[str] | None) -> None:
    from .build import UnknownStep, build

    t = time.time()
    try:
        build(steps)
    except UnknownStep as e:
        raise SystemExit(f"build: {e}") from None
    print(f"build: done ({time.time() - t:.0f}s)", flush=True)


def cmd_fetch(args: argparse.Namespace) -> int:
    _fetch(args.only, args.force)
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    if args.if_missing and index_ready():
        print("build: index already present, skipping (--if-missing)")
        return 0
    _build(args.steps)
    return 0


def cmd_setup(args: argparse.Namespace) -> int:
    from .paths import DATA

    with _status_page(args.status_host, args.status_port):
        if args.if_missing and index_ready():
            print(f"setup: index already present in {DATA}, skipping fetch and build")
        else:
            print(f"setup: fetching upstream sources and building the index in {DATA}.\n"
                  "  First run: sparse clones of the firmware and docs repos (a few hundred MB) and\n"
                  "  the index build take a few minutes. Later runs reuse what is already there.", flush=True)
            _fetch(None)
            _build(None)
        if args.blackbox_decoder:
            from .tools.blackbox import ensure_decoder

            try:
                print(f"setup: blackbox_decode at {ensure_decoder()}", flush=True)
            except (OSError, RuntimeError) as e:
                print(f"setup: could not build blackbox_decode (needs git, make and a C compiler): {e}",
                      file=sys.stderr)
                return 1
    if not index_ready():
        print("setup: finished, but the index is incomplete; see the fetch/build output above",
              file=sys.stderr)
        return 1
    return 0


def load_env_file(path: str) -> None:
    """Load a .env file into os.environ; variables already set win. Must run before anything
    imports propwash.paths, which reads PROPWASH_DATA once, so main() calls it before dispatch."""
    from dotenv import load_dotenv

    if not os.path.isfile(path):
        raise SystemExit(f"propwash: no such env file: {path}")
    load_dotenv(path, override=False)


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    if not index_ready():
        print("serve: the index is not built, so settings, docs and boards are unavailable.\n"
              "  Run `propwash setup` (log analysis works without it).", file=sys.stderr)
    # An import string keeps the web package out of this module and is what --reload needs.
    # proxy_headers=False: by default uvicorn replaces the peer address with X-Forwarded-For
    # for anything that connects from 127.0.0.1, so a client arriving over loopback (a local
    # proxy, a forwarded codespace port, a DNS-rebinding page) could name its own address and
    # dodge the per-address limits. The app reads the header itself, as PROPWASH_TRUST_PROXY says.
    port = args.port or int(os.environ.get("PORT") or 8000)
    uvicorn.run("propwash.web.app:app", host=args.host, port=port, reload=args.reload,
                reload_dirs=[os.path.dirname(__file__)] if args.reload else None,
                proxy_headers=False, timeout_graceful_shutdown=10)
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    import signal

    from .server import main as mcp_main

    # The stdio transport reads stdin in a worker thread that KeyboardInterrupt can't stop, so
    # Ctrl-C would hang until stdin closes. The server only reads the index: exit at once.
    # (Clients end a session by closing stdin, which exits normally.)
    signal.signal(signal.SIGINT, lambda *_: os._exit(130))
    mcp_main()
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    from .paths import DB_PATH

    if not DB_PATH.is_file():  # checked first: knowledge would create an empty one
        print(f"no index at {DB_PATH}; run `propwash setup`", file=sys.stderr)
        return 1
    from . import knowledge

    s, ready = knowledge.status(), index_ready()
    if args.json:
        print(json.dumps(s, indent=1))
        return 0 if ready else 1
    print(f"index: {DB_PATH} ({DB_PATH.stat().st_size / 1e6:.0f} MB)")
    print("settings:")
    by_fw: dict[str, list[str]] = defaultdict(list)
    for r in sorted(s["settings"], key=lambda r: (r["vehicle"] or "", knowledge._version_key(r["version"]))):
        label = f"{r['vehicle']} {r['version']}" if r["vehicle"] else r["version"]
        by_fw[r["firmware"]].append(f"{label} {r['count']}")
    for fw, rows in by_fw.items():
        print(f"  {fw:11s} {', '.join(rows)}")
    kinds: dict[str, int] = defaultdict(int)
    for r in s["chunks"]:
        kinds[r["kind"]] += r["count"]
    print(f"chunks: {sum(kinds.values())} ("
          + ", ".join(f"{k} {n}" for k, n in sorted(kinds.items(), key=lambda kv: -kv[1])) + ")")
    print("boards: " + ", ".join(f"{fw} {n}" for fw, n in s["boards"].items()))
    t = s["transcripts"]
    if t["videos_indexed"]:
        print(f"transcripts: {t['videos_indexed']} videos ({t['oldest']} to {t['newest']})")
    if not ready:
        sys.stdout.flush()
        print("index incomplete: it needs betaflight, inav and ardupilot settings; run `propwash setup`",
              file=sys.stderr)
    return 0 if ready else 1


def parser() -> argparse.ArgumentParser:
    # --env-file is accepted before or after the subcommand. SUPPRESS keeps a subcommand
    # parser from overwriting a value given before it with its own default.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--env-file", metavar="PATH", default=argparse.SUPPRESS,
                        help="load settings from a .env file first (variables already set win)")
    p = argparse.ArgumentParser(prog="propwash", parents=[common], description="FPV/drone expert grounded "
                                "in firmware source, docs and flight logs.")
    sub = p.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name: str, summary: str) -> argparse.ArgumentParser:
        return sub.add_parser(name, help=summary, parents=[common])

    f = add("fetch", "clone/download the upstream sources into the data dir")
    f.add_argument("--only", nargs="+", metavar="KEY",
                   help="only sources whose key contains KEY (e.g. betaflight-4.5.5, inav, ardupilot, releases)")
    f.add_argument("--force", action="store_true", help="re-clone sources that are already present")
    f.set_defaults(func=cmd_fetch)

    b = add("build", "build or refresh the index from fetched sources")
    b.add_argument("--steps", nargs="+", metavar="STEP",
                   help=f"steps to run (default: all of {' '.join(DEFAULT_STEPS)}; transcripts "
                        "only with PROPWASH_ENABLE_TRANSCRIPTS=1)")
    b.add_argument("--if-missing", action="store_true", help="do nothing if the index is already built")
    b.set_defaults(func=cmd_build)

    st = add("setup", "fetch + build in one go (what a fresh install needs)")
    st.add_argument("--if-missing", action="store_true", help="skip fetch and build if the index is already built")
    st.add_argument("--blackbox-decoder", action="store_true",
                    help="also build Betaflight's blackbox_decode (needs git, make and a C compiler)")
    st.add_argument("--status-port", type=int, metavar="PORT",
                    help="while working, answer on PORT with a 'first start' page and a not-ready /api/health")
    st.add_argument("--status-host", default="127.0.0.1", metavar="HOST",
                    help="bind address for --status-port (default 127.0.0.1)")
    st.set_defaults(func=cmd_setup)

    sv = add("serve", "run the web app")
    sv.add_argument("--host", default="127.0.0.1",
                    help="bind address (default 127.0.0.1, right behind a local reverse proxy; 0.0.0.0 in containers)")
    sv.add_argument("--port", type=int, help="port (default: $PORT or 8000)")
    sv.add_argument("--reload", action="store_true", help="restart on code changes (development)")
    sv.set_defaults(func=cmd_serve)

    m = add("mcp", "run the MCP server on stdio (Claude Desktop / Claude Code)")
    m.set_defaults(func=cmd_mcp)

    s = add("status", "summarize what the index holds (exit 1 if it is not built)")
    s.add_argument("--json", action="store_true", help="print knowledge.status() as JSON")
    s.set_defaults(func=cmd_status)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if env_file := getattr(args, "env_file", None):
        load_env_file(env_file)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
