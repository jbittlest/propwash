"""Ground-truth Betaflight defaults by building and interrogating SITL.

Betaflight's defaults live in C reset templates and reset functions spread
across the tree; parsing them statically is guesswork. Instead we compile the
SITL target natively, boot it, and ask its CLI. `get` with an empty name
matches every setting and prints value, range and default.

This is optional tooling. The harvests it produces are committed under
propwash/fixtures/betaflight-sitl/, so nobody needs to build SITL to build the
index; a fresh harvest in DATA/downloads/betaflight-sitl/ takes precedence over
the fixture for its version. To refresh the fixtures, run
`python -m propwash.ingest.bf_sitl [version...]` and copy the JSON across.

Linux builds SITL with GCC as upstream does. macOS needs Apple-ld overrides and a
few source patches (pg.h already supports Mach-O sections; the rest of the tree
assumes GNU ld/ELF).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ..paths import DATA, DOWNLOADS, FIXTURES

BUILD = DATA / "build"
OUT = DOWNLOADS / "betaflight-sitl"           # fresh harvests from this machine
FIXTURE_DIR = FIXTURES / "betaflight-sitl"    # committed harvests everyone builds with

SPARSE = ["/Makefile", "/mk/", "/src/", "/lib/main/dyad/", "/lib/main/google/", "/lib/main/MAVLink/",
          "/make/"]


def harvest_paths() -> dict[str, Path]:
    """version -> harvest JSON, a fresh harvest beating the committed fixture."""
    found: dict[str, Path] = {}
    for d in (OUT, FIXTURE_DIR):
        for p in sorted(d.glob("*.json")):
            found.setdefault(p.stem, p)
    return dict(sorted(found.items()))


def load_harvest(version: str) -> dict | None:
    """The harvest for a version, or None. An unreadable fresh harvest (a run killed
    mid-write) falls through to the fixture."""
    for d in (OUT, FIXTURE_DIR):
        p = d / f"{version}.json"
        if p.is_file():
            try:
                return json.loads(p.read_text())
            except json.JSONDecodeError:
                continue
    return None


# macOS only: source patches for older trees whose SITL only ever built with GNU ld/ELF.
PATCHES = [
    # 4.3/4.4: DMA buffers fall through to ELF section attributes on non-STM32 builds.
    ("src/main/target/common_pre.h",
     "#if defined(STM32F4) || defined(STM32G4)\n// F4 can't DMA",
     "#if defined(STM32F4) || defined(STM32G4) || defined(SITL)\n// F4 can't DMA"),
    # 4.4: registry entries hold 64-bit pointers; Apple's ld rejects 4-byte alignment.
    ("src/main/pg/pg.h",
     'section("__DATA,__pg_registry"), used, aligned(4)))',
     'section("__DATA,__pg_registry"), used, aligned(8)))'),
    # 4.4/2026.6 abort in dyad freeing a stale listener address on macOS; leaking a
    # 46-byte string once per port is harmless for a CLI-only run.
    ("lib/main/dyad/dyad.c",
     "  dyad_free(stream->address);\n  stream->address = NULL;\n  if (getpeername",
     "  stream->address = NULL;\n  if (getpeername"),
]


def patch(tree: Path, platform: str = sys.platform) -> None:
    if platform == "darwin":
        for rel, old, new in PATCHES:
            f = tree / rel
            if f.exists():
                text = f.read_text()
                if old in text:
                    f.write_text(text.replace(old, new))
    # 2025.12+ refuses to build anything until the board-config repo is hydrated.
    if (tree / "mk/config.mk").exists() and "hydrated" in (tree / "mk/config.mk").read_text():
        (tree / "src/config/configs").mkdir(parents=True, exist_ok=True)


# Apple clang + ld64: no GNU linker script, --gc-sections, -flto/-fuse-linker-plugin or
# GCC-only warning flags. Tags before 2025.12 have no macOS branch of their own.
_MAKE_OVERRIDES_MACOS = [
    "TARGET=SITL",
    "LD_FLAGS=-lm -lpthread -Wl,-dead_strip -Wl,-no_fixup_chains",
    "OPTIMISATION_BASE=-ffast-math",
    "OPTIMISE_DEFAULT=-O2", "OPTIMISE_SPEED=-O2", "OPTIMISE_SIZE=-Os",
    ("EXTRA_FLAGS=-Wno-error -Wno-unknown-warning-option -Wno-deprecated-ofast "
     "-Wno-strict-prototypes"),
]
# GCC/GNU ld: upstream's flags as-is. -Wno-error only because old tags predate the
# warnings a current GCC adds.
_MAKE_OVERRIDES_GCC = ["TARGET=SITL", "EXTRA_FLAGS=-Wno-error"]


def make_overrides(platform: str = sys.platform) -> list[str]:
    return list(_MAKE_OVERRIDES_MACOS if platform == "darwin" else _MAKE_OVERRIDES_GCC)


MAKE_OVERRIDES = make_overrides()
UNDEFINED = re.compile(r'^\s+"_(\w+)", referenced from', re.MULTILINE)  # Apple ld's wording


def checkout(version: str) -> Path:
    d = BUILD / f"bf-{version}"
    if not d.exists():
        subprocess.run(["git", "clone", "--quiet", "--depth", "1", "--branch", version,
                        "--filter=blob:none", "--no-checkout",
                        "https://github.com/betaflight/betaflight.git", str(d)], check=True)
        subprocess.run(["git", "sparse-checkout", "set", "--no-cone", *SPARSE], cwd=d, check=True)
        subprocess.run(["git", "checkout", "--quiet", version], cwd=d, check=True)
    else:
        subprocess.run(["git", "sparse-checkout", "set", "--no-cone", *SPARSE], cwd=d, check=True)
    patch(d)
    return d


def _elf(tree: Path) -> Path | None:
    found = sorted(tree.glob("obj/main/*SITL*.elf")) + sorted(tree.glob("obj/*SITL*.elf"))
    return found[0] if found else None


def _write_stubs(tree: Path, undefined: set[str]) -> None:
    """Stub symbols whose drivers SITL excludes. GNU ld's --gc-sections drops the
    dead code that references them; Apple's ld still wants them resolved.
    Relocations tell calls (BR26) from data loads, so each stub gets the right kind."""
    relocs = subprocess.run(["objdump", "--macho", "-r", *map(str, tree.glob("obj/main/SITL/**/*.o"))],
                            capture_output=True, text=True, check=False).stdout
    called = {m.group(1) for m in re.finditer(r"\sBR26\s+\w+\s+_(\w+)$", relocs, re.MULTILINE)}
    lines = ["// propwash: stubs for drivers SITL excludes; only the CLI is exercised"]
    for sym in sorted(undefined):
        lines.append(f"long {sym}(void) {{ return 0; }}" if sym in called
                     else f"char {sym}[4096] __attribute__((aligned(16)));")
    target_mk = next(tree.glob("src/**/target/SITL/target.mk"))
    if "TARGET_DIR_SRC" in (tree / "Makefile").read_text():  # <=4.5 compiles target dir *.c
        (target_mk.parent / "propwash_stubs.c").write_text("\n".join(lines) + "\n")
    else:
        (tree / "src/main/propwash_stubs.c").write_text("\n".join(lines) + "\n")
        mk = target_mk.read_text()
        if "propwash_stubs.c" not in mk:
            target_mk.write_text(mk + "\nTARGET_SRC += propwash_stubs.c\n")


def build(version: str) -> Path:
    d = checkout(version)
    if elf := _elf(d):
        return elf
    # The toolchain check wants an ARM SDK dir to exist; SITL then clears the prefix
    # and compiles with the host compiler. The trailing objcopy/hex step always fails
    # on macOS; only the executable matters.
    cmd = ["make", f"ARM_SDK_DIR={d / 'src'}", f"-j{os.cpu_count() or 4}", *make_overrides()]
    undefined: set[str] = set()
    for _ in range(3):
        res = subprocess.run(cmd, cwd=d, capture_output=True, text=True, check=False)
        if elf := _elf(d):
            return elf
        # GNU ld's --gc-sections drops the dead references; only Apple's ld needs stubs.
        missing = set(UNDEFINED.findall(res.stdout + res.stderr)) - undefined
        if sys.platform != "darwin" or not missing:
            break
        undefined |= missing
        _write_stubs(d, undefined)
    tail = "\n".join(l for l in (res.stdout + res.stderr).splitlines() if "rror" in l)[-2000:]
    raise RuntimeError(f"SITL build failed for {version}:\n{tail}")


class SitlCli:
    def __init__(self, port: int = 5761):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)

    def _read_until_idle(self, idle: float = 0.6, limit: float = 60) -> str:
        buf, start, last = b"", time.time(), time.time()
        self.sock.settimeout(0.1)
        while time.time() - start < limit:
            try:
                chunk = self.sock.recv(65536)
                if chunk:
                    buf += chunk
                    last = time.time()
                    continue
            except TimeoutError:  # socket.timeout is an alias since 3.10
                pass
            if buf and time.time() - last > idle:
                break
        return buf.decode("latin-1")

    def enter(self) -> str:
        self.sock.sendall(b"#\r\n")
        return self._read_until_idle()

    def cmd(self, line: str, idle: float = 0.8) -> str:
        self.sock.sendall(line.encode() + b"\r\n")
        return self._read_until_idle(idle=idle)

    def close(self) -> None:
        self.sock.close()


def _wait_port(port: int, timeout: float = 10) -> None:
    end = time.time() + timeout
    while time.time() < end:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            return
        except OSError:
            time.sleep(0.2)
    raise TimeoutError(f"SITL never opened port {port}")


GET_BLOCK = re.compile(
    r"^(?P<name>[A-Za-z0-9_]+) = (?P<value>.*?)\r?\n"
    r"(?:profile (?P<profile>\d+)\r?\n|rateprofile (?P<rateprofile>\d+)\r?\n)?"
    r"(?:(?P<rangekind>Allowed range|Allowed values|Array length|String length): (?P<range>.*?)\r?\n)?"
    r"(?:Default value: (?P<default>.*?)\r?\n)?",
    re.MULTILINE)


def parse_get(text: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for m in GET_BLOCK.finditer(text.replace("\r\n", "\n")):
        name = m["name"]
        rec: dict = {"default": (m["default"] if m["default"] is not None else m["value"]).strip()}
        if m["profile"] is not None:
            rec["scope"] = "pid_profile"
        elif m["rateprofile"] is not None:
            rec["scope"] = "rate_profile"
        else:
            rec["scope"] = "master"
        kind, rng = m["rangekind"], (m["range"] or "").strip()
        if kind == "Allowed range":
            lo, _, hi = rng.partition(" - ")
            rec["min"], rec["max"] = lo.strip(), hi.strip()
        elif kind == "Allowed values":
            rec["values"] = [v.strip() for v in rng.split(",") if v.strip()]
        elif kind == "Array length":
            rec["array_length"] = int(rng)
        elif kind == "String length":
            rec["string_length"] = rng
        out[name] = rec
    return out


def harvest(version: str, port: int = 5761) -> dict:
    out_path = OUT / f"{version}.json"
    if out_path.exists():
        return json.loads(out_path.read_text())
    elf = build(version)
    run_dir = Path(tempfile.mkdtemp(prefix=f"bf-sitl-{version}-"))
    proc = subprocess.Popen([str(elf)], cwd=run_dir, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        _wait_port(port)
        time.sleep(1.0)
        cli = SitlCli(port)
        banner = cli.enter()
        version_text = cli.cmd("version")
        get_all = cli.cmd("get", idle=1.5)
        dump_all = cli.cmd("dump all", idle=1.5)
        features = cli.cmd("feature list")
        help_text = cli.cmd("help", idle=1.0)
        cli.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(run_dir, ignore_errors=True)
    params = parse_get(get_all)
    if len(params) < 200:
        raise RuntimeError(f"only parsed {len(params)} settings from SITL {version}; output format changed?")
    result = {"version": version, "firmware_banner": version_text.strip(), "params": params,
              "dump_all": dump_all, "features": features, "help": help_text,
              "cli_banner": banner}
    OUT.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, indent=1))
    return result


def sitl_rows() -> list[dict]:
    """Params-table rows straight from the harvests; the fallback when the static
    source parser (ingest/betaflight.py) isn't available."""
    rows = []
    for version in harvest_paths():
        data = load_harvest(version)
        if data is None:
            continue
        v = data["version"]
        for name, p in data["params"].items():
            rows.append({"firmware": "betaflight", "version": v, "name": name,
                         "scope": p.get("scope"), "default_value": p.get("default"),
                         "min": p.get("min"), "max": p.get("max"), "allowed": p.get("values"),
                         "type": "lookup" if p.get("values") else None,
                         "default_source": "sitl", "source": f"betaflight {v} SITL CLI `get`"})
    return rows


if __name__ == "__main__":
    from ..fetch import BF_VERSIONS

    for v in sys.argv[1:] or BF_VERSIONS:
        try:
            r = harvest(v)
            print(f"{v}: {len(r['params'])} settings")
        except Exception as e:  # noqa: BLE001
            print(f"{v}: FAILED {e}")
