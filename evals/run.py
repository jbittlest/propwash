"""Run the question set through Claude Code with and without propwash.

    python evals/run.py --mode both --limit 5

baseline: Claude with no tools at all (what it knows from training).
propwash: Claude with only the propwash MCP tools (no web search, no shell).
Each answer must end with 'ANSWER: <value>', which is compared exactly.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLAUDE = os.environ.get("CLAUDE_BIN") or os.environ.get("CLAUDE_CODE_EXECPATH") or "claude"
NO_TOOLS = "Bash,Read,Write,Edit,Glob,Grep,WebSearch,WebFetch,Task,Agent,NotebookEdit,TodoWrite"
SUFFIX = ("\n\nAnswer concisely. Finish with a final line in exactly this form: ANSWER: <value> "
          "(just the value or setting name, no units or explanation).")


def ask(question: str, mode: str, model: str | None) -> dict:
    cmd = [CLAUDE, "-p", question + SUFFIX, "--output-format", "json", "--strict-mcp-config"]
    if mode == "propwash":
        cmd += ["--mcp-config", str(ROOT / ".mcp.json"), "--allowedTools", "mcp__propwash__*",
                "--disallowedTools", NO_TOOLS]
    else:
        cmd += ["--mcp-config", '{"mcpServers":{}}', "--disallowedTools", NO_TOOLS]
    if model:
        cmd += ["--model", model]
    t = time.time()
    with tempfile.TemporaryDirectory() as cwd:  # no project CLAUDE.md or files in reach
        res = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, timeout=600)
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        return {"error": (res.stderr or res.stdout)[-500:], "seconds": round(time.time() - t, 1)}
    text = data.get("result", "")
    if "Not logged in" in text or "Invalid API key" in text:
        raise SystemExit(f"Claude Code CLI isn't authenticated ({text.strip()}). Run `claude` once "
                         "and /login, or export ANTHROPIC_API_KEY, then rerun.")
    m = re.findall(r"ANSWER:\s*`?([^`\n]+?)`?\s*$", text, re.M)
    return {"answer": m[-1].strip() if m else None, "text": text, "turns": data.get("num_turns"),
            "cost_usd": data.get("total_cost_usd"), "seconds": round(time.time() - t, 1)}


def norm(v: str | None) -> str:
    return re.sub(r"[`'\"\s]", "", (v or "").lower()).removesuffix(".0")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["baseline", "propwash", "both"], default="both")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--ids", nargs="*")
    ap.add_argument("--model")
    args = ap.parse_args()
    qs = json.loads((ROOT / "evals/questions.json").read_text())
    if args.ids:
        qs = [q for q in qs if q["id"] in args.ids]
    if args.limit:
        qs = qs[: args.limit]
    modes = ["baseline", "propwash"] if args.mode == "both" else [args.mode]
    results = []
    for q in qs:
        row = {"id": q["id"], "category": q["category"], "expected": q["answer"]}
        for mode in modes:
            r = ask(q["question"], mode, args.model)
            r["correct"] = norm(r.get("answer")) == norm(q["answer"])
            row[mode] = r
            print(f"{q['id']:45s} {mode:9s} {'OK ' if r['correct'] else 'BAD'} "
                  f"got={r.get('answer')!r} want={q['answer']!r} ({r.get('seconds')}s)", flush=True)
        results.append(row)
    out = ROOT / "evals" / f"results-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps(results, indent=1))
    for mode in modes:
        ok = sum(r[mode]["correct"] for r in results)
        print(f"{mode}: {ok}/{len(results)} correct")
    print(f"-> {out}")


if __name__ == "__main__":
    main()
