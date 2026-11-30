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

# The server must outlive this lifecycle command: Codespaces tears down the command's session
# as soon as it returns, which kills a plain `cmd &` before it has even opened its log. setsid -f
# moves it into a session of its own before this script goes on; then wait until it answers.
nohup setsid -f .venv/bin/propwash serve --host 127.0.0.1 --port "${PORT}" >"${LOG}" 2>&1 </dev/null
for _ in $(seq 1 60); do
    if curl -fsS -o /dev/null --max-time 2 "http://127.0.0.1:${PORT}/api/health"; then
        echo "propwash is up on port ${PORT} (log: ${LOG})"
        exit 0
    fi
    sleep 1
done
echo "propwash did not answer on port ${PORT} within a minute: see ${LOG}" >&2
