"""Assemble the static (GitHub Pages) build of the propwash web app into hosted/dist/site.

    PYTHONPATH=src python hosted/build_site.py [--api-base URL] [--out DIR]

The page is the same frontend the server serves (src/propwash/web/static). config.js
switches it to hosted.js, which keeps files in the browser, runs the analyzers in a Web
Worker (hosted/analyzer, Pyodide + blackbox_decode compiled to WebAssembly) and sends chat
through the hosted API (hosted/worker, a Cloudflare Worker that holds the host's key).

agent.json carries the chat setup the server would send: the same system prompt and tool
definitions (web/prompt.py, web/tools.py), minus the tools that need a server's disk.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src" / "propwash" / "web" / "static"
HOSTED = ROOT / "hosted"
DEFAULT_API = "https://propwash-api.timeclock.workers.dev"

# Need the firmware source checkouts, an ArduPilot log parser or the private transcripts:
# none of them exist in a browser.
SERVER_ONLY_TOOLS = {"firmware_grep", "firmware_read", "analyze_ardupilot_log", "search_bardwell"}

HOSTED_NOTE = """
This is propwash's hosted web version. Two differences from the full app: there are no \
firmware source tools (firmware_grep/firmware_read), so for what the code does, use web_fetch \
on the file in the project's GitHub repository (raw.githubusercontent.com) and cite it; and \
ArduPilot .bin logs can't be analyzed here (Betaflight blackbox logs and CLI dumps can). \
Where the instructions above mention those tools, use these substitutes or say what the \
pilot would need the full app for.
"""


def agent_config() -> dict:
    from propwash.web import agent
    from propwash.web.config import Settings
    from propwash.web.prompt import system_prompt
    from propwash.web.tools import ToolRegistry, Uploads

    with tempfile.TemporaryDirectory() as tmp:
        settings = Settings.from_env({"PROPWASH_DATA": tmp, "PROPWASH_KEY_MODE": "byok"})
        registry = ToolRegistry(settings, Uploads(Path(tmp) / "uploads"), index_ready=lambda: True)
        tools = [t for t in registry.definitions() if t.get("name") not in SERVER_ONLY_TOOLS]
    return {
        "system": system_prompt(web_search=True, transcripts=False) + HOSTED_NOTE,
        "tools": tools,
        "models": list(settings.models),
        "default_model": settings.model,
        "effort": settings.effort,
        "max_tokens": agent.MAX_TOKENS,
        "thinking": {"type": "adaptive", "display": "summarized"},
        "fallback_models": sorted(agent.FALLBACK_MODELS),
        "fallback_beta": agent.FALLBACK_BETA,
    }


def page(html: str, api_base: str) -> str:
    """index.html with a CSP (GitHub Pages can't send headers) and config.js ahead of app.js."""
    origin = re.match(r"https?://[^/]+", api_base).group(0)
    csp = ("default-src 'self'; script-src 'self'; worker-src 'self'; style-src 'self'; "
           f"img-src 'self' data: blob:; connect-src 'self' {origin}; base-uri 'none'; form-action 'self'")
    head = (f'<meta http-equiv="Content-Security-Policy" content="{csp}">\n'
            '<script src="config.js"></script>\n')
    marker = '<script type="module" src="static/app.js"></script>'
    if marker not in html:
        raise SystemExit("index.html no longer loads static/app.js the expected way")
    return html.replace(marker, head + marker)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--api-base", default=DEFAULT_API, help="origin of the hosted API (Cloudflare Worker)")
    ap.add_argument("--out", type=Path, default=HOSTED / "dist" / "site")
    a = ap.parse_args(argv)
    if not re.fullmatch(r"https?://[A-Za-z0-9.-]+(:\d+)?", a.api_base):
        raise SystemExit(f"--api-base must be an origin like {DEFAULT_API}")

    out: Path = a.out
    keep = out / "analyzer" / "blackbox_decode.wasm"
    wasm = keep.read_bytes() if keep.is_file() else None  # built separately (hosted/decoder/build-wasm.sh)
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(STATIC, out / "static")
    (out / "index.html").write_text(page((STATIC / "index.html").read_text(), a.api_base))
    (out / "config.js").write_text(
        "// The static build: hosted.js instead of a propwash server (see hosted/build_site.py).\n"
        f"globalThis.PROPWASH_HOSTED = Object.freeze({{ apiBase: {json.dumps(a.api_base)} }});\n")
    (out / "static" / "agent.json").write_text(json.dumps(agent_config(), separators=(",", ":")))
    (out / ".nojekyll").write_text("")  # Pages' Jekyll would drop __init__.py and other _-names

    analyzer = HOSTED / "analyzer"
    if (analyzer / "build_site_part.py").is_file():  # the analyzer's own files (worker, Python sources, shim)
        import runpy
        runpy.run_path(str(analyzer / "build_site_part.py"))["copy_into"](out)
    if wasm and not keep.exists():
        keep.parent.mkdir(parents=True, exist_ok=True)
        keep.write_bytes(wasm)
    n = sum(1 for p in out.rglob("*") if p.is_file())
    print(f"site: {out} ({n} files)")


if __name__ == "__main__":
    main()
