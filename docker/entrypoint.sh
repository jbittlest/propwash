#!/bin/sh
# Container entrypoint.
#
# Started as root only to hand the data volume to the unprivileged app user: named volumes
# inherit the image's ownership, but bind mounts and PaaS disks can arrive root-owned, and
# `docker compose exec` runs as root unless given -u, so files it creates are root-owned
# too. Then re-executes itself as that user, with no_new_privs set so nothing it runs can
# regain root through a setuid binary. On first start it fetches the upstream sources and
# builds the index into $PROPWASH_DATA while a status page answers on $PORT, then serves
# the web app. With arguments it runs those instead, e.g.
# `docker compose run --rm propwash propwash status`.
set -eu

APP_USER=propwash
DECODER=/usr/local/bin/blackbox_decode
data="${PROPWASH_DATA:-/data}"
port="${PORT:-8000}"

if [ "$(id -u)" = 0 ]; then
    mkdir -p "$data"
    # find stops at the first file the app user doesn't own, so a healthy volume costs one
    # read-only walk. chown -R doesn't follow symlinks.
    if [ -n "$(find "$data" \! -user "$APP_USER" -print -quit)" ]; then
        echo "propwash: some files under $data are not owned by $APP_USER; changing their owner"
        chown -R "$APP_USER:$APP_USER" "$data" || echo "propwash: could not change the owner of $data" >&2
    fi
    export HOME="/home/$APP_USER"
    exec setpriv --reuid="$APP_USER" --regid="$APP_USER" --init-groups --no-new-privs "$0" "$@"
fi

# The image's decoder, built from a pinned commit and owned by root. The analyzer looks in
# $PROPWASH_DATA/bin; linking over whatever is there also retires a decoder that an older
# image compiled on first start.
if [ -x "$DECODER" ]; then
    { mkdir -p "$data/bin" && ln -sfn "$DECODER" "$data/bin/blackbox_decode"; } \
        || echo "propwash: could not link $DECODER into $data/bin" >&2
fi

if [ "$#" -gt 0 ]; then
    exec "$@"
fi

if ! propwash setup --if-missing --status-host 0.0.0.0 --status-port "$port"; then
    echo "propwash: setup did not complete (see above). Serving anyway: log analysis works" >&2
    echo "propwash: without the index, and the next start retries the setup." >&2
fi
# Only the fetch reads GITHUB_TOKEN; the long-running server has no use for it.
unset GITHUB_TOKEN
exec propwash serve --host 0.0.0.0 --port "$port"
