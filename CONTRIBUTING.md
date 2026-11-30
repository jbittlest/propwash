# Contributing to propwash

Thanks for helping. propwash is only as good as its ground truth, so the most valuable
contributions are the unglamorous ones: a firmware version, a parser fix when upstream
changes a file format, an analyzer check with a cited threshold, a test that pins a bug.

## Development setup

You need Python 3.12+, [uv](https://docs.astral.sh/uv/), git, and make with a C compiler
(for Betaflight's `blackbox_decode`). Node 22+ only if you touch the frontend tests.

```bash
git clone https://github.com/<you>/propwash && cd propwash   # your fork of jbittlest/propwash
uv sync                                        # dependencies + dev tools (pytest, ruff)
sh scripts/build-blackbox-decode.sh            # blackbox_decode from its pinned commit
uv run propwash setup                          # sources + index, a few minutes
uv run propwash serve --reload                 # http://127.0.0.1:8000
```

Or open the repo in GitHub Codespaces / a VS Code dev container, which does all of the
above on creation (`.devcontainer/`).

- No API key? `PROPWASH_FAKE_LLM=1 uv run propwash serve` runs the chat against a
  scripted fake model, and uploads plus `/api/analyze` work without any model at all.
- `uv run propwash status` shows what the index holds; `uv run propwash mcp` runs the MCP
  server on stdio for Claude Desktop / Claude Code.
- macOS: if the checkout lives in `~/Desktop` or `~/Documents`, macOS can flag the
  editable install's `.pth` file as hidden and Python then skips it (`No module named
  propwash`). Prefix commands with `PYTHONPATH=src`, e.g.
  `PYTHONPATH=src uv run --no-sync python -m propwash.cli status`, or clone elsewhere.

## Tests and lint

```bash
uv run pytest -q                               # tests that need the index skip without it
node --test "tests/js/**/*.test.{js,mjs,cjs}"  # frontend modules (no build step)
uv run ruff check --select E9,F63,F7,F82 .     # what CI enforces: real errors only
```

Frontend test files are named `*.test.mjs`. `node tests/js/stub_server.mjs` serves the UI
against a canned backend (every SSE event type, error scenarios) for working on the
browser side without Python, a key or an index.

CI (`.github/workflows/ci.yml`) runs those on every push and pull request, builds the
Docker image and checks it serves `/api/health`. A weekly job (also runnable by hand
from the Actions tab) does a from-scratch `propwash setup` on Linux and runs the full
suite against the real index.

Tests must not depend on files you can't commit. Build inputs inline (the CLI-dump tests
plant misconfigurations in a few lines of `diff all`), or generate them. Web tests use
fakes, never a real API key.

## Style

- Typed, concise Python. Match the surrounding code rather than a style guide.
- Module docstrings explain the non-obvious *why* (why SITL, why a manual agent loop,
  why a threshold); comments only where they add information the code can't.
- Findings cite their source: a wiki page, a firmware file and line, or a label saying
  it is a heuristic.
- No emojis in code, UI copy or docs.
- The web contract (routes, SSE events, environment variables, tool list) lives in
  `docs/web-design.md`. Change the doc in the same pull request as the code.

## How the index is built

`propwash setup` is `propwash fetch` followed by `propwash build`.

**fetch** (`src/propwash/fetch.py`) makes shallow, sparse clones of each upstream
project at the pinned release tags into `data/sources/`, downloads ArduPilot's
machine-generated parameter and log-message metadata from autotest.ardupilot.org, and
release notes from the GitHub API into `data/downloads/`. Clones land beside their target
and are renamed on success, so an interrupted fetch resumes cleanly.

**build** (`src/propwash/build.py`) writes `data/propwash.db`, one SQLite file, in a single
transaction:

- `params`: every setting per firmware and version, with default, range, allowed values,
  scope, compile-time condition and `default_source`.
  - Betaflight: a static parse of `settings.c` plus a small C preprocessor and an
    interpreter for the parameter-group reset code (`ingest/betaflight.py`), validated
    against SITL harvests committed in `src/propwash/fixtures/betaflight-sitl/`, and
    enriched with descriptions and real-FC dumps from the Betaflight docs
    (`ingest/bf_reference.py`).
  - iNav: `src/main/fc/settings.yaml` (`ingest/inav.py`).
  - ArduPilot: the versioned `apm.pdef.xml` metadata (`ingest/ardupilot.py`). It has no
    defaults; the model is told to read them from `AP_GROUPINFO` in the source.
- `boards`: flight controllers and receivers from the firmware's own target definitions
  (`ingest/boards.py`).
- `chunks`: an FTS5 index over docs, wikis, release notes, presets and log-message
  definitions (`ingest/docs.py`), plus board READMEs (`ingest/boards.py`). Every chunk
  keeps its source URL, so answers cite and link.
- `transcripts`: skipped unless `PROPWASH_ENABLE_TRANSCRIPTS=1`. A private, opt-in step
  (`ingest/transcripts.py`) for operators who already have transcript files under
  `data/youtube/`; the repository ships none and nothing in it fetches them.

Nothing under `data/` is committed: it is other projects' content, recreated at install
time. `build` is safe to rerun; `build --steps docs` rebuilds just one part.

`blackbox_decode` is compiled from one pinned betaflight/blackbox-tools commit: `COMMIT`
in `scripts/build-blackbox-decode.sh` (used by the Docker image, the dev container and
CI) and `DECODER_COMMIT` in `src/propwash/tools/blackbox.py` (used by
`propwash setup --blackbox-decoder` and the MCP server). `tests/test_packaging.py`
checks they match. The decoder parses untrusted uploads, so moving the pin is a reviewed
change: read the upstream diff, update both, and say what changed in the pull request.

## Adding a firmware version

1. Add the release tag to `BF_VERSIONS` or `INAV_VERSIONS` in `src/propwash/fetch.py`
   (ArduPilot: add `stable-X.Y.Z` to the vehicles in `AP_PARAM_VERSIONS`). The rest of
   the code keys off these lists and the index, including version normalization
   (`4.6` -> the latest 4.6.x) and the firmware source tools.
2. `uv run propwash fetch --only betaflight-2026.12.0` (the key, or any part of it).
3. `uv run propwash build --steps params` and read the output: row counts per version,
   and for Betaflight how many defaults agree with the SITL harvest and the docs' real-FC
   dumps. A drop in either usually means upstream changed a construct the static parser
   doesn't handle yet; fix the parser rather than the data.
4. Betaflight only: harvest SITL for the new version,
   `uv run python -m propwash.ingest.bf_sitl 2026.12.0` (Linux or macOS), then copy
   `data/downloads/betaflight-sitl/2026.12.0.json` into
   `src/propwash/fixtures/betaflight-sitl/`. If the Betaflight docs publish a CLI dump
   for the new series, add it to `DUMP_VERSION` in `ingest/bf_reference.py`. Then update
   `tests/test_bf_agreement.py` (the harvested versions, the docs-dump counts) and the
   numbers under "How the defaults are verified" in `README.md` to match.
5. `uv run propwash build` for the full index, `uv run propwash status`, and
   `uv run pytest -q`. Spot-check a setting you know changed with the `setting` tool or
   `version_changes` between the previous release and the new one.
6. Mention the version in the pull request title. Changing `fetch.py` also refreshes the
   weekly CI job's source cache, so the next scheduled run proves the new version builds
   from scratch.

## Pull requests

Keep them focused, describe what you verified and how, and include tests for behavior
changes. By contributing you agree your work is released under the MIT license
(`LICENSE`). Don't add upstream content, flight logs you don't own, or video transcripts
to the repository.

Security problems: see `SECURITY.md` instead of opening an issue.
