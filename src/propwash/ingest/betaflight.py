"""Betaflight CLI settings (name, type, scope, range, allowed values, guard, default),
extracted statically from the firmware C source and validated against SITL.

Why static: the SITL harvest (bf_sitl.py) is ground truth but only for what SITL
compiles in -- it drops OSD, VTX, serial RX, LED strip, GPS, DShot telemetry, the RPM
and dynamic notch filters, dyn idle... which are among the settings pilots ask about
most. So we read the firmware the way the compiler would:

* `cli/settings.c` `valueTable[]` lists every setting under its `#if` guard stack.
  Ranges are decoded through the config union exactly as the CLI prints them.
* A small preprocessor model decides which branches are live: platform.h's include
  chain (common_pre.h -> MCU platform header -> target.h -> common_post.h ->
  common_defaults_post.h) is run in order, header macros are resolved lazily (a
  specific #define beats an `#ifndef X` fallback) and each .c file's directives run
  top to bottom.
* Defaults come from interpreting PG reset code on a zero-filled struct, which is what
  pgResetInstance() does: `PG_RESET_TEMPLATE` initialisers (nested, positional via the
  struct's field order, `[IDX] =`, brace elision) and `pgResetFn_*` bodies (assignments,
  loops, `RESET_CONFIG`, inlined helpers like resetPidProfile / osdStatSetState).

Three preprocessor models per version:

* "generic" (the output): a baseline, non-cloud build for the STM32H743 target (its
  real target.h when present; with an FPU, like every current flight-controller MCU)
  -- every feature the platform chain enables, plus every board/cloud-build `USE_*`
  option the chain never defines, except board wiring and build-mode switches
  (USE_WING, USE_RACE_PRO...; `_NOT_FEATURES`).
* "all": every `USE_*` on. Only used to describe settings the generic build lacks
  (wing, advanced TPA, camera control, other MCUs); those rows say so in `extra`.
* "sitl": SITL's own target.h and -D flags, so validation is apples to apples. It
  reproduces SITL's defaults, ranges, lookup values and its exact set of compiled-in
  settings; generic values come from the same code paths.

Provenance in `extra`: `default_depends_on` names the macros of any #if/#else group
around the line that set the default (e.g. osd_displayport_device is MSP only because
USE_OSD_HD is compiled in); `target_dependent` + `sitl_default` where generic and SITL
differ for target reasons (motor_pwm_protocol DSHOT600 vs DISABLED); `board_dependent`
for hardware-scope settings a board's config.h normally overrides; `default_basis:
zero-init` when reset code never assigns the field.

2025.12+ moved MCU headers/targets to src/platform. The sparse source clone carries it
(fetch.py); a clone made before that falls back to bf_sitl.py's full checkout
(data/build/bf-<v>), and without either those versions lose target.h and a few
hardware ranges (SPIDEV_COUNT...).

SITL harvests come from bf_sitl.load_harvest: the committed fixtures, or a fresh
harvest in DATA when one exists. Without a harvest a version is static-only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from ..fetch import BF_VERSIONS
from ..paths import DATA, SOURCES
from .bf_sitl import load_harvest

BUILD = DATA / "build"  # full-tree checkouts made by bf_sitl.py; last resort for src/platform

# Directories that never hold settings or their defaults (startup code, USB stacks, other MCUs).
_SKIP_DIRS = {"startup", "vcp", "vcp_hal", "vcpf4", "msc"}
_OTHER_MCU_DRIVERS = {"at32", "apm32"}
_CHAIN_FILES = {"common_pre.h", "common_post.h", "common_defaults_post.h",
                "common_deprecated_post.h", "serial_post.h",
                "common_fc_pre.h", "common_fc_post.h"}  # the last two: 3.x

# `USE_*` names that never mean "add a feature": target resources (UARTn, SPI_DEVICE_n),
# board wiring (I2C_PULLUP, I2C_GYRO, SPI_MAG, GYRO_CLKIN), alternative implementations
# (SOFT_I2C), value macros (MSP_UART), simulator/test/debug hooks. Assuming these on
# breaks even an everything-enabled build or invents board wiring.
_NEVER = (r"CONFIG|CONFIG_\w+|EXST|VIRTUAL_\w+|\w+_VIRTUAL|SIMULATOR\w*|FAKE_\w+|SITL\w*|"
          r"\w+_SITL|UNIT_TEST\w*|SOFT_I2C|SERIAL_RX|SPI_DMA_ENABLE_EARLY|OVERRIDE_\w+|"
          r"MULTICORE|MSP_UART|(LP|PIO)?US?ART\d+|SOFTSERIAL\d*|SPI_DEVICE_\d+|I2C_DEVICE_\d+|"
          r"HAL_DRIVER|FULL_LL_DRIVER|STDPERIPH_DRIVER|QUAD_MIXER_ONLY|\w*_DEBUG|DEBUG_\w+|"
          r"\w+_DPRINTF|\w+_PRINT|GYRO_IMUF9001|IMUF\w*|I2C_PULLUP|SDIO_PULLUP|I2C_GYRO|SPI_MAG|"
          r"GYRO_CLKIN|HARDWARE_REVISION_DETECTION|RESOURCE_INDEX_FROM_ZERO|SPRACING_\w+|"
          r"AKK_SMARTAUDIO|NONCOMPLIANT_SMARTAUDIO")
_NEVER_RE = re.compile(rf"USE_({_NEVER})$")
# ...plus build-mode switches that change behaviour rather than add a feature. The
# generic model leaves these off; settings that only exist with them are described
# by the "all" model (everything on) instead.
_NOT_FEATURES = re.compile(
    rf"USE_({_NEVER}|RACE_PRO|WING|BRUSHED\w*|TARGET_CONFIG|UNIFIED_TARGET|ELRSV4|"
    r"OCTOSPI_EXPERIMENTAL|MSP_PUSH_OVER_VCP|CUSTOM_DEFAULTS\w*)$")

_GENERIC_TARGET = "STM32H743"
# __FPU_PRESENT/__FPU_USED come from the CMSIS core headers, which the chain never reads.
# Every MCU Betaflight supports today has an FPU, and without one common_pre.h/common_post.h
# drop DEFAULT_AUX_CHANNEL_COUNT (max_aux_channels) from 14 to 6. SITL has none, so its
# flags leave them out and that difference is reported as target dependent.
_GENERIC_FLAGS = {"STM32H743": "", "STM32H7": "", "STM32H743xx": "", "STM32": "",
                  "TARGET_FLASH_SIZE": "2048", "USE_HAL_DRIVER": "", "USE_FULL_LL_DRIVER": "",
                  "HSE_VALUE": "8000000", "MAX_MPU_REGIONS": "16", "__TARGET__": '"STM32H743"',
                  "__FPU_PRESENT": "1", "__FPU_USED": "1"}
# Before 4.1 there was no H7 support (common_pre.h has no STM32H7 block, so an H7 build gets
# no DShot, no RPM filter...): those lines are modelled as an F722, the common F7 of the time.
_GENERIC_TARGET_OLD = "STM32F7X2"
_GENERIC_FLAGS_OLD = {"STM32F7X2": "", "STM32F7": "", "STM32F722xx": "", "STM32": "",
                      "TARGET_FLASH_SIZE": "512", "USE_HAL_DRIVER": "", "USE_FULL_LL_DRIVER": "",
                      "HSE_VALUE": "8000000", "__TARGET__": '"STM32F7X2"',
                      "__FPU_PRESENT": "1", "__FPU_USED": "1"}
_SITL_FLAGS = {"SITL": "", "SIMULATOR_BUILD": "", "TARGET_FLASH_SIZE": "2048",
               "__TARGET__": '"SITL"'}

_VAR_TYPES = {"VAR_UINT8": "uint8", "VAR_INT8": "int8", "VAR_UINT16": "uint16",
              "VAR_INT16": "int16", "VAR_UINT32": "uint32", "VAR_INT32": "int32"}
_SECTIONS = {"MASTER_VALUE": "master", "PROFILE_VALUE": "pid_profile",
             "PROFILE_RATE_VALUE": "rate_profile", "HARDWARE_VALUE": "hardware"}
_MODES = {"MODE_DIRECT": "direct", "MODE_LOOKUP": "lookup", "MODE_ARRAY": "array",
          "MODE_BITSET": "bitset", "MODE_STRING": "string"}
_BITS = {"uint8": 8, "int8": 8, "uint16": 16, "int16": 16, "uint32": 32, "int32": 32}
_PERIPH = re.compile(
    r"(SPI|I2C|ADC|USART|UART|LPUART|TIM|QUADSPI|OCTOSPI|SDMMC|GPIO[A-K]|DMA\d_Stream)\d*")
_STDINT = {"UINT8_MAX": 255, "INT8_MAX": 127, "INT8_MIN": -128, "UINT16_MAX": 65535,
           "INT16_MAX": 32767, "INT16_MIN": -32768, "UINT32_MAX": 4294967295,
           "INT32_MAX": 2147483647, "INT32_MIN": -2147483648, "UINT64_MAX": 2**64 - 1,
           "INT64_MAX": 2**63 - 1, "SIZE_MAX": 4294967295, "true": 1, "false": 0,
           "M_PIf": 3.14159265358979323846}


class _Unresolved(Exception):
    pass


# ---------------------------------------------------------------------------- lexing

_TOK = re.compile(r"""
    (?P<num>0[xX][0-9a-fA-F]+[uUlL]*|(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?[uUlLfF]*)
  | (?P<id>[A-Za-z_]\w*)
  | (?P<str>"(?:\\.|[^"\\\n])*")
  | (?P<chr>'(?:\\.|[^'\\\n])+')
  | (?P<op>\.\.\.|<<=|>>=|->|\+\+|--|<<|>>|<=|>=|==|!=|&&|\|\||\#\#|[-+*/%&|^]=
          |[-+*/%<>=!~&|^?:;,.()\[\]{}\#])
  | (?P<ws>\s+)
  | (?P<other>.)
""", re.VERBOSE | re.DOTALL)
_COMMENT = re.compile(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'', re.DOTALL)
_IDENT = re.compile(r"[A-Za-z_]\w*\Z")


@cache
def _lex(s: str) -> tuple[str, ...]:
    return tuple(m.group() for m in _TOK.finditer(s) if m.lastgroup != "ws")


def _lex_marked(text: str, first_line: int) -> list[str]:
    """Tokens with "@L<n>" line markers; _Parser strips them into a line table, so
    defaults can be traced back to the source line (and #if group) that set them."""
    out: list[str] = []
    for k, line in enumerate(text.split("\n")):
        toks = _lex(line)
        if toks:
            out.append(f"@L{first_line + k}")
            out.extend(toks)
    return out


def _is_id(t: str) -> bool:
    return bool(t) and (t[0].isalpha() or t[0] == "_")


def _strip_comments(text: str) -> str:
    def repl(m: re.Match) -> str:
        s = m.group()
        if s.startswith("//"):
            return " "
        if s.startswith("/*"):
            return "\n" * s.count("\n") or " "
        return s
    return _COMMENT.sub(repl, text)


def _num(t: str) -> int | float:
    if t[:2].lower() == "0x":
        return int(t.rstrip("uUlL"), 16)
    s = t.rstrip("uUlLfF")
    if any(c in s for c in ".eE"):
        return float(s)
    if len(s) > 1 and s[0] == "0":
        return int(s, 8)
    return int(s)


_ESC = {"n": "\n", "t": "\t", "r": "\r", "0": "\0", "\\": "\\", "'": "'", '"': '"'}


def _unescape(s: str) -> str:
    return re.sub(r"\\(x[0-9a-fA-F]+|.)", lambda m: chr(int(m.group(1)[1:], 16))
                  if m.group(1)[0] == "x" else _ESC.get(m.group(1), m.group(1)), s)


def _match(text: str, i: int, open_: str = "{", close: str = "}") -> int:
    """Index just past the bracket closing the one at text[i] (strings skipped)."""
    depth, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in "\"'":
            j = i + 1
            while j < n and text[j] != c:
                j += 2 if text[j] == "\\" else 1
            i = j + 1
            continue
        if c == open_:
            depth += 1
        elif c == close:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _split_top(toks: list[str] | tuple[str, ...], sep: str = ",") -> list[list[str]]:
    out: list[list[str]] = [[]]
    depth = 0
    for t in toks:
        if t in ("(", "[", "{"):
            depth += 1
        elif t in (")", "]", "}"):
            depth -= 1
        if t == sep and depth == 0:
            out.append([])
        else:
            out[-1].append(t)
    if out and not out[-1]:
        out.pop()
    return out


# ---------------------------------------------------------------------- source scan

Stack = tuple[tuple[tuple[str, bool], ...], ...]


@dataclass
class _Def:
    name: str
    params: list[str] | None
    body: tuple[str, ...]
    rel: str
    line: int
    sid: int
    fallback: bool


@dataclass
class _File:
    rel: str
    lines: list[str]  # code only; directive and continuation lines are ""
    sids: list[int]  # #if stack per line (for readable guards)
    dirs: dict[int, tuple[str, str]]  # line index -> (directive, argument)


class _Source:
    """Model-independent view of one version's src/main: comment-free lines, the
    `#if` stack of every line, directives, and every header #define."""

    def __init__(self, version: str):
        self.version = version
        self.root = SOURCES / f"betaflight-{version}" / "src" / "main"
        if not self.root.exists():
            raise FileNotFoundError(self.root)
        self.stacks: list[Stack] = [()]
        self._stack_ids: dict[Stack, int] = {(): 0}
        self.files: dict[str, _File] = {}
        self.defs: dict[str, list[_Def]] = {}
        for path in sorted(self.root.rglob("*.[ch]")):
            rel = path.relative_to(self.root).as_posix()
            parts = rel.split("/")
            if parts[0] in _SKIP_DIRS or (parts[0] == "target" and len(parts) > 2):
                continue
            if parts[0] == "target" and parts[-1] in _CHAIN_FILES:
                continue
            if parts[0] == "drivers" and len(parts) > 2 and parts[1] in _OTHER_MCU_DRIVERS:
                continue
            self.files[rel] = self.scan(path, rel)
        # 4.0+ keep the setting table in cli/settings.c, 3.4-3.5 in interface/settings.c. The
        # extractor addresses it as cli/settings.c; settings_rel is where it really is.
        self.settings_rel = "cli/settings.c"
        if "cli/settings.c" not in self.files and "interface/settings.c" in self.files:
            self.settings_rel = "interface/settings.c"
            self.files["cli/settings.c"] = self.files["interface/settings.c"]
        self.platform = self._platform_dir()
        if self.platform:  # MCU headers left src/main; DEFAULT_CPU_OVERCLOCK etc. live here
            for path in sorted(self.platform.rglob("*.[ch]")):
                rel = "platform/" + path.relative_to(self.platform).as_posix()
                if "/target/" not in rel and "/startup/" not in rel:
                    self.files[rel] = self.scan(path, rel)

    def _platform_dir(self) -> Path | None:
        """2025.12+ moved MCU code and targets to src/platform, next to src/main."""
        for p in (self.root.parent / "platform", BUILD / f"bf-{self.version}" / "src" / "platform"):
            if p.is_dir():
                return p
        return None

    def intern(self, stack: Stack) -> int:
        sid = self._stack_ids.get(stack)
        if sid is None:
            sid = self._stack_ids[stack] = len(self.stacks)
            self.stacks.append(stack)
        return sid

    def scan(self, path: Path, rel: str, collect: bool = True) -> _File:
        raw = _strip_comments(path.read_text(errors="replace")).split("\n")
        n = len(raw)
        lines, sids = [""] * n, [0] * n
        dirs: dict[int, tuple[str, str]] = {}
        frames: list[list[tuple[str, bool]]] = []
        cur = 0
        header = collect and rel.endswith(".h")
        i = 0
        while i < n:
            start, s = i, raw[i]
            while s.endswith("\\") and i + 1 < n:
                i += 1
                s = s[:-1] + " " + raw[i]
            i += 1
            st = s.lstrip()
            if not st.startswith("#"):
                lines[start], sids[start] = s, cur
                continue
            m = re.match(r"#\s*(\w+)\s*(.*)", st, re.DOTALL)
            if not m:
                continue
            kw, arg = m.group(1), m.group(2).strip()
            dirs[start] = (kw, arg)
            sids[start] = cur
            if kw in ("if", "ifdef", "ifndef"):
                expr = arg if kw == "if" else f"defined({arg.split()[0] if arg else ''})"
                frames.append([(expr, kw != "ifndef")])
            elif kw in ("elif", "else") and frames:
                f = frames[-1]
                f[-1] = (f[-1][0], not f[-1][1])
                if kw == "elif":
                    f.append((arg, True))
            elif kw == "endif" and frames:
                frames.pop()
            elif kw == "define" and header:
                d = _parse_define(arg, rel, start + 1, cur)
                if d:
                    d.fallback = any(_self_guard(e, want, d.name) for fr in frames for e, want in fr)
                    self.defs.setdefault(d.name, []).append(d)
                continue
            else:
                continue
            cur = self.intern(tuple(tuple(f) for f in frames))
        return _File(rel, lines, sids, dirs)


def _parse_define(arg: str, rel: str, line: int, sid: int) -> _Def | None:
    d = re.match(r"(\w+)(\(([^)]*)\))?(.*)", arg, re.DOTALL)
    if not d:
        return None
    params = ([p.strip() for p in d.group(3).split(",") if p.strip()]
              if d.group(2) is not None else None)
    return _Def(d.group(1), params, _lex(d.group(4).strip()), rel, line, sid, False)


def _self_guard(expr: str, want: bool, name: str) -> bool:
    e = re.sub(r"\s+", "", expr)
    return (not want and e in (f"defined({name})", f"defined{name}")) or \
        (want and e in (f"!defined({name})", f"!defined{name}"))


def _pretty_cond(stack: Stack) -> str | None:
    parts = []
    for frame in stack:
        for expr, want in frame:
            e = re.sub(r"defined\s*\(\s*(\w+)\s*\)|defined\s+(\w+)",
                       lambda m: m.group(1) or m.group(2), expr)
            e = re.sub(r"\s+", " ", e).strip()
            simple = bool(_IDENT.match(e))
            if want:
                parts.append(e if simple or len(stack) == 1 and len(frame) == 1 else f"({e})")
            else:
                parts.append(f"!{e}" if simple else f"!({e})")
    return " && ".join(parts) or None


# ----------------------------------------------------------------------- C parsing

_BIN = {"||": 1, "&&": 2, "|": 3, "^": 4, "&": 5, "==": 6, "!=": 6, "<": 7, ">": 7,
        "<=": 7, ">=": 7, "<<": 8, ">>": 8, "+": 9, "-": 9, "*": 10, "/": 10, "%": 10}
_ASSIGN = {"=", "+=", "-=", "*=", "/=", "%=", "|=", "&=", "^=", "<<=", ">>="}
_CTYPES = {"void", "char", "short", "int", "long", "float", "double", "signed", "unsigned",
           "bool", "_Bool", "size_t", "const", "volatile", "static", "struct", "union", "enum",
           "register", "inline", "FAST_DATA_ZERO_INIT", "FAST_DATA", "STATIC_UNIT_TESTED"}
_QUALS = {"const", "volatile", "static", "register", "inline", "extern", "PG_PACKED",
          "FAST_DATA_ZERO_INIT", "FAST_DATA", "STATIC_UNIT_TESTED", "MAYBE_UNUSED",
          "DMA_DATA", "DMA_DATA_ZERO_INIT"}


def _typeish(t: str) -> bool:
    return t in _CTYPES or (_is_id(t) and t.endswith(("_t", "_e")))


class _Syntax(Exception):
    pass


class _Parser:
    """Recursive-descent parser for the C subset in reset code and initialisers.
    Produces tuples: ('num', v) ('str', s) ('id', n) ('un', op, a) ('bin', op, a, b)
    ('tern', c, a, b) ('call', f, args) ('idx', a, i) ('mem', a, field) ('addr', a)
    ('deref', a) ('cast', type, a) ('compound', type, init) ('assign', op, l, r)
    ('pre'/'post', op, a) ('init', [(designators, init)]) ('sizeof', x)."""

    def __init__(self, toks: list[str] | tuple[str, ...], types: set[str] | None = None):
        self.t: list[str] = []
        self.lines: list[int] = []
        line = 0
        for t in toks:
            if t[:2] == "@L":
                line = int(t[2:])
            else:
                self.t.append(t)
                self.lines.append(line)
        self.i = 0
        self.types = types or set()

    def line(self) -> int:
        return self.lines[self.i] if self.i < len(self.lines) else 0

    def marked(self, a: int, b: int) -> list[str]:
        out, last = [], None
        for j in range(a, b):
            if self.lines[j] != last:
                last = self.lines[j]
                out.append(f"@L{last}")
            out.append(self.t[j])
        return out

    def peek(self, k: int = 0) -> str:
        j = self.i + k
        return self.t[j] if j < len(self.t) else ""

    def next(self) -> str:
        tok = self.peek()
        self.i += 1
        return tok

    def expect(self, s: str) -> None:
        if self.next() != s:
            raise _Syntax(f"expected {s!r} near {' '.join(self.t[max(0, self.i - 6):self.i + 4])}")

    def at_end(self) -> bool:
        return self.i >= len(self.t)

    # expressions
    def expr(self):
        e = self.assign()
        while self.peek() == ",":
            self.next()
            e = ("comma", e, self.assign())
        return e

    def assign(self):
        lhs = self.ternary()
        if self.peek() in _ASSIGN:
            op = self.next()
            return ("assign", op, lhs, self.assign())
        return lhs

    def ternary(self):
        c = self.binary(1)
        if self.peek() == "?":
            self.next()
            a = self.assign()
            self.expect(":")
            return ("tern", c, a, self.ternary())
        return c

    def binary(self, minp: int):
        lhs = self.unary()
        while True:
            p = _BIN.get(self.peek())
            if p is None or p < minp:
                return lhs
            op = self.next()
            lhs = ("bin", op, lhs, self.binary(p + 1))

    def is_type_at(self, j: int) -> bool:
        k = j
        seen = False
        while k < len(self.t):
            t = self.t[k]
            if t in ("struct", "union", "enum"):
                k += 2
                seen = True
                continue
            if t in _QUALS or t in ("unsigned", "signed"):
                k += 1
                seen = seen or t in ("unsigned", "signed")
                continue
            if _typeish(t) or t in self.types or t.endswith("_TypeDef"):
                k += 1
                seen = True
                continue
            if _is_id(t) and k == j and k + 2 < len(self.t) and self.t[k + 1] == "*" \
                    and self.t[k + 2] in ("*", ")"):
                k += 1  # `(Foo *)` can only be a cast
                seen = True
                continue
            break
        while k < len(self.t) and self.t[k] == "*":
            k += 1
        return seen and k < len(self.t) and self.t[k] == ")" and k > j

    def type_name(self) -> str:
        parts = []
        while self.peek() not in (")", ""):
            parts.append(self.next())
        return " ".join(p for p in parts if p not in _QUALS)

    def unary(self):
        t = self.peek()
        if t in ("-", "+", "!", "~"):
            self.next()
            return ("un", t, self.unary())
        if t in ("++", "--"):
            self.next()
            return ("pre", t, self.unary())
        if t == "&":
            self.next()
            return ("addr", self.unary())
        if t == "*":
            self.next()
            return ("deref", self.unary())
        if t == "sizeof":
            self.next()
            if self.peek() == "(" and self.is_type_at(self.i + 1):
                self.next()
                typ = self.type_name()
                self.expect(")")
                return ("sizeof", ("type", typ))
            return ("sizeof", self.unary())
        if t == "(" and self.is_type_at(self.i + 1):
            self.next()
            typ = self.type_name()
            self.expect(")")
            if self.peek() == "{":
                return ("compound", typ, self.initializer())
            return ("cast", typ, self.unary())
        return self.postfix()

    def postfix(self):
        e = self.primary()
        while True:
            t = self.peek()
            if t == "(":
                self.next()
                args = []
                while self.peek() != ")":
                    if self.at_end():
                        raise _Syntax("unterminated call")
                    args.append(self.assign())
                    if self.peek() == ",":
                        self.next()
                self.next()
                e = ("call", e, args)
            elif t == "[":
                self.next()
                idx = self.expr()
                self.expect("]")
                e = ("idx", e, idx)
            elif t in (".", "->"):
                self.next()
                e = ("mem", e, self.next())
            elif t in ("++", "--"):
                self.next()
                e = ("post", t, e)
            else:
                return e

    def primary(self):
        t = self.next()
        if not t:
            raise _Syntax("unexpected end")
        if t == "(":
            e = self.expr()
            self.expect(")")
            return e
        if t[0].isdigit() or (t[0] == "." and len(t) > 1):
            return ("num", _num(t))
        if t[0] == '"':
            s = _unescape(t[1:-1])
            while self.peek()[:1] == '"':
                s += _unescape(self.next()[1:-1])
            return ("str", s)
        if t[0] == "'":
            return ("num", ord(_unescape(t[1:-1])[:1] or "\0"))
        if t == "{":
            self.i -= 1
            return self.initializer()
        if _is_id(t):
            return ("id", t)
        raise _Syntax(f"unexpected {t!r}")

    def initializer(self):
        if self.peek() != "{":
            return self.assign()
        self.next()
        items = []
        while self.peek() != "}":
            if self.at_end():
                raise _Syntax("unterminated initializer")
            ln = self.line()
            desig: list = []
            while self.peek() in (".", "["):
                if self.next() == ".":
                    desig.append(self.next())
                else:
                    a = self.ternary()
                    if self.peek() == "...":
                        self.next()
                        desig.append(("range", a, self.ternary()))
                    else:
                        desig.append(("index", a))
                    self.expect("]")
            if desig:
                self.expect("=")
            items.append((desig, self.initializer(), ln))
            if self.peek() == ",":
                self.next()
            elif self.peek() != "}":
                raise _Syntax(f"bad initializer near {self.peek()!r}")
        self.next()
        return ("init", items)

    # statements
    def is_decl(self) -> bool:
        k = self.i
        typed = False
        while k < len(self.t):
            t = self.t[k]
            if t in ("struct", "union", "enum"):
                k += 2
                typed = True
            elif t in _QUALS:
                k += 1
            elif t in ("unsigned", "signed"):
                k += 1
                typed = True
                if k < len(self.t) and self.t[k] in ("int", "char", "short", "long"):
                    k += 1
            elif not typed and (_typeish(t) or t in self.types):
                k += 1
                typed = True
            else:
                break
        while k < len(self.t) and self.t[k] == "*":
            k += 1
        return typed and k < len(self.t) and _is_id(self.t[k]) and k > self.i

    def decl(self):
        typ = []
        while not (_is_id(self.peek()) and self.peek(1) in ("=", ";", ",", "[")) or not typ:
            if self.at_end():
                raise _Syntax("bad declaration")
            typ.append(self.next())
        items = []
        while True:
            name = self.next()
            dims = []
            while self.peek() == "[":
                self.next()
                dims.append(None if self.peek() == "]" else self.expr())
                self.expect("]")
            init = None
            if self.peek() == "=":
                self.next()
                init = self.initializer()
            items.append((name, dims, init))
            if self.peek() != ",":
                break
            self.next()
            while self.peek() == "*":
                self.next()
        base = " ".join(t for t in typ if t not in _QUALS and t != "*")
        return ("decl", base, items)

    def statement(self):
        t = self.peek()
        ln = self.line()
        if t == "{":
            return self.block()
        if t == ";":
            self.next()
            return ("nop",)
        if t == "if":
            self.next()
            self.expect("(")
            c = self.expr()
            self.expect(")")
            a = self.statement()
            b = None
            if self.peek() == "else":
                self.next()
                b = self.statement()
            return ("if", c, a, b)
        if t == "for":
            self.next()
            self.expect("(")
            init = None
            if self.peek() != ";":
                init = self.decl() if self.is_decl() else ("expr", self.expr(), ln)
            self.expect(";")
            cond = None if self.peek() == ";" else self.expr()
            self.expect(";")
            step = None if self.peek() == ")" else self.expr()
            self.expect(")")
            return ("for", init, cond, step, self.statement())
        if t == "while":
            self.next()
            self.expect("(")
            c = self.expr()
            self.expect(")")
            return ("while", c, self.statement())
        if t == "do":
            self.next()
            body = self.statement()
            self.expect("while")
            self.expect("(")
            c = self.expr()
            self.expect(")")
            self.expect(";")
            return ("do", body, c)
        if t == "return":
            self.next()
            e = None if self.peek() == ";" else self.expr()
            self.expect(";")
            return ("return", e)
        if t in ("break", "continue"):
            self.next()
            self.expect(";")
            return (t,)
        if t == "switch":
            self.next()
            self.expect("(")
            c = self.expr()
            self.expect(")")
            return ("switch", c, self.statement())
        if t in ("case", "default"):
            self.next()
            v = None if t == "default" else self.ternary()
            self.expect(":")
            return ("case", v)
        if t in ("RESET_CONFIG", "RESET_CONFIG_2") and self.peek(1) == "(":
            self.next()
            self.next()
            typ = []
            while self.peek() != ",":
                typ.append(self.next())
            self.next()
            target = self.assign()
            inner: list[str] = []
            if self.peek() == ",":
                self.next()
                a, depth = self.i, 0
                while True:
                    tok = self.next()
                    if not tok:
                        raise _Syntax("unterminated RESET_CONFIG")
                    if tok in ("(", "[", "{"):
                        depth += 1
                    elif tok in (")", "]", "}"):
                        if depth == 0:
                            break
                        depth -= 1
                inner = self.marked(a, self.i - 1)
            else:
                self.expect(")")
            init = _Parser(["{", *inner, "}"], self.types).initializer()
            if self.peek() == ";":
                self.next()
            return ("reset", " ".join(typ), target, init, ln)
        if self.is_decl():
            d = self.decl()
            self.expect(";")
            return d
        e = self.expr()
        self.expect(";")
        return ("expr", e, ln)

    def block(self):
        self.expect("{")
        out = []
        while self.peek() != "}":
            if self.at_end():
                raise _Syntax("unterminated block")
            start = self.i
            try:
                out.append(self.statement())
            except _Syntax as e:  # skip to the end of this statement, keep going
                self.i, depth = start, 0
                while not self.at_end():
                    t = self.next()
                    depth += t in ("(", "[", "{")
                    depth -= t in (")", "]", "}")
                    if depth < 0:
                        self.i -= 1
                        break
                    if depth == 0 and (t == ";" or t == "}"):
                        break
                out.append(("bad", str(e), " ".join(self.t[start:self.i])[:120]))
        self.next()
        return ("block", out)


# -------------------------------------------------------------------------- model

@dataclass
class _Ref:
    obj: _Obj
    path: tuple


@dataclass
class _AggLocal:  # a struct/array local variable: its name denotes the aggregate
    ref: _Ref


@dataclass
class _Obj:
    name: str
    tinfo: tuple | None
    mem: dict = field(default_factory=dict)
    touched: set = field(default_factory=set)
    origin: dict = field(default_factory=dict)  # path -> (file, line) that assigned it

    def clear(self, path: tuple) -> None:
        n = len(path)
        for d in (self.mem, self.origin):
            for k in [k for k in d if k[:n] == path]:
                del d[k]
        self.touched.add(path)


class _Return(Exception):
    def __init__(self, value):
        self.value = value


class _Break(Exception):
    pass


class _Continue(Exception):
    pass


class _Model:
    """A preprocessor configuration applied to a _Source, with everything that
    depends on it: macro values, enum constants, struct layouts, PG defaults.

    Macro visibility mirrors a translation unit: the platform.h chain first, then
    header macros (evaluated lazily, a specific #define beating an `#ifndef X`
    fallback), then the .c file's own directives processed top to bottom."""

    def __init__(self, src: _Source, kind: str):
        self.src, self.kind = src, kind
        self.policy = kind != "sitl"  # assume optional features on (generic, all)
        self.chain: dict[str, _Def | None] = {}
        self.chain_mentions: set[str] = set()  # every name any chain file #defines
        self._local: dict[str, dict[str, _Def | None]] = {}
        self._line_on: dict[str, list[bool]] = {}
        self._running: set[str] = set()
        self._active: dict[tuple[int, str], bool] = {}
        self._gdef: dict[str, _Def | None] = {}
        self._inprog: set[str] = set()
        self._cuts: set[str] = set()  # cycle cut-offs hit while evaluating; results then aren't cached
        self._obj_exp: dict[tuple[str, str], tuple[str, ...]] = {}
        self._texts: dict[str, str] = {}
        self.notes: list[str] = []
        self._chaining = True
        self._run_chain()
        self._chaining = False
        self._enum_items: dict[str, tuple[str | None, str | None, str]] | None = None
        self._enum_vals: dict[str, int] = {}
        self._enum_prog: set[str] = set()
        self._structs: dict[str, tuple[str, list[tuple[str, str, list]]]] | None = None
        self._typedefs: dict[str, str] = {}
        self._funcs: dict[str, list[str]] | None = None
        self._pgs: dict[str, dict] | None = None
        self._pg_objs: dict[str, _Obj | None] = {}
        self.pg_issues: dict[str, list[str]] = {}
        self._globals: dict[str, _Obj | None] = {}
        self._trees: dict[tuple[str, str], tuple] = {}
        self._steps = 0

    # -- the platform.h chain, processed in order like the compiler would
    def _run_chain(self) -> None:
        flags = (_GENERIC_FLAGS_OLD if self._old_mcu else _GENERIC_FLAGS) if self.policy else _SITL_FLAGS
        for k, v in flags.items():
            self.chain[k] = _Def(k, None, _lex(v), "<cmdline>", 0, 0, False)
        target = self._target_file()
        self.notes.append(f"target.h: {target if target else 'none (synthetic -D flags only)'}")
        root = self.src.root
        mcu_h = [root / ("drivers/stm32" if self.policy else "target/SITL") / "platform_mcu.h"]
        if self.src.platform:
            mcu_h.append(self.src.platform / ("STM32" if self.policy else "SIMULATOR")
                         / "include" / "platform" / "platform.h")
        # Everything the chain can #define, known up front: at common_pre.h time a
        # feature target.h or common_post.h defines later is simply not defined yet.
        for path in [root / "target" / n for n in _CHAIN_FILES] + mcu_h + [target]:
            if path and path.exists():
                f = self.src.scan(path, f"<chain>/{path.name}", collect=False)
                self.chain_mentions.update(a.split("(")[0].split()[0] for kw, a in f.dirs.values()
                                           if kw == "define" and a)

        def run(path: Path, depth: int) -> None:
            if depth > 8 or not path.exists():
                return
            f = self.src.scan(path, f"<chain>/{path.name}", collect=False)

            def include(arg: str) -> None:
                inc = arg.strip('"<> ')
                if inc == "target.h":
                    if target:
                        run(target, depth + 1)
                elif inc.startswith("target/") or inc in _CHAIN_FILES:
                    run(self.src.root / "target" / Path(inc).name, depth + 1)
                elif inc == "platform_mcu.h":  # <= 4.5
                    run(mcu_h[0], depth + 1)
                elif inc == "platform/platform.h" and len(mcu_h) > 1:  # 2025.12+
                    run(mcu_h[1], depth + 1)
            self._process(f, self.chain, "", include)
        run(self.src.root / "platform.h", 0)
        self._gdef.clear()
        self._active.clear()

    def hidden(self, rel: str) -> bool:
        """Files compiled only for other MCUs."""
        parts = rel.split("/")
        if parts[0] == "platform":
            return parts[1] not in (("STM32", "common") if self.policy else ("SIMULATOR", "common"))
        if parts[0] == "drivers" and len(parts) > 2 and parts[1] == "stm32":
            return not self.policy
        return False

    def files(self):
        return [(rel, f) for rel, f in self.src.files.items() if not self.hidden(rel)]

    @property
    def _old_mcu(self) -> bool:
        """True for the lines that predate H7 support: 3.x and 4.0."""
        major_minor = tuple(int(x) for x in self.src.version.split(".")[:2])
        return major_minor < (4, 1)

    def _target_file(self) -> Path | None:
        name = (_GENERIC_TARGET_OLD if self._old_mcu else _GENERIC_TARGET) if self.policy else "SITL"
        cands = [self.src.root / "target" / name / "target.h"]
        if self.src.platform:
            sub = "STM32" if self.policy else "SIMULATOR"
            cands.append(self.src.platform / sub / "target" / name / "target.h")
        if self.policy:
            cands.append(self.src.root / "target" / "STM32_UNIFIED" / "target.h")
        return next((p for p in cands if p.exists()), None)

    def _process(self, f: _File, state: dict, ctx: str, include=None) -> list[bool]:
        """Run f's directives in order against `state`; returns per-line liveness."""
        on = [False] * len(f.lines)
        stack: list[tuple[bool, bool]] = []  # (parent active, a branch was taken)
        active = True
        for i in range(len(f.lines)):
            d = f.dirs.get(i)
            if d is None:
                on[i] = active
                continue
            kw, arg = d
            if kw in ("if", "ifdef", "ifndef"):
                if active:
                    v = self.cond(arg, ctx) if kw == "if" else \
                        self.defined(arg.split()[0] if arg else "", ctx) == (kw == "ifdef")
                else:
                    v = False
                stack.append((active, v))
                active = v
            elif kw == "elif" and stack:
                parent, taken = stack[-1]
                active = parent and not taken and self.cond(arg, ctx)
                stack[-1] = (parent, taken or active)
            elif kw == "else" and stack:
                parent, taken = stack[-1]
                active = parent and not taken
                stack[-1] = (parent, True)
            elif kw == "endif" and stack:
                active = stack.pop()[0]
            elif not active:
                continue
            elif kw == "define":
                on[i] = True
                dd = _parse_define(arg, f.rel, i + 1, 0)
                if dd:
                    state[dd.name] = dd
            elif kw == "undef" and arg:
                state[arg.split()[0]] = None
            elif kw == "include" and include:
                include(arg)
        return on

    def _locals(self, rel: str) -> dict[str, _Def | None]:
        loc = self._local.get(rel)
        if loc is None:
            loc = self._local[rel] = {}
            self._running.add(rel)
            try:
                self._line_on[rel] = self._process(self.src.files[rel], loc, rel)
            finally:
                self._running.discard(rel)
        return loc

    def _last_local(self, rel: str, name: str) -> _Def | None:
        """A .c macro that was #undef'd after use (LOOKUP_TABLE_ENTRY) still expands."""
        f = self.src.files[rel]
        for i, (kw, arg) in sorted(f.dirs.items(), reverse=True):
            if kw == "define" and self._line_on[rel][i] and re.match(rf"{name}\b", arg):
                return _parse_define(arg, rel, i + 1, 0)
        return None

    # -- definedness and macro values
    def defined(self, name: str, ctx: str) -> bool:
        if self.kind == "all" and name.startswith("USE_") and not _NEVER_RE.match(name):
            return True
        if name in self.chain:
            return self.chain[name] is not None
        if ctx.endswith(".c"):
            loc = self._locals(ctx)
            if name in loc:
                return loc[name] is not None
        # A feature the platform chain can define was deliberately left off by it (its
        # dependencies aren't met); anything else is a board/cloud-build option: on.
        if self.policy and name.startswith("USE_") and name not in self.chain_mentions:
            return not _NOT_FEATURES.match(name)
        return self.gdef(name) is not None

    def gdef(self, name: str) -> _Def | None:
        """Best live header definition of `name`."""
        cands = self.src.defs.get(name)
        if not cands:
            return None
        if name in self._gdef:
            return self._gdef[name]
        if name in self._inprog:  # `#ifndef X / #define X`: X's own guard asks about X
            self._cuts.add(name)
            return None
        saved, self._cuts = self._cuts, set()
        self._inprog.add(name)
        try:
            best, rank = None, None
            for d in cands:
                if self.hidden(d.rel) or not self.active(d.sid, d.rel):
                    continue
                r = not d.fallback
                if rank is None or r > rank:
                    best, rank = d, r
        finally:
            self._inprog.discard(name)
            self._cuts.discard(name)
            mine, self._cuts = self._cuts, saved | self._cuts
        if not self._chaining and not mine:
            self._gdef[name] = best
        return best

    def macro(self, name: str, ctx: str) -> _Def | None:
        if name in self.chain:
            return self.chain[name]
        if ctx.endswith(".c"):
            loc = self._locals(ctx)
            if name in loc:
                return loc[name] if loc[name] is not None or ctx in self._running \
                    else self._last_local(ctx, name)
        return self.gdef(name)

    def active(self, sid: int, ctx: str) -> bool:
        """Liveness of a header line with #if stack `sid`."""
        if sid == 0:
            return True
        key = (sid, ctx)
        v = self._active.get(key)
        if v is None:
            saved, self._cuts = self._cuts, set()
            v = all(self.cond(e, ctx) == want for fr in self.src.stacks[sid] for e, want in fr)
            mine, self._cuts = self._cuts, saved | self._cuts
            if not self._chaining and not mine:
                self._active[key] = v
        return v

    def alternatives(self, rel: str, line: int) -> list[str]:
        """Macros deciding between #if/#elif/#else branches that enclose `line` (1-based):
        the default set there is build-option dependent."""
        f = self.src.files.get(rel)
        if f is None or not line:
            return []
        groups, stack = [], []
        for i, (kw, arg) in sorted(f.dirs.items()):
            if kw in ("if", "ifdef", "ifndef"):
                stack.append([i, None, [arg], 1])
            elif kw in ("elif", "else") and stack:
                stack[-1][3] += 1
                if kw == "elif":
                    stack[-1][2].append(arg)
            elif kw == "endif" and stack:
                g = stack.pop()
                g[1] = i
                groups.append(g)
        names: set[str] = set()
        for start, end, conds, branches in groups:
            if branches > 1 and start < line - 1 < end:
                for c in conds:
                    names.update(t for t in _lex(c) if _is_id(t) and t != "defined")
        return sorted(names)

    def line_on(self, rel: str, i: int) -> bool:
        if rel.endswith(".c"):
            self._locals(rel)
            return self._line_on[rel][i]
        return self.active(self.src.files[rel].sids[i], rel)

    def cond(self, expr: str, ctx: str) -> bool:
        toks = list(_lex(expr))
        out = []
        i = 0
        while i < len(toks):
            if toks[i] == "defined":
                if i + 1 < len(toks) and toks[i + 1] == "(":
                    name, i = toks[i + 2], i + 4
                else:
                    name, i = toks[i + 1] if i + 1 < len(toks) else "", i + 2
                out.append("1" if self.defined(name, ctx) else "0")
            else:
                out.append(toks[i])
                i += 1
        try:
            ast = _Parser(self.expand(out, ctx)).expr()
            return bool(self._eval_pp(ast))
        except (_Syntax, _Unresolved, ZeroDivisionError, TypeError, RecursionError):
            return False

    def _eval_pp(self, n):
        k = n[0]
        if k == "num":
            return n[1]
        if k == "id":
            return _STDINT.get(n[1], 0)
        if k == "un":
            v = self._eval_pp(n[2])
            return {"-": -v, "+": v, "!": int(not v), "~": ~int(v)}[n[1]]
        if k == "bin":
            return _binop(n[1], self._eval_pp(n[2]), lambda: self._eval_pp(n[3]))
        if k == "tern":
            return self._eval_pp(n[2]) if self._eval_pp(n[1]) else self._eval_pp(n[3])
        if k == "cast":
            return self._eval_pp(n[2])
        raise _Unresolved(str(n)[:60])

    _NO_EXPAND = {"offsetof", "PG_ARRAY_ELEMENT_OFFSET", "ARRAYLEN", "sizeof", "RESET_CONFIG",
                  "RESET_CONFIG_2", "defined", "MIN", "MAX", "ABS", "constrain", "constrainf",
                  "memset", "memcpy", "strcpy", "strncpy", "STATIC_ASSERT", "UNUSED"}

    def expand(self, toks, ctx: str, hide: frozenset = frozenset(), depth: int = 0) -> list[str]:
        if depth > 60:
            raise _Unresolved("macro recursion")
        out: list[str] = []
        toks = list(toks)
        i, n = 0, len(toks)
        while i < n:
            t = toks[i]
            if _is_id(t) and t not in hide and t not in self._NO_EXPAND:
                d = self.macro(t, ctx)
                if d is not None:
                    if d.params is None:
                        key = (t, ctx)
                        exp = self._obj_exp.get(key) if not hide else None
                        if exp is None:
                            saved, self._cuts = self._cuts, set()
                            exp = tuple(self.expand(d.body, ctx, hide | {t}, depth + 1))
                            mine, self._cuts = self._cuts, saved | self._cuts
                            if not hide and not self._chaining and not mine and ctx not in self._running:
                                self._obj_exp[key] = exp
                        out.extend(exp)
                        i += 1
                        continue
                    if i + 1 < n and toks[i + 1] == "(":
                        j = _match_tok(toks, i + 1)
                        args = _split_top(toks[i + 2:j - 1]) if j - 1 > i + 2 else []
                        body = self._subst(d, args, ctx, hide | {t}, depth)
                        out.extend(self.expand(body, ctx, hide | {t}, depth + 1))
                        i = j
                        continue
            out.append(t)
            i += 1
        return out

    def _subst(self, d: _Def, args: list[list[str]], ctx: str, hide, depth) -> list[str]:
        amap: dict[str, list[str]] = {}
        for k, p in enumerate(d.params or []):
            if p == "...":
                rest: list[str] = []
                for a in args[k:]:
                    rest.extend([*a, ","])
                amap["__VA_ARGS__"] = rest[:-1]
                break
            amap[p.replace("...", "")] = args[k] if k < len(args) else []
        body = d.body
        out: list[str] = []
        i = 0
        while i < len(body):
            t = body[i]
            if t == "#" and i + 1 < len(body) and body[i + 1] in amap:
                out.append('"' + " ".join(amap[body[i + 1]]).replace('"', '\\"') + '"')
                i += 2
                continue
            if t == "##" and i + 1 < len(body):
                nxt = amap.get(body[i + 1], [body[i + 1]])
                prev = out.pop() if out else ""
                out.append(prev + (nxt[0] if nxt else ""))
                out.extend(nxt[1:])
                i += 2
                continue
            if t in amap:
                if i + 1 < len(body) and body[i + 1] == "##":
                    out.extend(amap[t])
                else:
                    out.extend(self.expand(amap[t], ctx, hide, depth + 1))
                i += 1
                continue
            out.append(t)
            i += 1
        return out

    def text(self, rel: str) -> str:
        """The file with dead lines blanked (line numbers preserved)."""
        t = self._texts.get(rel)
        if t is None:
            f = self.src.files[rel]
            if rel.endswith(".c"):
                self._locals(rel)
                on = self._line_on[rel]
                t = "\n".join(line if line and on[i] else "" for i, line in enumerate(f.lines))
            else:
                t = "\n".join(line if line and self.active(f.sids[i], rel) else ""
                              for i, line in enumerate(f.lines))
            self._texts[rel] = t
        return t

    # -- constant expressions
    def value(self, toks, ctx: str, env: _Interp | None = None):
        ast = _Parser(self.expand(toks, ctx), self.type_names()).expr()
        return (env or _Interp(self, ctx)).rv(ast)

    def const(self, name: str, ctx: str):
        """Enum constant, or raise."""
        if self._enum_items is None:
            self._load_enums()
        if name in self._enum_vals:
            return self._enum_vals[name]
        item = self._enum_items.get(name)
        if item is None or name in self._enum_prog:
            raise _Unresolved(name)
        expr, prev, rel = item
        self._enum_prog.add(name)
        try:
            if expr is not None:
                v = self.value(_lex(expr), rel)
            elif prev is None:
                v = 0
            else:
                v = self.const(prev, rel) + 1
        finally:
            self._enum_prog.discard(name)
        self._enum_vals[name] = int(v)
        return int(v)

    def _load_enums(self) -> None:
        self._enum_items = {}
        pat = re.compile(r"\benum\s*(\w*)\s*\{")
        for rel, f in self.files():
            if "enum" not in "".join(f.lines):
                continue
            text = self.text(rel)
            for m in pat.finditer(text):
                end = _match(text, m.end() - 1)
                body = text[m.end():end - 1]
                prev = None
                for item in _split_top(_lex(body)):
                    if not item or not _is_id(item[0]):
                        continue
                    name = item[0]
                    expr = " ".join(item[2:]) if len(item) > 2 and item[1] == "=" else None
                    self._enum_items.setdefault(name, (expr, prev, rel))
                    prev = name
                after = re.match(r"\s*(\w+)\s*;", text[end:])
                if after:
                    self._typedefs.setdefault(after.group(1), "int")

    # -- struct layouts
    def type_names(self) -> set[str]:
        if self._structs is None:
            self._load_structs()
        return self._type_names

    def _load_structs(self) -> None:
        if self._enum_items is None:
            self._load_enums()
        self._structs = {}
        pat = re.compile(r"\b(typedef\s+)?(struct|union)\s*(\w*)\s*\{")
        for rel, f in self.files():
            joined = "".join(f.lines)
            if "struct" not in joined and "union" not in joined:
                continue
            text = self.text(rel)
            for m in pat.finditer(text):
                end = _match(text, m.end() - 1)
                kind, tag = m.group(2), m.group(3)
                name = self._parse_struct(kind, text[m.end():end - 1], rel)
                if tag:
                    self._structs.setdefault(tag, self._structs[name])
                if m.group(1):
                    after = re.match(r"\s*([\w\s,*]+?)\s*;", text[end:])
                    if after:
                        for alias in after.group(1).split(","):
                            alias = alias.strip(" *")
                            if _IDENT.match(alias):
                                self._structs.setdefault(alias, self._structs[name])
        for rel, f in self.files():
            joined = "".join(f.lines)
            if "typedef" not in joined:
                continue
            for m in re.finditer(r"\btypedef\s+([\w\s]+?)\s+(\w+)\s*;", self.text(rel)):
                base = m.group(1).split()[-1]
                self._typedefs.setdefault(m.group(2), base)
        self._type_names = set(self._structs) | set(self._typedefs)

    def _parse_struct(self, kind: str, body: str, rel: str) -> str:
        fields: list[tuple[str, str, list]] = []
        name = f"__anon{len(self._structs)}"
        self._structs[name] = (kind, fields)
        pos, n = 0, len(body)
        while pos < n:
            semi = body.find(";", pos)
            brace = body.find("{", pos)
            if semi < 0:
                break
            if 0 <= brace < semi:
                end = _match(body, brace)
                head = body[pos:brace]
                km = re.search(r"\b(struct|union)\b", head)
                sub = self._parse_struct(km.group(1) if km else "struct", body[brace + 1:end - 1], rel)
                semi = body.find(";", end)
                if semi < 0:
                    break
                for decl in body[end:semi].split(","):
                    dm = re.match(r"\s*\**\s*(\w+)\s*((?:\[[^\]]*\]\s*)*)", decl)
                    if dm:
                        fields.append((dm.group(1), sub, re.findall(r"\[([^\]]*)\]", dm.group(2))))
                pos = semi + 1
                continue
            decl = re.sub(r"__attribute__\s*\(\(.*?\)\)", "", body[pos:semi]).strip()
            pos = semi + 1
            if not decl:
                continue
            decl = re.sub(r":\s*\w+\s*$", "", decl)
            toks = [t for t in _lex(decl) if t not in _QUALS and t not in ("struct", "union", "enum")]
            if len(toks) < 2:
                continue
            first = 0
            while first < len(toks) and toks[first] in ("unsigned", "signed", "long", "short") \
                    and first + 1 < len(toks) and _is_id(toks[first + 1]) \
                    and toks[first + 1] in ("int", "char", "long", "short"):
                first += 1
            base = toks[first]
            for part in _split_top(toks[first + 1:]):
                part = [t for t in part if t != "*"]
                if not part or not _is_id(part[0]):
                    continue
                dims, k = [], 1
                while k < len(part) and part[k] == "[":
                    j = part.index("]", k)
                    dims.append(" ".join(part[k + 1:j]))
                    k = j + 1
                fields.append((part[0], base, dims))
        return name

    def tinfo(self, type_name: str, depth: int = 0) -> tuple | None:
        if self._structs is None:
            self._load_structs()
        t = type_name.replace("const", "").replace("struct ", "").replace("union ", "").strip()
        if t.endswith("*"):
            return ("ptr", t)
        if t in self._structs:
            return ("struct", t)
        if t in self._typedefs and depth < 8 and self._typedefs[t] != t:
            return self.tinfo(self._typedefs[t], depth + 1)
        return ("scalar", t)

    def fields(self, sname: str) -> list[tuple[str, tuple | None]]:
        _kind, raw = self._structs[sname]
        out = []
        for fname, base, dims in raw:
            ti = ("struct", base) if base in self._structs else self.tinfo(base)
            for d in reversed(dims):
                try:
                    cnt = int(self.value(_lex(d), "")) if d else 0
                except Exception:  # noqa: BLE001
                    cnt = 0
                ti = ("array", ti, cnt)
            out.append((fname, ti))
        return out

    def child_type(self, ti: tuple | None, key) -> tuple | None:
        if ti is None:
            return None
        if ti[0] == "array":
            return ti[1]
        if ti[0] == "struct":
            for fname, fti in self.fields(ti[1]):
                if fname == key:
                    return fti
        return None

    def type_at(self, ti: tuple | None, path: tuple) -> tuple | None:
        for key in path:
            ti = self.child_type(ti, key)
        return ti

    # -- functions and PGs
    def func(self, name: str, ctx: str) -> tuple[list[str], str, str, int] | None:
        """(param names, body text, file, first line) of a function definition."""
        if self._funcs is None:
            self._funcs = {}
            pat = re.compile(r"^[ \t]*(?:[\w*]+[ \t*]+)+?(\w+)\s*\([^;{}()]*\)\s*\{", re.MULTILINE)
            for rel, f in self.files():
                for m in pat.finditer("\n".join(f.lines)):
                    self._funcs.setdefault(m.group(1), []).append(rel)
        rels = self._funcs.get(name, [])
        # MCU-family files are chosen by the makefile, not #if: prefer the H7 one
        fam = ("f7" if self._old_mcu else "h7") if self.policy else "sitl"
        rels = sorted(rels, key=lambda r: (r != ctx, r.startswith("platform/") and fam not in r.lower(),
                                           r.endswith(".h")))
        for rel in rels:
            text = self.text(rel)
            for m in re.finditer(rf"^[ \t]*(?:[\w*]+[ \t*]+)+?{name}\s*\(([^;{{}}()]*)\)\s*\{{",
                                 text, re.MULTILINE):
                end = _match(text, m.end() - 1)
                params = []
                for p in m.group(1).split(","):
                    pm = re.search(r"(\w+)\s*(?:\[[^\]]*\])?\s*$", p.strip())
                    if pm and pm.group(1) != "void":
                        params.append(pm.group(1))
                return params, text[m.end() - 1:end], rel, text.count("\n", 0, m.end() - 1) + 1
        return None

    def pgs(self) -> dict[str, dict]:
        """PG id macro name -> registration (type, name, array length, reset kind, file)."""
        if self._pgs is not None:
            return self._pgs
        self._pgs = {}
        pat = re.compile(r"\bPG_REGISTER(_ARRAY)?(_WITH_RESET_FN|_WITH_RESET_TEMPLATE)?"
                         r"\s*\(([^;]*?)\)\s*;")
        for rel, f in self.files():
            if not rel.endswith(".c") or "PG_REGISTER" not in "".join(f.lines):
                continue
            for m in pat.finditer(self.text(rel)):
                args = [a.strip() for a in m.group(3).split(",")]
                if m.group(1):
                    if len(args) < 5:
                        continue
                    typ, length, name, pgn = args[0], args[1], args[2], args[3]
                else:
                    if len(args) < 4:
                        continue
                    typ, length, name, pgn = args[0], None, args[1], args[2]
                reset = {"_WITH_RESET_FN": "fn", "_WITH_RESET_TEMPLATE": "template"}.get(
                    m.group(2) or "", "zero")
                self._pgs.setdefault(pgn, {"type": typ, "length": length, "name": name,
                                           "reset": reset, "rel": rel, "pgn": pgn})
        for pgn in list(self._pgs):  # settings built by macros refer to PGs by number
            try:
                num = int(self.value(_lex(pgn), self._pgs[pgn]["rel"]))
                self._pgs.setdefault(str(num), self._pgs[pgn])
            except (_Unresolved, _Syntax, ValueError, TypeError):
                pass
        return self._pgs

    def pg_obj(self, pgn: str) -> _Obj | None:
        if pgn in self._pg_objs:
            return self._pg_objs[pgn]
        reg = self.pgs().get(pgn)
        if reg is None:
            self._pg_objs[pgn] = None
            return None
        issues = self.pg_issues.setdefault(pgn, [])
        ti = self.tinfo(reg["type"])
        n = 1
        if reg["length"]:
            try:
                n = int(self.value(_lex(reg["length"]), reg["rel"]))
            except Exception as e:  # noqa: BLE001
                issues.append(f"array length {reg['length']}: {e}")
                n = 1
            ti = ("array", ti, n)
        obj = _Obj(reg["name"], ti)
        self._pg_objs[pgn] = obj
        self._steps = 0
        interp = _Interp(self, reg["rel"], obj, issues)
        try:
            if reg["reset"] == "template":
                found = self._template(reg)
                if found is None:
                    issues.append("PG_RESET_TEMPLATE not found")
                else:
                    init, rel = found
                    interp.ctx = rel
                    base = (0,) if reg["length"] else ()
                    interp.apply_init(_Ref(obj, base), self.tinfo(reg["type"]), init)
            elif reg["reset"] == "fn":
                fn = self.func(f"pgResetFn_{reg['name']}", reg["rel"])
                if fn is None:
                    issues.append(f"pgResetFn_{reg['name']} not found")
                else:
                    interp.call(f"pgResetFn_{reg['name']}", [_Ref(obj, ())])
        except (_Syntax, _Unresolved, RecursionError, ValueError, TypeError, KeyError) as e:
            issues.append(f"reset aborted: {type(e).__name__}: {e}")
        return obj

    def _template(self, reg: dict) -> tuple[tuple, str] | None:
        rels = [reg["rel"]] + [r for r, _ in self.files() if r != reg["rel"] and r.endswith(".c")]
        pat = re.compile(rf"\bPG_RESET_TEMPLATE\s*\(\s*{re.escape(reg['type'])}\s*,"
                         rf"\s*{re.escape(reg['name'])}\s*,")
        for rel in rels:
            if "PG_RESET_TEMPLATE" not in "".join(self.src.files[rel].lines):
                continue
            text = self.text(rel)
            m = pat.search(text)
            if m:
                start = text.rfind("(", 0, m.end())
                end = _match(text, start, "(", ")")
                first = text.count("\n", 0, m.end()) + 1
                toks = self.expand(_lex_marked(text[m.end():end - 1], first), rel)
                return _Parser(["{", *toks, "}"], self.type_names()).initializer(), rel
        return None

    def global_obj(self, name: str, ctx: str) -> _Obj | None:
        """A file-scope const array/struct with an initialiser, evaluated into memory."""
        if name in self._globals:
            return self._globals[name]
        self._globals[name] = None
        pat = re.compile(rf"^[ \t]*([\w\s\*]+?)\s*\b{name}\s*((?:\[[^\]]*\]\s*)*)=\s*", re.MULTILINE)
        rels = [ctx] + [r for r, _ in self.files() if r != ctx]
        for rel in rels:
            if rel not in self.src.files or name not in "".join(self.src.files[rel].lines):
                continue
            text = self.text(rel)
            m = pat.search(text)
            if not m:
                continue
            end = text.find(";", m.end())
            if text[m.end():].lstrip().startswith("{"):
                start = text.index("{", m.end())
                end = _match(text, start)
            toks = self.expand(_lex(text[m.end():end]), rel)
            init = _Parser(toks, self.type_names()).initializer()
            ti = self.tinfo(" ".join(w for w in m.group(1).split() if w not in _QUALS))
            for d in reversed(re.findall(r"\[([^\]]*)\]", m.group(2))):
                try:
                    cnt = int(self.value(_lex(d), rel)) if d.strip() else 0
                except Exception:  # noqa: BLE001
                    cnt = 0
                ti = ("array", ti, cnt)
            obj = _Obj(name, ti)
            self._globals[name] = obj
            _Interp(self, rel, obj, []).apply_init(_Ref(obj, ()), ti, init)
            if ti and ti[0] == "array" and not ti[2]:  # `x[] = {...}`: sized by its initialiser
                n = max((k[0] + 1 for k in obj.mem if k and isinstance(k[0], int)), default=0)
                obj.tinfo = ("array", ti[1], n)
            return obj
        return None


def _match_tok(toks: list[str], i: int) -> int:
    depth = 0
    for j in range(i, len(toks)):
        if toks[j] == "(":
            depth += 1
        elif toks[j] == ")":
            depth -= 1
            if depth == 0:
                return j + 1
    return len(toks)


def _cdiv(a, b):
    if isinstance(a, float) or isinstance(b, float):
        return a / b
    q = abs(a) // abs(b)
    return q if (a >= 0) == (b >= 0) else -q


def _binop(op: str, a, bf):
    if op == "&&":
        return int(bool(a) and bool(bf()))
    if op == "||":
        return int(bool(a) or bool(bf()))
    b = bf()
    if op == "+":
        return a + b
    if op == "-":
        return a - b
    if op == "*":
        return a * b
    if op == "/":
        return _cdiv(a, b)
    if op == "%":
        return a - b * _cdiv(a, b)
    if op == "<<":
        return int(a) << int(b)
    if op == ">>":
        return int(a) >> int(b)
    if op == "&":
        return int(a) & int(b)
    if op == "|":
        return int(a) | int(b)
    if op == "^":
        return int(a) ^ int(b)
    return int({"==": a == b, "!=": a != b, "<": a < b, ">": a > b, "<=": a <= b,
                ">=": a >= b}[op])


_INT_CASTS = {"uint8_t": (8, False), "int8_t": (8, True), "uint16_t": (16, False),
              "int16_t": (16, True), "uint32_t": (32, False), "int32_t": (32, True),
              "int": (32, True), "unsigned": (32, False), "unsigned int": (32, False),
              "bool": (1, False), "char": (8, True), "long": (32, True),
              "uint64_t": (64, False), "int64_t": (64, True)}


def _wrap(v, bits: int, signed: bool) -> int:
    v = int(v) & ((1 << bits) - 1)
    return v - (1 << bits) if signed and v >= 1 << (bits - 1) else v


# Reset-code calls that only touch state no CLI setting exposes.
_IGNORED_CALLS = {"parseRcChannels"}  # rxConfig->rcmap, i.e. the `map` command


class _Interp:
    """Executes reset code against _Obj memory. Anything it cannot evaluate raises
    _Unresolved; statement-level failures are recorded as issues and skipped."""

    MAX_STEPS = 200_000

    def __init__(self, model: _Model, ctx: str, obj: _Obj | None = None,
                 issues: list[str] | None = None):
        self.m, self.ctx, self.obj = model, ctx, obj
        self.issues = issues if issues is not None else []
        self.scopes: list[dict] = [{}]
        self.depth = 0
        self.line = 0

    # -- values
    def lookup(self, name: str):
        for sc in reversed(self.scopes):
            if name in sc:
                return sc[name]
        if name in _STDINT:
            return _STDINT[name]
        if name == "NULL":
            return 0
        if name.startswith("DEFIO_TAG__") or name == "IO_TAG_NONE":
            return 0  # pins are board config; the generic target has none
        if _PERIPH.fullmatch(name):  # HAL peripheral instances: only identity matters
            return 0x40000000 + sum(ord(c) * 31 ** k for k, c in enumerate(name)) % 0xFFFFFF
        try:
            return self.m.const(name, self.ctx)
        except _Unresolved:
            pass
        g = self.m.global_obj(name, self.ctx)
        if g is not None:
            return _Ref(g, ())
        raise _Unresolved(name)

    def read(self, ref: _Ref):
        ti = ref.obj.tinfo and self.m.type_at(ref.obj.tinfo, ref.path)
        if ti and ti[0] in ("struct", "array"):
            return ref  # aggregate: copied by write()
        v = ref.obj.mem.get(ref.path)
        if v is None:
            n = len(ref.path)
            if not ti and any(k[:n] == ref.path and len(k) > n for k in ref.obj.mem):
                return ref
            return 0
        return v

    def write(self, ref: _Ref, value) -> None:
        ref.obj.clear(ref.path)
        where = (self.ctx, self.line)
        if isinstance(value, _Ref):
            n = len(value.path)
            for k, v in list(value.obj.mem.items()):
                if k[:n] == value.path:
                    ref.obj.mem[ref.path + k[n:]] = v
                    ref.obj.origin[ref.path + k[n:]] = where
            return
        ref.obj.mem[ref.path] = value
        ref.obj.origin[ref.path] = where

    def lv(self, n) -> _Ref | tuple:
        k = n[0]
        if k == "id":
            for sc in reversed(self.scopes):
                if n[1] in sc:
                    v = sc[n[1]]
                    return v.ref if isinstance(v, _AggLocal) else ("local", sc, n[1])
            v = self.lookup(n[1])
            if isinstance(v, _Ref):
                return v
            raise _Unresolved(f"lvalue {n[1]}")
        if k == "mem":
            base = self.rv(n[1])
            if not isinstance(base, _Ref):
                raise _Unresolved(f"member of non-ref {n}")
            return _Ref(base.obj, base.path + (n[2],))
        if k == "idx":
            base = self.rv(n[1])
            if not isinstance(base, _Ref):
                raise _Unresolved("index of non-ref")
            return _Ref(base.obj, base.path + (int(self.rv(n[2])),))
        if k == "deref":
            v = self.rv(n[1])
            if isinstance(v, _Ref):
                return v
            raise _Unresolved("deref")
        if k == "cast":
            return self.lv(n[2])
        raise _Unresolved(f"lvalue {k}")

    def rv(self, n):
        self.m._steps += 1
        k = n[0]
        if k == "num" or k == "str":
            return n[1]
        if k == "id":
            v = self.lookup(n[1])
            if isinstance(v, _AggLocal):
                return v.ref
            if isinstance(v, _Ref) and v.path == () and v.obj.tinfo and v.obj.tinfo[0] == "scalar":
                return self.read(v)  # a global const scalar
            return v
        if k == "un":
            v = self.rv(n[2])
            if n[1] == "-":
                return -v
            if n[1] == "+":
                return v
            if n[1] == "!":
                return int(not v)
            return ~int(v)
        if k == "bin":
            a = self.rv(n[2])
            if isinstance(a, _Ref) and n[1] in "+-":
                off = int(self.rv(n[3])) * (1 if n[1] == "+" else -1)
                p = a.path
                return _Ref(a.obj, p[:-1] + (p[-1] + off,)) if p and isinstance(p[-1], int) \
                    else _Ref(a.obj, p + (off,))
            return _binop(n[1], a, lambda: self.rv(n[3]))
        if k == "tern":
            return self.rv(n[2]) if self.rv(n[1]) else self.rv(n[3])
        if k == "cast":
            v = self.rv(n[2])
            t = n[1].replace("const", "").strip()
            if t in ("float", "double"):
                return float(v)
            if t in _INT_CASTS and not isinstance(v, (_Ref, str)):
                bits, signed = _INT_CASTS[t]
                return int(bool(v)) if bits == 1 else _wrap(v, bits, signed)
            ti = self.m.tinfo(t)
            if ti and ti[0] == "scalar" and not isinstance(v, (_Ref, str)) and t.endswith("_e"):
                return int(v)
            return v
        if k in ("mem", "idx", "deref"):
            ref = self.lv(n)
            return self.read(ref)
        if k == "addr":
            return self.lv(n[1])
        if k == "assign":
            return self.assign(n)
        if k in ("pre", "post"):
            ref = self.lv(n[2])
            old = self.rv(n[2])
            new = old + (1 if n[1] == "++" else -1)
            self._store(ref, new)
            return new if k == "pre" else old
        if k == "call":
            return self.call_expr(n)
        if k == "comma":
            self.rv(n[1])
            return self.rv(n[2])
        if k == "compound":
            ti = self.m.tinfo(n[1])
            tmp = _Obj("__compound", ti)
            self.apply_init(_Ref(tmp, ()), ti, n[2])
            return _Ref(tmp, ())
        if k == "init":
            tmp = _Obj("__init", None)
            self.apply_init(_Ref(tmp, ()), None, n)
            return _Ref(tmp, ())
        if k == "sizeof":
            raise _Unresolved("sizeof")
        raise _Unresolved(f"rv {k}")

    def _store(self, ref, value) -> None:
        if isinstance(ref, tuple):
            ref[1][ref[2]] = value
        else:
            self.write(ref, value)

    def assign(self, n):
        _, op, lhs, rhs = n
        ref = self.lv(lhs)
        val = self.rv(rhs)
        if op != "=":
            cur = ref[1][ref[2]] if isinstance(ref, tuple) else self.read(ref)
            val = _binop(op[:-1], cur, lambda: val)
        self._store(ref, val)
        return val

    def call_expr(self, n):
        f = n[1]
        if f[0] != "id":
            raise _Unresolved("indirect call")
        name, args = f[1], n[2]
        if name in ("MIN", "MAX"):
            a, b = self.rv(args[0]), self.rv(args[1])
            return min(a, b) if name == "MIN" else max(a, b)
        if name == "ABS":
            return abs(self.rv(args[0]))
        if name in ("constrain", "constrainf"):
            v, lo, hi = (self.rv(a) for a in args)
            return lo if v < lo else hi if v > hi else v
        if name in ("lrintf", "roundf"):
            return int(round(self.rv(args[0])))
        if name == "ARRAYLEN":
            ref = self.lv(args[0]) if args[0][0] != "id" else self.lookup(args[0][1])
            ti = isinstance(ref, _Ref) and self.m.type_at(ref.obj.tinfo, ref.path)
            if ti and ti[0] == "array":
                return ti[2]
            raise _Unresolved("ARRAYLEN")
        if name == "memset":
            ref = self.rv(args[0])
            if isinstance(ref, _Ref):
                ref.obj.clear(ref.path)
                if self.rv(args[1]) != 0:
                    raise _Unresolved("memset non-zero")
            return 0
        if name in ("strcpy", "strncpy"):
            ref, s = self.rv(args[0]), self.rv(args[1])
            if isinstance(ref, _Ref) and isinstance(s, str):
                self.write(ref, s)
                return 0
            raise _Unresolved(name)
        if name in ("UNUSED", "STATIC_ASSERT"):
            return 0
        # PG accessors (osdConfigMutable()) inside helpers point at the PG being reset
        if not args and self.obj is not None and name.removesuffix("Mutable") == self.obj.name:
            return _Ref(self.obj, ())
        return self.call(name, [self.rv(a) for a in args])

    def call(self, name: str, args: list):
        if name in _IGNORED_CALLS:
            return 0
        fn = self.m.func(name, self.ctx)
        if fn is None:
            raise _Unresolved(f"function {name}")
        if self.depth > 12:
            raise _Unresolved("call depth")
        params, body, rel, line0 = fn
        tree = self.m._trees.get((name, rel))
        if tree is None:
            toks = self.m.expand(_lex_marked(body, line0), rel)
            tree = self.m._trees[(name, rel)] = _Parser(toks, self.m.type_names()).block()
        saved = (self.scopes, self.ctx)
        self.scopes = [dict(zip(params, args))]
        self.ctx = rel
        self.depth += 1
        try:
            self.exec(tree)
        except _Return as r:
            return r.value
        finally:
            self.scopes, self.ctx = saved
            self.depth -= 1
        return 0

    # -- statements
    def exec(self, s) -> None:
        if self.m._steps > self.MAX_STEPS:
            raise _Unresolved("step limit")
        k = s[0]
        if k == "block":
            self.scopes.append({})
            try:
                for st in s[1]:
                    self.exec_safe(st)
            finally:
                self.scopes.pop()
        elif k == "expr":
            self.line = s[2] or self.line
            self.rv(s[1])
        elif k == "decl":
            for name, dims, init in s[2]:
                ti = self.m.tinfo(s[1])
                for d in reversed(dims):
                    ti = ("array", ti, int(self.rv(d)) if d is not None else 0)
                if ti and ti[0] in ("struct", "array"):
                    tmp = _Obj(f"local:{name}", ti)
                    if init is not None:
                        self.apply_init(_Ref(tmp, ()), ti, init)
                    self.scopes[-1][name] = _AggLocal(_Ref(tmp, ()))
                else:
                    self.scopes[-1][name] = self.rv(init) if init is not None else 0
        elif k == "if":
            c = self.rv(s[1])
            if c:
                self.exec(s[2])
            elif s[3] is not None:
                self.exec(s[3])
        elif k == "for":
            self.scopes.append({})
            try:
                if s[1] is not None:
                    self.exec(s[1])
                for _ in range(4096):
                    if s[2] is not None and not self.rv(s[2]):
                        break
                    try:
                        self.exec(s[4])
                    except _Break:
                        break
                    except _Continue:
                        pass
                    if s[3] is not None:
                        self.rv(s[3])
            finally:
                self.scopes.pop()
        elif k == "while":
            for _ in range(4096):
                if not self.rv(s[1]):
                    break
                try:
                    self.exec(s[2])
                except _Break:
                    break
                except _Continue:
                    pass
        elif k == "return":
            raise _Return(self.rv(s[1]) if s[1] is not None else None)
        elif k == "break":
            raise _Break
        elif k == "continue":
            raise _Continue
        elif k == "reset":
            self.line = s[4] or self.line
            target = self.rv(s[2])
            if not isinstance(target, _Ref):
                raise _Unresolved("RESET_CONFIG target")
            target.obj.clear(target.path)
            self.apply_init(target, self.m.tinfo(s[1]), s[3])
        elif k == "nop":
            pass
        elif k == "bad":
            raise _Syntax(f"{s[1]} in: {s[2]}")
        else:
            raise _Unresolved(f"statement {k}")

    def exec_safe(self, st) -> None:
        try:
            self.exec(st)
        except (_Return, _Break, _Continue):
            raise
        except (_Unresolved, _Syntax, ValueError, TypeError, KeyError, ZeroDivisionError,
                IndexError, AttributeError) as e:
            self.issues.append(f"{self.ctx}: skipped {st[0]}: {type(e).__name__}: {e}"[:200])

    # -- initialisers
    def apply_init(self, ref: _Ref, ti: tuple | None, init) -> None:
        if init[0] != "init":
            v = self.rv(init)
            if isinstance(v, str) and ti and ti[0] == "array":
                self.write(ref, v)
                return
            if isinstance(v, _Ref) or not ti or ti[0] not in ("struct", "array"):
                self.write(ref, v)
                return
            self._fill(ref, ti, [([], init)], 0)
            return
        self._fill(ref, ti, init[1], 0)

    def _children(self, ti: tuple | None) -> list:
        if ti is None:
            return []
        if ti[0] == "struct":
            f = self.m.fields(ti[1])
            return f[:1] if self.m._structs[ti[1]][0] == "union" else f
        if ti[0] == "array":
            return [(i, ti[1]) for i in range(ti[2] or 0)]
        return []

    def _fill(self, ref: _Ref, ti: tuple | None, items: list, start: int) -> int:
        """Assign `items` into the aggregate at ref; returns items consumed (for elision)."""
        kids = self._children(ti) if ti else []
        keys = [k for k, _ in kids]
        pos = 0
        i = start
        while i < len(items):
            desig, val = items[i][:2]
            if len(items[i]) > 2 and items[i][2]:
                self.line = items[i][2]
            if desig:
                d0 = desig[0]
                if isinstance(d0, str):
                    key = d0
                    if key in keys:
                        pos = keys.index(key)
                elif d0[0] == "index":
                    key = int(self.rv(d0[1]))
                    pos = key
                else:
                    lo, hi = int(self.rv(d0[1])), int(self.rv(d0[2]))
                    for idx in range(lo, hi + 1):
                        cti = self.m.child_type(ti, idx) if ti else None
                        self._assign_item(_Ref(ref.obj, ref.path + (idx,)), cti, desig[1:], val)
                    pos = hi + 1
                    i += 1
                    continue
                cti = self.m.child_type(ti, key) if ti else None
                self._assign_item(_Ref(ref.obj, ref.path + (key,)), cti, desig[1:], val)
                pos += 1
                i += 1
                continue
            if ti is None or (ti[0] == "array" and not ti[2]):
                key, cti = pos, (ti[1] if ti and ti[0] == "array" else None)
            elif pos < len(kids):
                key, cti = kids[pos]
            elif start > 0:
                return i - start  # elided sub-aggregate is full; caller continues
            else:
                self.issues.append(f"excess initializer at {ref.obj.name}{ref.path}")
                break
            sub = _Ref(ref.obj, ref.path + (key,))
            if val[0] != "init" and cti and cti[0] in ("struct", "array") and \
                    not (val[0] == "str" and cti[0] == "array"):
                v = self.rv(val)
                if isinstance(v, _Ref):
                    self.write(sub, v)
                    i += 1
                else:  # brace elision: the flat values fill the sub-aggregate
                    i += self._fill(sub, cti, [([], *it[1:]) for it in items[i:]], 1) or 1
            else:
                self.apply_init(sub, cti, val)
                i += 1
            pos += 1
            if start > 0 and ti and ti[0] != "array" and pos >= len(kids):
                return i - start
            if start > 0 and ti and ti[0] == "array" and ti[2] and pos >= ti[2]:
                return i - start
        return i - start

    def _assign_item(self, ref: _Ref, ti, rest: list, val) -> None:
        if rest:
            self._fill(ref, ti, [(rest, val, self.line)], 0)
        else:
            ref.obj.clear(ref.path)
            self.apply_init(ref, ti, val)


# ----------------------------------------------------------------------- settings

@dataclass
class _Entry:
    name: str
    line: int
    sid: int
    vtype: str
    section: str
    mode: str
    cfg: str
    cfg_toks: list
    pgn: str
    ptype: str
    member: list
    elem: list | None


def _parse_value_table(m: _Model) -> list[_Entry]:
    f = m.src.files["cli/settings.c"]
    text = "\n".join(f.lines)
    start = re.search(r"\bclivalue_t\s+valueTable\s*\[\s*\]\s*=\s*\{", text)
    if not start:
        raise RuntimeError("valueTable not found")
    end = _match(text, start.end() - 1)
    body_start = start.end()
    # walk items at depth 0 inside the table, remembering the line each starts on
    entries: list[_Entry] = []
    i, depth, item_start = body_start, 0, body_start
    items: list[tuple[int, str]] = []
    while i < end - 1:
        c = text[i]
        if c == '"':
            i = text.index('"', i + 1) + 1
            while text[i - 2] == "\\":
                i = text.index('"', i) + 1
            continue
        if c in "({[":
            depth += 1
        elif c in ")}]":
            depth -= 1
        elif c == "," and depth == 0:
            items.append((item_start, text[item_start:i]))
            item_start = i + 1
        i += 1
    items.append((item_start, text[item_start:end - 1]))
    for pos, chunk in items:
        if not chunk.strip():
            continue
        lead = len(chunk) - len(chunk.lstrip())
        line = text.count("\n", 0, pos + lead)
        sid = f.sids[line]
        toks = list(_lex(chunk))
        if toks and toks[0] != "{":  # macro producing records (GYRO_DEVICE_RECORDS)
            try:
                toks = m.expand(toks, "cli/settings.c")
            except _Unresolved:
                continue
        k = 0
        while k < len(toks):
            if toks[k] != "{":
                k += 1
                continue
            j = k
            d = 0
            while j < len(toks):
                d += toks[j] in ("{", "(", "[")
                d -= toks[j] in ("}", ")", "]")
                j += 1
                if d == 0:
                    break
            e = _entry(m, toks[k + 1:j - 1], line + 1, sid)
            if e:
                entries.append(e)
            k = j
    return entries


def _entry(m: _Model, toks: list[str], line: int, sid: int) -> _Entry | None:
    parts = _split_top(toks)
    if len(parts) < 5:
        return None
    name_toks = m.expand(parts[0], "cli/settings.c")
    if not name_toks or not all(t.startswith('"') for t in name_toks):
        return None
    name = "".join(_unescape(t[1:-1]) for t in name_toks)
    flags = [t for t in parts[1] if _is_id(t)]
    vtype = next((_VAR_TYPES[t] for t in flags if t in _VAR_TYPES), "uint8")
    section = next((_SECTIONS[t] for t in flags if t in _SECTIONS), "master")
    mode = next((_MODES[t] for t in flags if t in _MODES), "direct")
    cfg_t = parts[2]
    cm = re.match(r"\.\s*config\s*\.\s*(\w+(?:\s*\.\s*\w+)?)\s*=", " ".join(cfg_t))
    cfg, cfg_toks = "", []
    if cm:
        cfg = cm.group(1).replace(" ", "")
        eq = cfg_t.index("=")
        inner = cfg_t[eq + 1:]
        if inner and inner[0] == "{":
            inner = inner[1:-1]
        cfg_toks = _split_top(inner)
    pgn = " ".join(parts[3])
    off = parts[4]
    if off and off[0] == "offsetof":
        args = _split_top(off[2:-1])
        ptype, member, elem = " ".join(args[0]), args[1], None
    elif off and off[0] == "PG_ARRAY_ELEMENT_OFFSET":
        args = _split_top(off[2:-1])
        ptype, elem, member = " ".join(args[0]), args[1], args[2]
    else:
        return None
    return _Entry(name, line, sid, vtype, section, mode, cfg, cfg_toks, pgn, ptype,
                  member, elem)


def _member_path(m: _Model, member: list[str], ctx: str) -> tuple:
    path: list = []
    k = 0
    while k < len(member):
        t = member[k]
        if t == ".":
            k += 1
            continue
        if t == "[":
            j = member.index("]", k)
            path.append(int(m.value(member[k + 1:j], ctx)))
            k = j + 1
            continue
        path.append(t)
        k += 1
    return tuple(path)


def _lookup_tables(m: _Model) -> tuple[list[tuple[str, object]], dict[str, list[str | None]]]:
    """Active lookupTables[] records (array name, value count) by index, and the arrays."""
    rel = "cli/settings.c"
    text = m.text(rel)
    lt = re.search(r"\blookupTableEntry_t\s+lookupTables\s*\[\s*\]\s*=\s*\{", text)
    records: list[tuple[str, object]] = []
    if lt:
        body = _lex(text[lt.end():_match(text, lt.end() - 1) - 1])
        for item in _split_top(body):
            if item[:2] == ["LOOKUP_TABLE_ENTRY", "("]:
                records.append((item[2], None))
            elif item and item[0] == "{":
                inner = _split_top(item[1:-1])
                records.append((inner[0][0], inner[1] if len(inner) > 1 else None))
    arrays: dict[str, list[str | None]] = {}
    pat = re.compile(r"\bchar\s*\*\s*(?:const\s*)?(\w+)\s*\[([^\]]*)\]\s*=\s*\{")
    wanted = {n for n, _ in records}
    for frel, f in m.files():
        joined = "".join(f.lines)
        if not any(n in joined for n in wanted):
            continue
        ftext = m.text(frel)
        for am in pat.finditer(ftext):
            if am.group(1) not in wanted or am.group(1) in arrays:
                continue
            body = ftext[am.end() - 1:_match(ftext, am.end() - 1)]
            try:
                init = _Parser(m.expand(_lex(body), frel)).initializer()
                interp = _Interp(m, frel)
                vals: dict[int, str | None] = {}
                pos = 0
                for desig, v, *_ in init[1]:
                    if desig and not isinstance(desig[0], str):
                        pos = int(interp.rv(desig[0][1]))
                    vals[pos] = v[1] if v[0] == "str" else None
                    pos += 1
                size = max(vals) + 1 if vals else 0
                if am.group(2).strip():
                    size = int(m.value(_lex(am.group(2)), frel))
                arrays[am.group(1)] = [vals.get(k) for k in range(size)]
            except (_Syntax, _Unresolved, ValueError, TypeError) as e:
                m.notes.append(f"lookup array {am.group(1)}: {e}")
    out = []
    for name, count in records:
        vals = arrays.get(name)
        if vals is not None and count is not None and not (count and count[0] == "ARRAYLEN"):
            try:
                vals = (vals + [None] * 256)[:int(m.value(count, rel))]
            except (_Unresolved, _Syntax, ValueError, TypeError):
                pass
        out.append((name, vals))
    return out, arrays


def _table_words(name: str) -> set[str]:
    name = re.sub(r"^(TABLE_|lookupTable|lookup)", "", name)
    words = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", name.replace("_", " "))
    syn = {"lowpass": "lpf", "altitude": "alt"}
    return {syn.get(w.lower(), w.lower()) for w in words} - {"type", "mode", "names", "source"}


def _same_table(a: str, b: str) -> bool:
    """Sanity check that TABLE_X indexes an array named like it (TABLE_GYRO_LPF_TYPE may
    legitimately share lookupTableLowpassType): they must share a word."""
    flat = [re.sub(r"^(TABLE_|lookupTable|lookup)", "", x).replace("_", "").lower() for x in (a, b)]
    return bool(_table_words(a) & _table_words(b)) or flat[0] in flat[1] or flat[1] in flat[0]


def _fmt_default(m: _Model, e: _Entry, obj: _Obj, path: tuple, table: list | None,
                 array_len: int, bitpos: int) -> tuple[str | None, bool]:
    """CLI-formatted default, and whether reset code explicitly set it."""
    interp = _Interp(m, "cli/settings.c", obj)
    touched = any(path[:len(t)] == t for t in obj.touched) or \
        any(k[:len(path)] == path for k in obj.mem)
    bits, signed = _BITS[e.vtype], e.vtype.startswith("int")
    if e.mode == "array":
        vals = []
        for i in range(array_len):
            v = obj.mem.get(path + (i,), 0)
            vals.append(str(_wrap(v, bits, signed)))
        return ",".join(vals), touched
    if e.mode == "string":
        v = obj.mem.get(path)
        if not isinstance(v, str):
            chars = []
            for i in range(256):
                c = obj.mem.get(path + (i,), 0)
                if not c:
                    break
                chars.append(chr(int(c)))
            v = "".join(chars)
        return (v or "-"), touched
    raw = interp.read(_Ref(obj, path))
    if isinstance(raw, (_Ref, str)):
        return None, touched
    v = _wrap(raw, bits, signed)
    if e.mode == "bitset":
        return ("ON" if v & (1 << bitpos) else "OFF"), touched
    if e.mode == "lookup":
        if table is None:
            return None, touched
        if 0 <= v < len(table) and table[v] is not None:
            return table[v], touched
        return None, touched
    return str(v), touched


def _row(m: _Model, e: _Entry, tables: list) -> dict:
    ctx = "cli/settings.c"
    v = m.src.version
    row: dict = {"firmware": "betaflight", "version": v, "name": e.name,
                 "scope": e.section, "type": f"{e.vtype} {e.mode}",
                 "default_value": None, "min": None, "max": None, "allowed": None,
                 "condition": _pretty_cond(m.src.stacks[e.sid]),
                 "source": f"betaflight-{v}/src/main/{m.src.settings_rel}:{e.line}",
                 "default_source": None, "description": None, "units": None,
                 "_active": m.line_on(ctx, e.line - 1), "_issues": []}
    table: list | None = None
    array_len = bitpos = 0
    try:
        vals = [m.value(t, ctx) for t in e.cfg_toks]
    except (_Unresolved, _Syntax, ValueError, TypeError) as ex:
        vals = []
        row["_issues"].append(f"config: {ex}")
    if e.mode == "lookup" and vals:
        idx = int(vals[0])
        tok = e.cfg_toks[0][0] if e.cfg_toks and e.cfg_toks[0] else ""
        if 0 <= idx < len(tables) and tables[idx][1] is not None:
            table = tables[idx][1]
            row["allowed"] = [x for x in table if x is not None]
            row["_table"] = (tok, tables[idx][0])
        else:
            row["_issues"].append(f"lookup table {tok} unresolved")
    elif e.mode == "bitset":
        row["allowed"] = ["OFF", "ON"]
        bitpos = int(vals[0]) if vals else 0
    elif e.mode == "array" and vals:
        array_len = int(vals[0])
    elif e.mode == "string" and len(vals) >= 2:
        row["_strlen"] = f"{int(vals[0])} - {int(vals[1])}"
    elif e.mode == "direct" and vals:
        # the CLI reads the config union through the member its type implies
        word = 0
        if e.cfg in ("minmax", "minmaxUnsigned") and len(vals) >= 2:
            word = (int(vals[0]) & 0xFFFF) | ((int(vals[1]) & 0xFFFF) << 16)
        elif e.cfg in ("u32Max", "d32Max"):
            word = int(vals[0]) & 0xFFFFFFFF
        if e.vtype == "uint32":
            row["min"], row["max"] = "0", str(word)
        elif e.vtype == "int32":
            d = _wrap(word, 32, True)
            row["min"], row["max"] = str(-d), str(d)
        elif e.vtype in ("uint8", "uint16"):
            row["min"], row["max"] = str(word & 0xFFFF), str(word >> 16)
        else:
            row["min"], row["max"] = str(_wrap(word, 16, True)), str(_wrap(word >> 16, 16, True))
    field_txt = " ".join(e.member).replace(" . ", ".").replace(" [ ", "[").replace(" ]", "]")
    row["extra"] = {"pg": e.pgn, "struct": e.ptype, "field": field_txt}
    if array_len:
        row["extra"]["array_length"] = array_len
    if "_strlen" in row:
        row["extra"]["string_length"] = row.pop("_strlen")
    reg = m.pgs().get(e.pgn)
    if reg is None:
        row["_issues"].append(f"no PG registration for {e.pgn}")
        return row
    row["extra"]["pg"] = reg["pgn"]
    if e.elem is not None:
        row["extra"]["element"] = " ".join(e.elem)
    try:
        path = _member_path(m, e.member, ctx)
        idx = int(m.value(e.elem, ctx)) if e.elem is not None else 0
        if reg["length"]:
            path = (idx,) + path
        elif idx:
            row["_issues"].append(f"element {idx} of non-array PG")
        obj = m.pg_obj(e.pgn)
        if obj is not None:
            dv, touched = _fmt_default(m, e, obj, path, table, array_len, bitpos)
            row["default_value"], row["_explicit"] = dv, touched
            if dv is not None:
                row["default_source"] = "source"
            where = obj.origin.get(path) or next(
                (w for k, w in obj.origin.items() if k[:len(path)] == path), None)
            if where:
                deps = m.alternatives(*where)
                if deps:
                    row["extra"]["default_depends_on"] = deps
    except (_Unresolved, _Syntax, ValueError, TypeError) as ex:
        row["_issues"].append(f"default: {ex}")
    return row


def _rows(m: _Model) -> dict[str, dict]:
    tables, _ = _lookup_tables(m)
    rows: dict[str, dict] = {}
    for e in _parse_value_table(m):
        prev = rows.get(e.name)
        if prev is not None and (prev["_active"] or not m.line_on("cli/settings.c", e.line - 1)):
            continue  # same name in an #else branch: keep the live one
        rows[e.name] = _row(m, e, tables)
    return rows


def _extract(version: str, kind: str) -> tuple[list[dict], _Model]:
    m = _model(version, kind)
    rows = _rows(m)
    if kind == "generic" and any(not r["_active"] for r in rows.values()):
        # settings that need a build mode the generic model leaves off (wing, race-pro,
        # other MCUs): describe them as built with every feature on
        alt = _rows(_model(version, "all"))
        for name, r in rows.items():
            a = alt.get(name)
            if not r["_active"] and a is not None:
                how = ("all-features build" if a["_active"]
                       else "best effort: guard unmet in modelled builds")
                a = dict(a, _active=False, condition=r["condition"], source=r["source"])
                a["extra"] = dict(a["extra"], described_by=how)
                rows[name] = a
    return list(rows.values()), m


_MODELS: dict[tuple[str, str], _Model] = {}


def _model(version: str, kind: str) -> _Model:
    key = (version, kind)
    if key not in _MODELS:
        _MODELS[key] = _Model(_source(version), kind)
    return _MODELS[key]


@cache
def _source(version: str) -> _Source:
    return _Source(version)


@cache
def _extract_cached(version: str, kind: str) -> list[dict]:
    return _extract(version, kind)[0]


@cache
def _sitl(version: str) -> dict | None:
    d = load_harvest(version)
    if d is None:
        return None
    params = dict(d.get("params") or {})
    # bf_sitl's `get` parser only matches lowercase names, so camelCase settings
    # (gyro_1_i2cBus) are missing; `dump all` on a fresh EEPROM still shows their default.
    for m in re.finditer(r"^set (\w+) = (.*?)\s*$", d.get("dump_all", ""), re.MULTILINE):
        if m.group(1) not in params and not m.group(1).islower():
            params[m.group(1)] = {"default": m.group(2), "scope": "master", "from_dump": True}
    return params or None


def _public(row: dict) -> dict:
    return {k: v for k, v in row.items() if not k.startswith("_")}


# -------------------------------------------------------------------------- API

def parse_version(version: str) -> list[dict]:
    rows = [dict(r) for r in _extract_cached(version, "generic")]
    sitl = _sitl(version)
    sitl_rows = {r["name"]: r for r in _extract_cached(version, "sitl")} if sitl else {}
    out = []
    for r in rows:
        extra = dict(r["extra"])
        if not r["_active"]:
            extra["in_generic_build"] = False
        if r["scope"] == "hardware":
            extra["board_dependent"] = True  # board config.h normally overrides these
        s = sitl.get(r["name"]) if sitl else None
        if s is not None:
            sm = sitl_rows.get(r["name"], {})
            gen, smod, truth = r["default_value"], sm.get("default_value"), s["default"]
            if gen == truth:
                r["default_source"] = "sitl"
            elif smod == truth and gen is not None:
                extra["sitl_default"] = truth  # SITL target config differs from a real FC
                extra["target_dependent"] = True
            elif gen is None or gen == smod:
                # the extractor got SITL wrong too: trust the compiled firmware
                if gen is not None:
                    extra["static_default"] = gen
                r["default_value"], r["default_source"] = truth, "sitl"
            else:
                extra["sitl_default"] = truth
                extra["target_dependent"] = True
        if r["default_source"] == "source" and not r.get("_explicit", True):
            extra["default_basis"] = "zero-init"  # reset code never sets it; PG memory starts zeroed
        r["extra"] = extra
        out.append(_public(r))
    return out


def all_params() -> list[dict]:
    rows = []
    for v in BF_VERSIONS:
        main = SOURCES / f"betaflight-{v}" / "src" / "main"
        if (main / "cli" / "settings.c").exists() or (main / "interface" / "settings.c").exists():
            rows.extend(parse_version(v))
    return rows


def validate(version: str) -> dict:
    """Static extraction under the SITL model vs the SITL harvest."""
    sitl = _sitl(version)
    if sitl is None:
        return {"version": version, "sitl": False}
    rows, m = _extract(version, "sitl")
    mine = {r["name"]: r for r in rows if r["_active"]}
    gen = {r["name"]: r for r in _extract_cached(version, "generic")}
    overlap = sorted(set(mine) & set(sitl))
    res: dict = {"version": version, "sitl": True, "sitl_settings": len(sitl),
                 "static_sitl_model_settings": len(mine), "overlap": len(overlap),
                 "only_in_sitl": sorted(set(sitl) - set(mine)),
                 "only_in_static_sitl_model": sorted(set(mine) - set(sitl))}
    agree = {"default": 0, "range": 0, "allowed": 0, "scope": 0}
    total = {"default": 0, "range": 0, "allowed": 0, "scope": 0}
    mismatches = []
    gen_vs_sitl = []
    for name in overlap:
        r, s = mine[name], sitl[name]
        total["default"] += 1
        if r["default_value"] == s["default"]:
            agree["default"] += 1
        else:
            mismatches.append({"name": name, "field": "default", "static": r["default_value"],
                               "sitl": s["default"], "issues": r["_issues"][:2]})
        g = gen.get(name)
        if g and g["default_value"] != s["default"]:
            gen_vs_sitl.append((name, g["default_value"], s["default"]))
        if "min" in s:
            total["range"] += 1
            if (r["min"], r["max"]) == (s["min"], s["max"]):
                agree["range"] += 1
            else:
                mismatches.append({"name": name, "field": "range", "static": [r["min"], r["max"]],
                                   "sitl": [s["min"], s["max"]]})
        for key in ("array_length", "string_length"):
            if key in s:
                total["range"] += 1
                mine_len = r["extra"].get(key)
                if str(mine_len) == str(s[key]):
                    agree["range"] += 1
                else:
                    mismatches.append({"name": name, "field": key, "static": mine_len, "sitl": s[key]})
        if "values" in s:
            total["allowed"] += 1
            if r["allowed"] == s["values"]:
                agree["allowed"] += 1
            else:
                mismatches.append({"name": name, "field": "allowed", "static": r["allowed"],
                                   "sitl": s["values"]})
        if s.get("from_dump"):
            continue  # no scope/range info recovered for these
        total["scope"] += 1
        scope = "master" if r["scope"] == "hardware" else r["scope"]
        if scope == s["scope"]:
            agree["scope"] += 1
        else:
            mismatches.append({"name": name, "field": "scope", "static": r["scope"], "sitl": s["scope"]})
    res["agreement"] = {k: f"{agree[k]}/{total[k]}" for k in agree}
    res["default_agreement_pct"] = round(100 * agree["default"] / max(total["default"], 1), 1)
    res["mismatches"] = mismatches
    res["generic_default_differs_from_sitl"] = gen_vs_sitl
    tables = [r["_table"] for r in rows if "_table" in r]
    res["table_name_mismatch"] = sorted({(a, b) for a, b in tables if not _same_table(a, b)})
    res["pg_issues"] = {k: v for k, v in m.pg_issues.items() if v}
    return res


def _summary(version: str) -> None:
    rows = parse_version(version)
    by_src: dict[str, int] = {}
    for r in rows:
        by_src[str(r["default_source"])] = by_src.get(str(r["default_source"]), 0) + 1
    with_def = sum(r["default_value"] is not None for r in rows)
    inactive = sum(r["extra"].get("in_generic_build") is False for r in rows)
    optdep = sum("default_depends_on" in r["extra"] for r in rows)
    print(f"{version}: {len(rows)} settings ({inactive} not in the generic build), "
          f"{with_def} with default {by_src}, {optdep} build-option dependent")
    v = validate(version)
    if not v.get("sitl"):
        print("   no SITL harvest: static only, unvalidated")
        return
    print(f"   SITL {v['sitl_settings']} settings vs static SITL-model "
          f"{v['static_sitl_model_settings']}; overlap {v['overlap']}")
    print(f"   agreement {v['agreement']} -> defaults {v['default_agreement_pct']}%")
    if v["only_in_sitl"] or v["only_in_static_sitl_model"]:
        print(f"   only in SITL: {v['only_in_sitl']}; only in static: {v['only_in_static_sitl_model']}")
    for mm in v["mismatches"][:40]:
        print(f"   MISMATCH {mm}")
    if v["table_name_mismatch"]:
        print(f"   TABLE_* vs array name check: {v['table_name_mismatch']}")
    tdep = ", ".join(f"{n}={g} (sitl {s})" for n, g, s in v["generic_default_differs_from_sitl"])
    print(f"   generic != SITL (target dependent): {tdep}")


if __name__ == "__main__":
    import sys
    for ver in sys.argv[1:] or BF_VERSIONS:
        if (SOURCES / f"betaflight-{ver}" / "src" / "main" / "cli" / "settings.c").exists():
            _summary(ver)
