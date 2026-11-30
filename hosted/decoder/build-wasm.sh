#!/bin/sh
# Build Betaflight's blackbox_decode for wasm32-wasip1, for the in-browser analyzer.
#
#   sh hosted/decoder/build-wasm.sh [DEST]
#
# DEST defaults to hosted/dist/site/analyzer/blackbox_decode.wasm. The page's worker runs it
# through a vendored WASI shim (hosted/vendor/browser_wasi_shim), synchronously, from Python.
#
# Same pinned betaflight/blackbox-tools commit as the native build: COMMIT is read from
# scripts/build-blackbox-decode.sh, so the two can't drift. The CSV it prints is byte-identical
# to the native decoder's (hosted/analyzer/test-node.mjs checks that on sample logs). Two
# differences from the native build, neither of which changes the output:
#   - mmap() comes from wasi-libc's emulation (-D_WASI_EMULATED_MMAN): it reads the file into
#     memory, which is all the decoder's read-only, private mapping needs. No source patch.
#   - no -pthread and no debug info: the decoder never starts a thread (only platform_init's
#     pthread_attr calls remain, which wasi-libc's single-threaded stubs satisfy), and DWARF
#     would quadruple the download. -ffile-prefix-map keeps the build dir out of the binary
#     (assert() embeds __FILE__) and SOURCE_DATE_EPOCH (the commit's time) pins the __DATE__ in
#     --help, so every build of a commit is the same bytes.
#
# Works on macOS (arm64, x86_64) and Linux (x86_64, arm64): it needs sh, curl, git, tar and
# sha256sum or shasum. The wasi-sdk release is downloaded once, checked against its pinned
# sha256, and kept in the cache dir: $PROPWASH_HOSTED_CACHE, else
# ~/Library/Application Support/propwash/hosted-cache on macOS (~/Desktop may be iCloud-synced),
# else ${XDG_CACHE_HOME:-~/.cache}/propwash-hosted. In CI, cache that dir between runs.
#
# Like the native build, the compiler runs with nothing from the caller's environment but
# PATH and HOME, so tokens in the environment never reach upstream code.
set -eu

WASI_SDK_VERSION=34.0
WASI_SDK_TAG=wasi-sdk-34
# sha256 of each release tarball, from the release's asset digests
# (https://github.com/WebAssembly/wasi-sdk/releases/tag/wasi-sdk-34).
sdk_sha256() {
    case "$1" in
        arm64-macos) echo 9c59398106b417f8f14913380fdf0097a8cc0ff4af9eb3ce0065a859e88d49e9 ;;
        x86_64-macos) echo 87d27fa8adc68dee59bfbf2e22a6d34ef717c34d6bf1d8af2a56fc929d9ce0eb ;;
        x86_64-linux) echo b761e3a0721dbae9c09a0059e5fdb2bf917d1b4a8a7b430fb3b5aafb0984b2c4 ;;
        arm64-linux) echo f7e243dff54d60bcc576e94d6166b69f410f2500ae4a9ceef34315be10e77971 ;;
        *) return 1 ;;
    esac
}

here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
dest="${1:-$repo/hosted/dist/site/analyzer/blackbox_decode.wasm}"

COMMIT="$(sed -n 's/^COMMIT=\([0-9a-f]\{40\}\)$/\1/p' "$repo/scripts/build-blackbox-decode.sh")"
REPO=https://github.com/betaflight/blackbox-tools.git
if [ -z "$COMMIT" ]; then
    echo "build-wasm: no COMMIT=<sha> line in scripts/build-blackbox-decode.sh" >&2
    exit 1
fi

if [ -n "${PROPWASH_HOSTED_CACHE:-}" ]; then
    cache="$PROPWASH_HOSTED_CACHE"
elif [ "$(uname -s)" = Darwin ]; then
    cache="$HOME/Library/Application Support/propwash/hosted-cache"
else
    cache="${XDG_CACHE_HOME:-$HOME/.cache}/propwash-hosted"
fi

case "$(uname -s)-$(uname -m)" in
    Darwin-arm64) plat=arm64-macos ;;
    Darwin-x86_64) plat=x86_64-macos ;;
    Linux-x86_64) plat=x86_64-linux ;;
    Linux-aarch64 | Linux-arm64) plat=arm64-linux ;;
    *) echo "build-wasm: no wasi-sdk build for $(uname -s) $(uname -m)" >&2; exit 1 ;;
