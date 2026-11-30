#!/usr/bin/env bash
# Runs once when the codespace / dev container is created: install dependencies, build
# blackbox_decode from its pinned commit, then fetch the upstream sources and build the
# index. About 5 minutes.
set -euo pipefail
cd "$(dirname "$0")/.."
# Also keep a log to look at later (`gh codespace ssh -- tail /tmp/propwash-setup.log`).
exec > >(tee -a /tmp/propwash-setup.log) 2>&1

UV_VERSION=0.12.13

if ! command -v uv >/dev/null 2>&1; then
    # pipx ships with the devcontainers Python image; pip --user is the fallback.
    pipx install "uv==${UV_VERSION}" || python3 -m pip install --user "uv==${UV_VERSION}"
    export PATH="${HOME}/.local/bin:${PATH}"
fi

uv sync --frozen
# Failures below must not fail the lifecycle: the web app should still start afterwards
# (log analysis works without the index), and rerunning the command resumes.
if ! sh scripts/build-blackbox-decode.sh; then
    echo "blackbox_decode was not built (see above). Retry with: sh scripts/build-blackbox-decode.sh" >&2
fi
echo "Building the propwash index (first time only, about 5 minutes)..."
if ! uv run --no-sync propwash setup; then
    echo "propwash setup did not complete (see above). Retry with: uv run propwash setup" >&2
fi
