#!/bin/sh
# Build Betaflight's blackbox_decode from a pinned betaflight/blackbox-tools commit.
#
#   sh scripts/build-blackbox-decode.sh [DEST]
#
# DEST defaults to $PROPWASH_DATA/bin/blackbox_decode (./data/bin in a checkout), where
# the blackbox analyzer looks for it. The Docker image, the dev container and CI all
# build it with this script.
#
# Pinned because the decoder parses untrusted uploads: every install should run the same
# reviewed code, not whatever upstream HEAD was on first start. Upstream's Makefile and
# the compiler run with an empty environment, so API keys and tokens in the caller's
# environment never reach them. To update, read the upstream diff, then change COMMIT.
set -eu

COMMIT=f832acf9cd9dbe5ad8220de1a5f4eb4021523d72
REPO=https://github.com/betaflight/blackbox-tools.git

dest="${1:-${PROPWASH_DATA:-./data}/bin/blackbox_decode}"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
trap 'exit 130' INT TERM

git -C "$work" init -q
git -C "$work" fetch -q --depth 1 "$REPO" "$COMMIT"
git -C "$work" -c advice.detachedHead=false checkout -q FETCH_HEAD
if [ "$(git -C "$work" rev-parse HEAD)" != "$COMMIT" ]; then
    echo "build-blackbox-decode: fetched $(git -C "$work" rev-parse HEAD), expected $COMMIT" >&2
    exit 1
fi

# DEBUG= drops the Makefile's -O0 default. Its pkg-config calls for cairo fail harmlessly:
# only the renderer links cairo.
(cd "$work" && env -i PATH="$PATH" HOME="$work" make obj/blackbox_decode DEBUG=)

mkdir -p "$(dirname "$dest")"
rm -f "$dest.tmp"
cp "$work/obj/blackbox_decode" "$dest.tmp"
chmod 0755 "$dest.tmp"
mv -f "$dest.tmp" "$dest"  # replaces a symlink rather than writing through it
echo "blackbox_decode (blackbox-tools $COMMIT) -> $dest"