esac
want_sha="$(sdk_sha256 "$plat")"

sha256() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | cut -d' ' -f1
    else
        shasum -a 256 "$1" | cut -d' ' -f1
    fi
}

# --- wasi-sdk -------------------------------------------------------------------------------
name="wasi-sdk-$WASI_SDK_VERSION-$plat"
sdk="$cache/wasi-sdk/$name"
if [ ! -x "$sdk/bin/clang" ] || [ "$(cat "$sdk/.sha256" 2>/dev/null)" != "$want_sha" ]; then
    mkdir -p "$cache/wasi-sdk"
    tarball="$cache/wasi-sdk/$name.tar.gz"
    if [ ! -f "$tarball" ] || [ "$(sha256 "$tarball")" != "$want_sha" ]; then
        echo "build-wasm: downloading $name.tar.gz" >&2
        rm -f "$tarball.part"
        curl -fsSL --retry 3 -o "$tarball.part" \
            "https://github.com/WebAssembly/wasi-sdk/releases/download/$WASI_SDK_TAG/$name.tar.gz"
        got="$(sha256 "$tarball.part")"
        if [ "$got" != "$want_sha" ]; then
            rm -f "$tarball.part"
            echo "build-wasm: $name.tar.gz has sha256 $got, expected $want_sha" >&2
            exit 1
        fi
        mv -f "$tarball.part" "$tarball"
    fi
    rm -rf "$sdk" "$sdk.tmp"
    mkdir -p "$sdk.tmp"
    tar -xzf "$tarball" -C "$sdk.tmp" --strip-components 1
    echo "$want_sha" > "$sdk.tmp/.sha256"
    mv "$sdk.tmp" "$sdk"
    rm -f "$tarball"  # 180 MB; the checked, extracted tree is what's cached
fi

# --- decoder --------------------------------------------------------------------------------
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
trap 'exit 130' INT TERM
src="$work/blackbox-tools"
mkdir "$src"
git -C "$src" init -q
git -C "$src" fetch -q --depth 1 "$REPO" "$COMMIT"
git -C "$src" -c advice.detachedHead=false checkout -q FETCH_HEAD
if [ "$(git -C "$src" rev-parse HEAD)" != "$COMMIT" ]; then
    echo "build-wasm: fetched $(git -C "$src" rev-parse HEAD), expected $COMMIT" >&2
    exit 1
fi

# The decoder's sources, as DECODER_SRC in upstream's Makefile (COMMON_SRC + the decoder's own).
files="parser.c tools.c platform.c stream.c decoders.c units.c blackbox_fielddefs.c semver.c utils.c
       blackbox_decode.c gpxwriter.c imu.c battery.c stats.c"
srcs=""
for f in $files; do
    srcs="$srcs src/$f"
done

out="$work/blackbox_decode.wasm"
# The native build's flags minus -pthread and -g3 (see the top): -O3 -flto -std=gnu99.
# A 1 MiB stack instead of wasm-ld's 64 KiB default: native stacks are 8 MiB, and the
# decoder keeps frame buffers on the stack.
# shellcheck disable=SC2086 # $srcs is a list of plain file names
epoch="$(git -C "$src" log -1 --format=%ct)"
(cd "$src" && env -i PATH="$PATH" HOME="$work" SOURCE_DATE_EPOCH="$epoch" "$sdk/bin/clang" \
    --target=wasm32-wasip1 --sysroot="$sdk/share/wasi-sysroot" \
    -O3 -flto -std=gnu99 -Isrc \
    -ffile-prefix-map="$src"=blackbox-tools \
    -D_WASI_EMULATED_MMAN \
    -Wno-everything \
    -Wl,-z,stack-size=1048576 -Wl,--strip-debug \
    $srcs -lwasi-emulated-mman -lm -o "$out")

mkdir -p "$(dirname "$dest")"
rm -f "$dest.tmp"
cp "$out" "$dest.tmp"
mv -f "$dest.tmp" "$dest"
echo "blackbox_decode.wasm (blackbox-tools $COMMIT, wasi-sdk $WASI_SDK_VERSION) -> $dest" >&2
echo "  $(wc -c < "$dest" | tr -d ' ') bytes, sha256 $(sha256 "$dest")" >&2
