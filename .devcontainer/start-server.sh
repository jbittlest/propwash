#!/usr/bin/env bash
# Runs on every codespace / dev container start: launch the web app in the background
# unless it is already up. Log: /tmp/propwash-server.log. Stop it with
# `pkill -f "propwash serve"`; start it by hand with `.venv/bin/propwash serve --reload`.
set -euo pipefail
cd "$(dirname "$0")/.."

PORT="${PORT:-8000}"
LOG=/tmp/propwash-server.log

if curl -fsS -o /dev/null --max-time 2 "http://127.0.0.1:${PORT}/api/health"; then
    echo "propwash is already running on port ${PORT}"
    exit 0
fi
if [ ! -x .venv/bin/propwash ]; then
    echo "propwash is not installed yet: run  bash .devcontainer/post-create.sh" >&2
    exit 0
fi

# setsid + nohup: the server must outlive this lifecycle command's shell.
nohup setsid .venv/bin/propwash serve --host 127.0.0.1 --port "${PORT}" >"${LOG}" 2>&1 </dev/null &
echo "propwash starting on port ${PORT} (log: ${LOG})"
