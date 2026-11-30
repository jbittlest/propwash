"""Board hardware database, parsed from the board definitions the firmware is built from.

Rows answer "what gyro/OSD/UARTs does board X have?" and "which boards have Y?" from
source rather than vendor marketing. Each source needs its own reading:

* Betaflight config.h lists every *driver* a board may need across production runs, so
  several USE_GYRO_SPI_* lines usually mean one gyro with several possible part numbers;
  gyro positions come from GYRO_n_CS_PIN. Conditionals are evaluated with no build
  options set, and defines from skipped branches (MSP_DISPLAYPORT_UART under USE_OSD_HD,
  GPS_UART under USE_GPS) are kept, labelled with their condition.
* ArduPilot hwdef.dat is resolved the way chibios_hwdef.py does it: `include` relative to
  the including file, later lines win, `undef` removes. IMU lines sharing a chip-select
  are probe alternatives (one footprint, several parts) and BOARD_MATCH splits one hwdef
  into vendor variants, so IMU count = distinct chip-selects per variant. The sparse
  clone omits *.inc files (CubeOrange's whole pin map lives in one); they are read via
  git, which the blob:none partial clone fetches on first use.
* iNav: one target.h serves several CMake targets (MATEKF405, MATEKF405OSD...), so it is
  preprocessed once per target with that target's name defined.
* ExpressLRS: targets.json plus the hardware layout JSON each device references, with the
  device's overlay applied on top.
* AM32: one targets.h with an #ifdef block per ESC; the MCU comes from its HARDWARE_GROUP.

Sensor lists are the chips the firmware probes for, which for multi-driver boards is a
superset of what any single board carries; summaries say "or" where that applies.
"""

from __future__ import annotations

import json
import posixpath
import re
import subprocess
from collections.abc import Iterable
from functools import cache
from pathlib import Path
from urllib.parse import quote

from ..fetch import INAV_VERSIONS, REPOS
from ..paths import SOURCES
from .docs import _doc_chunks

_REPO = {r.key: r for r in REPOS}
FW_LABEL = {"betaflight": "Betaflight", "ardupilot": "ArduPilot", "inav": "iNav",
            "elrs": "ExpressLRS", "am32": "AM32"}


def _blob(key: str, rel: str, anchor: str = "") -> str:
    """GitHub URL of a file in one of fetch.REPOS, at the ref we cloned."""
    repo = _REPO[key]
    return f"https://github.com/{repo.slug}/blob/{repo.ref}/{quote(rel)}{anchor}"


def _norm(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", s.upper())


def _natural(s: str) -> tuple:
    return tuple(int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s))


# ---------------------------------------------------------------- manufacturers

# Betaflight's registry (betaflight/config Manufacturers.md) gives legal names; these are the
# brand names pilots search by. Codes not listed here fall back to that file if the clone
# has it, else stay as the bare code.
BF_MANUFACTURERS = {
    "ACRO": "ARCROBO", "AEDR": "AEDROX", "AERO": "AeroCogito", "AFNG": "AlienFlight NG",
    "AIKO": "AIKON", "AIRB": "Airbot", "AKIN": "AKINGFPV", "ALWH": "Alienwhoop",
    "ANYL": "AnyLeaf", "APEX": "Apexfpv", "ARKE": "ARK Electronics", "ASKY": "AcroSky",
    "AXFL": "Axisflying", "BEFH": "BETAFPV", "BKMN": "BLCKMN", "BKRC": "BAYCK RC",
    "BLDY": "BotLab Dynamics", "BROT": "Brotherhobby", "BSTF": "BEASTFPV", "CADX": "Caddx",
    "CCRC": "Sunhey Now (CCRC)", "CLRA": "CLRacing", "CYCL": "CycloneRC", "DAFP": "DarwinFPV",
    "DAKE": "DAKEFPV", "DALR": "DALRC", "DARK": "Darkmatter", "DERC": "DemonRC",
    "DFRA": "Drone FPV Racer", "DFRC": "DreamFly (Jingfei)", "DIAT": "Diatone",
    "DOLP": "DolphinRC", "DPDS": "Deepspace FPV", "DRCL": "dronercland", "DREA": "DREAMRC",
    "DRNR": "Droneer", "DRRC": "DroidRC", "DYST": "DYS", "EACH": "Eachine",
    "EASP": "Ewing Aerospace", "EMAX": "EMAX", "EXUA": "EXUAV FPV", "FFPV": "Furious FPV",
    "FFRC": "FlyFishRC", "FISM": "Micheng Innovation", "FLAO": "FLAO (Sunrise Model)",
    "FLCO": "Flycolor", "FLHB": "Flash Hobby", "FLHI": "Fly High", "FLLF": "Flying Lemon FPV",
    "FLMO": "FlyMod", "FLON": "FlightOne", "FLTE": "FLYTEX", "FLWO": "Flywoo",
    "FLYS": "FlySpark", "FOXE": "Foxeer", "FPVM": "FPV Model", "FRSK": "FrSky",
    "GEEL": "Geelang", "GEFP": "GetFPV", "GEPR": "GEPRC", "GEUP": "Gear Up", "GFPV": "GE-FPV",
    "GMRC": "Great Mountain RC", "HAMO": "Happymodel", "HARC": "HAKRC", "HBRD": "Hummingbird",
    "HBRO": "Holybro", "HDZO": "HDZero (Divimath)", "HEBI": "High Energy Bili (Coddar)",
    "HENA": "Heli-Nation", "HFOR": "HIFIONRC", "HGLR": "HGLRC", "HNEC": "NIDICI",
    "HOWI": "Hobbywing", "IFRC": "iFlight", "JHEF": "JHEMCU", "KLEE": "WhitenoiseFPV",
    "KONX": "Konex", "LDAR": "LDARC", "LMNR": "Lumenier", "MADF": "madflight",
    "MARC": "Mayhem RC", "MEPS": "MepsKing", "MERA": "MerakRC", "MICO": "MicoAir",
    "MOLA": "MotoLab", "MOQU": "Modd Quad", "MTKS": "Matek", "MZGC": "Manaz GCS",
    "NAMO": "NamimnoRC", "NEBD": "NewBeeDrone", "NERC": "NeutronRC", "NGUA": "NG.UAVP",
    "NYXT": "Nyxtronics", "ODTY": "OddityRC", "OPEN": "OpenPilot", "ORBT": "Orbit Technology",
    "ORQA": "Orqa", "OXBT": "Oxbot", "PRIN": "PrincipIoT", "PYDR": "Pyro-Drone",
    "PYID": "PYI Technologies", "RALI": "RadioLink", "RASP": "Raspberry Pi",
    "RAST": "Racerstar", "RCTI": "RCTimer", "RDMS": "RadioMaster", "RUSH": "RUSH FPV",
    "SDRC": "SDModel", "SFLY": "Macfos (SimpliFly)", "SJET": "Aocoda-RC (Jiufang)",
    "SKST": "Skystars", "SKZO": "SkyZone", "SLGD": "Sologood RC", "SNMT": "NewMumu (nVision)",
    "SPBE": "SpeedyBee", "SPCM": "SPCMaker", "SPDX": "Spedix", "SPRO": "SP Racing",
    "SQRE": "SEQURE", "SSAK": "Dezhou Yingfei", "STBE": "StingBee",
    "STMI": "STMicroelectronics", "SU25": "Sub250", "TACO": "Taco RC", "TCMM": "TCMM",
    "TEBS": "Team BlackSheep", "TJRC": "TJRC", "TMTR": "T-Motor", "TTRH": "TransTEC",
    "TURC": "TuneRC", "VGRC": "V-GOOD", "VIVA": "VivaFPV", "VWIN": "Xinchuang Technology",
    "WDIY": "WDIY", "WIZZ": "WIZZ", "WRPL": "Warp Labs", "YUPF": "YuPiFC", "YYRC": "JLDZ",
    "ZEEZ": "Zeez RC", "ZERO": "Zerodrag", "ZEXM": "ZEX FPV",
    "CUST": "Custom/homebrew", "FOSS": "Open-source design", "COMM": "Community definition",
    "LEGA": "Legacy (unmaintained)", "ATRY": "Artery", "BTFL": "Betaflight (SITL)",
}
_RESERVED = {"CUST", "FOSS", "COMM", "LEGA", "BTFL"}

# Name prefixes for boards outside Betaflight's registry (mostly ArduPilot).
_EXTRA_ALIASES = {
    "cube": "CubePilot", "cuav": "CUAV", "mro": "mRo", "ark": "ARK Electronics",
    "kakute": "Holybro", "durandal": "Holybro", "pix32v6": "Holybro", "pixhawk4": "Holybro",
    "pixhawk5x": "Holybro", "pixhawk6c": "Holybro", "pixhawk6x": "Holybro",
    "mamba": "Diatone", "blitz": "iFlight", "omnibus": "Airbot", "aocoda": "Aocoda-RC (Jiufang)",
    "tbs": "Team BlackSheep", "sierra": "Sierra Aerospace", "siyi": "SIYI", "atomrc": "AtomRC",
    "qiotek": "QioTek", "yjuav": "YJUAV", "corvon": "CORVON", "aerofox": "AeroFox",
    "3dr": "3DR", "zubax": "Zubax", "hitec": "Hitec", "freefly": "Freefly",
    "modalai": "ModalAI", "botblox": "BotBlox", "nucleo": "STMicroelectronics",
    "crazyflie": "Bitcraze", "skyviper": "SkyViper", "vrbrain": "Virtual Robotix",
    "vrcore": "Virtual Robotix", "vrubrain": "Virtual Robotix", "orbit": "Orbit Technology",
    "jhe": "JHEMCU", "tekko32": "Holybro", "xrotor": "Hobbywing",
    "lmnr": "Lumenier", "neutron": "NeutronRC", "deepspace": "Deepspace FPV",
    "vimdrones": "VimDrones", "flipsky": "Flipsky",
}


@cache
def _bf_manufacturer_names() -> dict[str, str]:
    names = dict(BF_MANUFACTURERS)
    registry = SOURCES / "betaflight-config" / "Manufacturers.md"
    if registry.exists():
        for code, name in re.findall(r"^\|([A-Z0-9]{4})\|([^|]+)\|", registry.read_text(), re.M):
            names.setdefault(code, name.strip())
    return names


@cache
def _bf_board_brands() -> dict[str, str]:
    """Betaflight target name -> brand, straight from the configs/<MFG>/<BOARD>/ layout."""
    names = _bf_manufacturer_names()
    return {p.parent.name: names.get(p.parent.parent.name, p.parent.parent.name)
            for p in (SOURCES / "betaflight-config" / "configs").glob("*/*/config.h")}


@cache
def _brand_aliases() -> list[tuple[str, str]]:
    aliases = {k.upper(): v for k, v in _EXTRA_ALIASES.items()}
    for code, brand in BF_MANUFACTURERS.items():
        key = _norm(brand.split("(")[0])
        if code not in _RESERVED and len(key) >= 4:
            aliases.setdefault(key, brand)
    return sorted(aliases.items(), key=lambda kv: -len(kv[0]))


def _guess_brand(name: str) -> str | None:
    """Brand by name prefix, else by the Betaflight target sharing the name's brand stem."""
    n = _norm(name)
    for alias, brand in _brand_aliases():
        if n.startswith(alias):
            return brand
    bf = _bf_board_brands()
    if name.upper() in bf:
        return bf[name.upper()]
    # MATEKH743 vs MATEKF405: the shared prefix must cover the leading letters up to the MCU
    # family letter, which stops FLYINGRCF4 matching FLYINGLEMON.
    stem = re.match(r"[A-Z]*", n).group()
    best, best_len = None, 0
    for other, brand in bf.items():
        o = _norm(other)
        k = next((i for i, (a, b) in enumerate(zip(n, o)) if a != b), min(len(n), len(o)))
        if k > best_len:
            best, best_len = brand, k
    return best if best_len >= max(5, len(stem) - 1) else None


# ---------------------------------------------------------------- C preprocessing

_DIRECTIVE = re.compile(r"^\s*#\s*(\w+)\s*(.*)$")
_TOKEN = re.compile(r"0[xX][0-9a-fA-F]+|\d+[uUlL]*|\w+|&&|\|\||==|!=|<=|>=|<<|>>|[!<>()+\-*/%~&|^]")
_PYOP = {"&&": " and ", "||": " or ", "!": " not ", "/": "//"}


def _c_lines(text: str) -> list[str]:
    """Comment-free lines with continuations joined, keeping line numbering."""
    text = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group().count("\n"), text, flags=re.S)
    out, buf = [], ""
    for raw in text.splitlines():
        line = re.sub(r"//.*", "", raw).rstrip()
        if line.endswith("\\"):
            buf += line[:-1] + " "
            out.append("")
            continue
        out.append(buf + line)
        buf = ""
    return out


def _read_c(path: Path, depth: int = 0) -> list[str]:
    """_c_lines with local `#include "x.h"` inlined (iNav targets share headers this way)."""
    out = []
    for line in _c_lines(path.read_text(errors="replace")):
        m = re.match(r'\s*#\s*include\s+"([^"]+)"', line)
        inc = path.parent / m.group(1) if m else None
        out += _read_c(inc, depth + 1) if inc and inc.is_file() and depth < 4 else [line]
    return out


def _eval(expr: str, defs: dict[str, str]) -> bool:
    expr = re.sub(r"defined\s*\(\s*(\w+)\s*\)|defined\s+(\w+)",
                  lambda m: "1" if (m.group(1) or m.group(2)) in defs else "0", expr)
    out = []
    for tok in _TOKEN.findall(expr):
        if tok[0].isdigit():
            out.append(str(int(tok.rstrip("uUlL"), 16 if tok[:2] in ("0x", "0X") else 10)))
        elif tok[0].isalpha() or tok[0] == "_":
            v = defs.get(tok, "").strip()
            out.append(v if re.fullmatch(r"\d+", v) else "0")
        else:
            out.append(_PYOP.get(tok, tok))
    try:
        return bool(eval("".join(out), {"__builtins__": {}}, {}))  # only ints and operators
    except Exception:
        return False


def _preprocess(lines: Iterable[str], env: Iterable[str] = ()
                ) -> tuple[dict[str, str], dict[str, dict], list[str]]:
    """Evaluate #if/#ifdef/#define/#undef. Returns active defines, defines seen only in
    skipped branches (with the governing condition), and active non-directive lines."""
    defs = {e: "1" for e in env}
    skipped: dict[str, dict] = {}
    body: list[str] = []
    stack: list[list] = []  # [active, branch_taken, parent_active, condition]
    for line in lines:
        m = _DIRECTIVE.match(line)
        active = not stack or stack[-1][0]
        if not m:
            if active and line.strip():
                body.append(line)
            continue
        kw, rest = m.group(1), m.group(2).strip()
        name = rest.split()[0] if rest else ""
        if kw in ("if", "ifdef", "ifndef"):
            val = (name in defs if kw == "ifdef" else name not in defs if kw == "ifndef"
                   else _eval(rest, defs))
            cond = {"ifdef": name, "ifndef": f"!{name}"}.get(kw, rest)
            stack.append([active and val, val, active, cond])
        elif kw == "elif" and stack:
            top = stack[-1]
            val = not top[1] and _eval(rest, defs)
            top[0], top[1], top[3] = top[2] and val, top[1] or val, rest
        elif kw == "else" and stack:
            top = stack[-1]
            top[0], top[1], top[3] = top[2] and not top[1], True, f"!({top[3]})"
        elif kw == "endif" and stack:
            stack.pop()
        elif kw == "define" and (dm := re.match(r"(\w+)(?:\([^)]*\))?\s*(.*)", rest)):
            if active:
                defs[dm.group(1)] = dm.group(2).strip()
            else:
                skipped.setdefault(dm.group(1), {"value": dm.group(2).strip(),
                                                 "if": " && ".join(s[3] for s in stack)})
        elif kw == "undef" and active:
            defs.pop(name, None)
    for k, v in defs.items():  # UART0_TX_PIN BOARD_U0TX -> PA44
        for _ in range(3):
            v = defs[v] if v in defs and defs[v] else v
        defs[k] = v
    return defs, skipped, body


def _serial_port(v: str) -> str:
    """SERIAL_PORT_USART2 -> UART2, SERIAL_PORT_USB_VCP -> USB."""
    v = v.strip().removeprefix("SERIAL_PORT_")
    return "USB" if v.startswith("USB") else re.sub(r"^U?S?ART(?=\d)", "UART", v)


_UART_PIN = re.compile(r"^((?:LP|PIO)?UART|SOFTSERIAL)_?(\d+)_(TX|RX)_PIN$")


def _c_uarts(defs: dict[str, str], skipped: dict[str, dict]) -> dict[str, dict]:
    """UART pins, inverters and default roles from Betaflight/iNav-style defines."""
    uarts: dict[str, dict] = {}
    for k, v in defs.items():
        if (m := _UART_PIN.match(k)) and v and v != "NONE":
            uarts.setdefault(f"{m.group(1)}{m.group(2)}", {})[m.group(3).lower()] = v
        elif m := re.match(r"INVERTER_PIN_(U?S?ART)(\d+)(?:_RX)?$", k):
            uarts.setdefault(f"UART{m.group(2)}", {})["inverter"] = v
    roles = [(k, v, "") for k, v in defs.items()]
    roles += [(k, s["value"], s["if"]) for k, s in skipped.items() if k not in defs]
    for k, v, cond in roles:
        if k.endswith("_UART") and v.startswith("SERIAL_PORT_"):
            role = k.removeprefix("USE_").removesuffix("_UART").lower()
            role += f" (if {cond})" if cond else ""
            uarts.setdefault(_serial_port(v), {}).setdefault("roles", []).append(role)
    kind = {"UART": 0, "LPUART": 1, "PIOUART": 2, "SOFTSERIAL": 3, "USB": 4}
    return dict(sorted(uarts.items(), key=lambda kv: (
        kind.get(re.sub(r"\d+$", "", kv[0]), 5), _natural(kv[0]))))


def _uart_phrase(uarts: dict[str, dict]) -> str:
    hw = [k for k, u in uarts.items() if re.match(r"(LP|PIO)?UART\d", k) and ("tx" in u or "rx" in u)]
    if not hw:
        return ""
    one_way = [f"{k} {'RX' if 'rx' in uarts[k] else 'TX'}-only" for k in hw
               if ("tx" in uarts[k]) != ("rx" in uarts[k])]
    return f"{len(hw)} UARTs" + (f" ({', '.join(one_way)})" if one_way else "")


def _chips(defs: dict[str, str], pattern: str, skip: set[str] = frozenset()) -> list[str]:
    out = []
    for k in defs:
        if (m := re.match(pattern, k)) and m.group(1) not in skip and m.group(1) not in out:
            out.append(m.group(1))
    return out


# ---------------------------------------------------------------- Betaflight

BF_CONFIGS = SOURCES / "betaflight-config" / "configs"
_BF_BUS_PIN = re.compile(r"(LP|PIO)?UART\d|SOFTSERIAL\d|SPI\d|I2C\d|SDIO_|QUADSPI\d|OCTOSPIM?_")
_BF_DEFAULTS = re.compile(r"DEFAULT_\w+|GYRO_\d_ALIGN\w*|MAG_ALIGN\w*|ENABLE_\w*ALIGN\w*|SERIALRX_PROVIDER|"
                          r"RX_SPI_DEFAULT_PROTOCOL|PINIO\d+_(CONFIG|BOX)|BOX_USER\d+_NAME|"
                          r"SYSTEM_HSE_MHZ|BEEPER_PWM_HZ")
_NOT_A_CHIP = {"EXTI", "CLKIN", "ALL", "DATA_READY_SIGNAL", "FAKE"}


def _bf_board(path: Path) -> dict:
    code, target = path.parent.parent.name, path.parent.name
    d, skipped, _ = _preprocess(_c_lines(path.read_text(errors="replace")))
    brand = _bf_manufacturer_names().get(code, code)
    gyros = _chips(d, r"USE_(?:GYRO_SPI_|GYRO_|ACCGYRO_)(\w+)$", _NOT_A_CHIP)
    baros = _chips(d, r"USE_BARO_(?:SPI_)?(\w+)$", _NOT_A_CHIP)
    mags = _chips(d, r"USE_MAG_(?:SPI_)?(\w+)$", _NOT_A_CHIP)
    flash = [c for c in _chips(d, r"USE_FLASH_(\w+)$") if re.search(r"\d", c)]
    uarts = _c_uarts(d, skipped)

    feats: list[str] = []
    osd = [("USE_MAX7456", "osd:MAX7456"), ("USE_OSD_HD", "osd:HD"),
           ("USE_SPRACING_PIXEL_OSD", "osd:SPRacing Pixel OSD")]
    feats += [f for k, f in osd if k in d]
    if flash or "FLASH_CS_PIN" in d:
        feats += ["flash"] + [f"flash:{c}" for c in flash]
    if "USE_SDCARD" in d:
        feats += ["sdcard"] + (["sdcard:sdio"] if "USE_SDCARD_SDIO" in d else [])
    feats += ["baro"] * bool(baros) + ["mag"] * bool(mags)
    gyro_positions = 1 + ("GYRO_2_CS_PIN" in d)
    if gyro_positions == 2:
        # A second chip-select is sometimes an alternate footprint (SPEEDYBEEF7V3 uses only
        # GYRO_2); a second SPI bus, a BOTH default or DUAL in the name means two gyros.
        g2_bus = d.get("GYRO_2_SPI_INSTANCE") not in (None, d.get("GYRO_1_SPI_INSTANCE"))
        dual = g2_bus or "BOTH" in d.get("DEFAULT_GYRO_TO_USE", "") or "DUAL" in target
        feats.append("dual_gyro" if dual else "gyro2_position")
    feats += [f for k, f in (("LED_STRIP_PIN", "led_strip"), ("CAMERA_CONTROL_PIN", "camera_control"),
                             ("BEEPER_PIN", "beeper"), ("USB_DETECT_PIN", "usb_detect"),
                             ("ESCSERIAL_PIN", "escserial"), ("PINIO1_PIN", "pinio")) if k in d]
    if "USE_RX_SPI" in d or "RX_SPI_INSTANCE" in d:
        proto = d.get("RX_SPI_DEFAULT_PROTOCOL", "").removeprefix("RX_SPI_").lower()
        proto = proto or ("expresslrs" if "USE_RX_EXPRESSLRS" in d else "")
        feats.append(f"builtin_rx:{proto}" if proto else "builtin_rx")
    if "USE_VTX_RTC6705" in d or "VTX_CS_PIN" in d or "VTX_DATA_PIN" in d:
        feats.append("builtin_vtx:RTC6705")
    for k, f in (("ADC_VBAT_PIN", "adc:vbat"), ("ADC_CURR_PIN", "adc:current"),
                 ("ADC_RSSI_PIN", "adc:rssi")):
        if k in d:
            feats.append(f)

    motors = sum(1 for k in d if re.match(r"MOTOR\d+_PIN$", k))
    servos = sum(1 for k in d if re.match(r"SERVO\d+_PIN$", k))
    mcu = d.get("FC_TARGET_MCU", "").strip()
    board_name = d.get("BOARD_NAME", target).strip()
    parts = [mcu]
    parts.append(f"gyro {' or '.join(gyros)}" if gyros else "no gyro driver")
    if gyro_positions == 2:
        parts.append("dual gyro" if "dual_gyro" in feats
                     else "2nd gyro chip-select (dual gyro or alternate footprint)")
    parts += [f"baro {'/'.join(baros)}"] * bool(baros) + [f"mag {'/'.join(mags)}"] * bool(mags)
    parts += [f.split(":", 1)[1] + " OSD" for f in feats if f.startswith("osd:")]
    if "flash" in feats:
        parts.append(f"SPI flash ({'/'.join(flash)} driver)" if flash else "SPI flash")
    parts += ["SD card"] * ("sdcard" in feats)
    parts += [p for p in (_uart_phrase(uarts),) if p]
    if motors:
        parts.append(f"{motors} motor outputs" + (f", {servos} servo" if servos else ""))
    parts += [f.replace("builtin_rx:", "built-in SPI RX ") for f in feats if f.startswith("builtin_rx")]

    rel = path.relative_to(SOURCES).as_posix()
    details = {
        "summary": f"{target} ({brand}) — " + "; ".join(p for p in parts if p),
        "manufacturer_id": code,
        **({"board_name": board_name} if board_name != target else {}),
        "gyro_drivers": gyros, "gyro_positions": gyro_positions,
        "motor_outputs": motors, "servo_outputs": servos,
        "defaults": {k: v for k, v in d.items() if v and _BF_DEFAULTS.fullmatch(k)},
        "pins": {k.removesuffix("_PIN"): v for k, v in d.items()
                 if k.endswith("_PIN") and not _BF_BUS_PIN.match(k) and v},
        **({"conditional": skipped} if skipped else {}),
        "url": _blob("betaflight-config", rel.removeprefix("betaflight-config/")),
    }
    return {"firmware": "betaflight", "name": target, "manufacturer": brand, "mcu": mcu,
            "sensors": gyros + baros + mags, "features": feats, "uarts": uarts,
            "details": details, "source": rel}


def betaflight_boards() -> list[dict]:
    return [_bf_board(p) for p in sorted(BF_CONFIGS.glob("*/*/config.h"))]


# ---------------------------------------------------------------- ArduPilot

AP = SOURCES / "ardupilot"
HWDEF = "libraries/AP_HAL_ChibiOS/hwdef"
_PORTPIN = re.compile(r"P[A-K]\d+$")


@cache
def _ap_file(rel: str) -> str | None:
    p = AP / rel
    if p.is_file():
        return p.read_text(errors="replace")
    try:  # outside the sparse checkout: the partial clone fetches the blob on demand
        res = subprocess.run(["git", "-C", str(AP), "cat-file", "-p", f"HEAD:{rel}"],
                             capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.stdout if res.returncode == 0 else None


class _Hwdef:
    """Accumulated state of one hwdef.dat after includes and undefs."""

    def __init__(self) -> None:
        self.mcu = ""
        self.pins: dict[tuple[str, str], list[str]] = {}  # (portpin, ALT n) -> [label, type, *flags]
        self.defines: dict[str, str] = {}
        self.directives: dict[str, str] = {}
        self.env: dict[str, str] = {}
        self.imus: list[list[str]] = []
        self.baros: list[list[str]] = []
        self.compasses: list[list[str]] = []
        self.spidev: dict[str, list[str]] = {}
        self.includes: list[str] = []
        self.missing: list[str] = []

    def load(self, rel: str, depth: int = 0) -> None:
        text = _ap_file(rel)
        if text is None:
            self.missing.append(rel.removeprefix(HWDEF + "/"))
            return
        for raw in text.splitlines():
            a = raw.split("#", 1)[0].split()
            if not a:
                continue
            key = a[0]
            if key == "include" and len(a) > 1 and depth < 10:
                inc = posixpath.normpath(posixpath.join(posixpath.dirname(rel), a[1]))
                self.includes.append(inc.removeprefix(HWDEF + "/"))
                self.load(inc, depth + 1)
            elif key == "undef":
                self._undef(a[1:])
            elif key == "define" and len(a) > 1:
                self.defines[a[1]] = " ".join(a[2:])
            elif key == "env" and len(a) > 1:
                self.env[a[1]] = " ".join(a[2:])
            elif key in ("IMU", "BARO", "COMPASS"):
                getattr(self, {"IMU": "imus", "BARO": "baros", "COMPASS": "compasses"}[key]).append(a[1:])
            elif key == "SPIDEV" and len(a) > 2:
                self.spidev[a[1]] = a[2:]
            elif key == "MCU":
                self.mcu = a[-1]
            elif _PORTPIN.match(key) and len(a) > 2:
                alt = next((t for t in a if t.startswith("ALT(")), "")
                self.pins[(key, alt)] = a[1:]
            else:
                self.directives[key] = " ".join(a[1:])

    def _undef(self, names: list[str]) -> None:
        for u in names:
            for store in (self.defines, self.directives, self.env, self.spidev):
                store.pop(u, None)
            self.pins = {k: v for k, v in self.pins.items() if u not in (k[0], v[0], v[1])}
            for attr, word in (("imus", "IMU"), ("baros", "BARO"), ("compasses", "COMPASS")):
                if u == word:
                    setattr(self, attr, [])

    def pins_of(self, periph: str) -> dict[str, str]:
        """{'TX': 'PA9', 'RX': 'PA10'} for USART1."""
        return {v[0].rsplit("_", 1)[-1]: k[0] for k, v in self.pins.items()
                if v[1] == periph and not k[1]}


@cache
def _ap_serial_protocols() -> tuple[dict[int, str], dict[int, str]]:
    """(SERIALn_PROTOCOL value -> name, firmware default per port) from AP_SerialManager."""
    h = _ap_file("libraries/AP_SerialManager/AP_SerialManager.h") or ""
    cpp = _ap_file("libraries/AP_SerialManager/AP_SerialManager.cpp") or ""
    names = {int(v): n for n, v in re.findall(r"SerialProtocol_(\w+)\s*=\s*(-?\d+)", h)}
    defaults = {int(n): p for n, p in
                re.findall(r"#define DEFAULT_SERIAL(\d+)_PROTOCOL\s+SerialProtocol_(\w+)", cpp)}
    return names, defaults


@cache
def _ap_osd_types() -> dict[str, str]:
    text = _ap_file("libraries/AP_OSD/AP_OSD.h") or ""
    m = re.search(r"enum osd_types\s*\{(.*?)\}", text, re.S)
    return {v: n for n, v in re.findall(r"OSD_(\w+)\s*=\s*(\d+)", m.group(1))} if m else {}


def _ap_imu_chip(driver: str, dev: str, whoami: dict[str, str]) -> str:
    """Invensense drivers autodetect a family, so the part comes from a CHECK_ WHOAMI line
    if the board has one (CubeOrange's "icm20948" device is an ICM20649), else from the
    SPIDEV name (icm42688_ext -> ICM42688P). Every other IMU driver is a single part."""
    if dev in whoami:
        chip = whoami[dev]
    elif not driver.startswith("Invensense"):
        return driver
    else:
        m = re.match(r"(?i)(icm|iim|mpu)\d{4,5}[pd]?", dev)
        chip = m.group().upper() if m else driver
    return {"ICM42688": "ICM42688P"}.get(chip, chip)


def _mcu_part(mcu: str) -> str:
    """STM32H743xx / STM32F412Rx -> STM32H743 / STM32F412, matching the other firmwares."""
    m = re.match(r"[A-Z]+32[A-Z]\d[0-9A-Z]\d", mcu)
    return m.group() if m else mcu


def _parse_parm(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        parts = re.split(r"[\s,]+", line.split("#", 1)[0].strip())
        if len(parts) >= 2 and re.match(r"[A-Z][A-Z0-9_]+$", parts[0]):
            out[parts[0]] = parts[1]
    return out


def _readme(dirpath: Path) -> Path | None:
    return next((p for p in sorted(dirpath.iterdir()) if p.name.lower() == "readme.md"), None)


def _ap_board(name: str) -> dict:
    h = _Hwdef()
    h.load(f"{HWDEF}/{name}/hwdef.dat")
    d = h.defines
    bdir = AP / HWDEF / name
    parm_path = bdir / "defaults.parm"
    parm = _parse_parm(parm_path.read_text(errors="replace")) if parm_path.exists() else {}

    proto_names, proto_defaults = _ap_serial_protocols()
    types = {v[1] for v in h.pins.values()}
    has_can = any(t.startswith(("CAN", "FDCAN")) for t in types)
    periph_fw = "AP_PERIPH" in h.env
    uarts: dict[str, dict] = {}
    for n, port in enumerate(h.directives.get("SERIAL_ORDER", "").split()):
        if port == "EMPTY":
            continue
        entry: dict = {"port": port}
        if port.startswith("OTG"):
            entry["usb"] = True
        pins = h.pins_of(port)
        entry |= {k.lower(): v for k, v in pins.items() if k in ("TX", "RX")}
        if "RTS" in pins or "CTS" in pins:
            entry["flow_control"] = True
        # Same precedence the firmware applies: defaults.parm, then hwdef, then chibios_hwdef.py's
        # OTG2 rule (CAN boards get HAL_OTG2_PROTOCOL, default MAVLink2), then AP_SerialManager.
        proto = None
        if f"SERIAL{n}_PROTOCOL" in parm:
            v = parm[f"SERIAL{n}_PROTOCOL"]
            proto = (proto_names.get(int(v), v) if re.fullmatch(r"-?\d+", v) else v), "defaults.parm"
        elif periph_fw:
            pass
        elif f"DEFAULT_SERIAL{n}_PROTOCOL" in d:
            proto = d[f"DEFAULT_SERIAL{n}_PROTOCOL"].removeprefix("SerialProtocol_"), "hwdef"
        elif port == "OTG2" and has_can:
            proto = d.get("HAL_OTG2_PROTOCOL", "MAVLink2").removeprefix("SerialProtocol_"), "hwdef"
        elif n in proto_defaults:
            proto = proto_defaults[n], "firmware default"
        if proto:
            entry["protocol"], entry["protocol_from"] = proto
        uarts[f"SERIAL{n}"] = entry

    whoami = {dev: chip for v in h.directives.values() for dev, chip in
              re.findall(r'spi_check_register\w*\("(\w+)",\s*\w+,\s*\w*?WHOAMI_(\w+)\)', v)}
    imus: list[dict] = []
    slots_by: dict[str | None, dict[str, list[str]]] = {}  # BOARD_MATCH -> slot -> chips
    for imu in h.imus:
        rest = " ".join(imu[1:])
        bus = next((t for t in imu[1:] if t.startswith(("SPI:", "I2C:"))), "")
        dev = bus.split(":", 1)[1] if bus.startswith("SPI:") else ""
        spi = h.spidev.get(dev, [])
        slot = f"{spi[0]}/{spi[2]}" if len(spi) > 2 else bus
        bm = m.group(1) if (m := re.search(r"BOARD_MATCH\(([^)]*)\)", rest)) else None
        rot = next((t for t in imu[1:] if t.startswith("ROTATION_")), None)
        chip = _ap_imu_chip(imu[0], dev, whoami)
        aux = "AUX:" in rest  # only instantiated if its alternate wasn't detected
        imus.append({"chip": chip, "driver": imu[0], "bus": slot, "rotation": rot,
                     **({"board_match": bm} if bm else {}), **({"aux": True} if aux else {})})
        if aux:
            continue
        # INSTANCE:n (CubeOrangePlus) names the slot outright; alternates share an n.
        slot = m.group() if (m := re.search(r"INSTANCE:\d+", rest)) else slot
        chips = slots_by.setdefault(bm, {}).setdefault(slot, [])
        chips += [chip] if chip not in chips else []
    variants = [g for g in slots_by if g]
    imu_slots = max((len(set(slots_by.get(None, {})) | set(slots_by.get(g, {})))
                     for g in variants or [None]), default=0)
    imu_chips = list(dict.fromkeys(i["chip"] for i in imus))
    if variants:
        imu_phrase = (f"{imu_slots} IMUs per board variant ({len(variants)} BOARD_MATCH variants), "
                      f"chips {'/'.join(imu_chips)}")
    elif imu_slots > 1:
        imu_phrase = "IMUs " + " + ".join(
            c[0] if len(c) == 1 else f"[{' or '.join(c)}]" for c in slots_by[None].values())
    elif imu_chips:
        imu_phrase = f"IMU {' or '.join(imu_chips)}"
    elif not periph_fw and not name.startswith("iomcu"):
        # fmuv2/v3-era boards pick IMUs in C++ from the detected board type
        imu_phrase = "no IMU lines (runtime board detection, or no onboard IMU)"
    else:
        imu_phrase = ""
    baros = list(dict.fromkeys(b[0].split(":")[0] for b in h.baros if b))
    compasses = [{"chip": c[0].split(":")[0], "bus": c[1] if len(c) > 1 else "",
                  "external": len(c) > 2 and c[2] == "true" or "EXTERNAL" in " ".join(c)}
                 for c in h.compasses if c]
    internal_mags = list(dict.fromkeys(c["chip"] for c in compasses if not c["external"]))

    flags = [t for v in h.pins.values() for t in v]
    pwm = max((int(m.group(1)) for t in flags if (m := re.match(r"PWM\((\d+)\)", t))), default=0)
    osd_type = d.get("HAL_OSD_TYPE_DEFAULT")
    feats: list[str] = []
    if "osd" in h.spidev or osd_type == "1":
        feats.append("osd:MAX7456")
    elif osd_type and osd_type != "0":
        feats.append(f"osd:{_ap_osd_types().get(osd_type, osd_type)}")
    if d.get("HAL_OS_FATFS_IO") == "1":
        feats.append("sdcard")
    if "DATAFLASH" in h.directives or "dataflash" in h.spidev:
        feats.append("dataflash")
    feats += ["dual_imu"] * (imu_slots >= 2) + ["baro"] * bool(baros) + ["compass"] * bool(internal_mags)
    feats += [f for cond, f in (
        (has_can, "can"), ("CANFD_SUPPORTED" in h.directives, "canfd"),
        ("IOMCU_UART" in h.directives, "iomcu"),
        (d.get("HAL_HAVE_IMU_HEATER") == "1", "imu_heater"),
        (any(t.startswith("ETH") for t in types), "ethernet"),
        ("ramtron" in h.spidev or d.get("HAL_WITH_RAMTRON") == "1", "fram"),
        ("BIDIR" in flags, "bdshot"),
        (d.get("HAL_HAVE_SAFETY_SWITCH") == "1", "safety_switch"),
    ) if cond]

    kind = "periph" if periph_fw else "iomcu" if name.startswith("iomcu") else "flight_controller"
    readme = _readme(bdir) if bdir.is_dir() else None
    m = re.search(r"^#\s+(.+)$", readme.read_text(errors="replace"), re.M) if readme else None
    title = m.group(1).strip() if m else ""
    usb_mfg = h.directives.get("USB_STRING_MANUFACTURER", "").strip('"')
    brand = (h.env.get("MANUFACTURER") or _guess_brand(name) or _guess_brand(title)
             or (usb_mfg if usb_mfg and usb_mfg != "ArduPilot" and not re.search(r"\d", usb_mfg) else None))
    flash_kb = int(h.directives.get("FLASH_SIZE_KB", "0") or 0)
    serial_ports = [u for u in uarts.values() if not u.get("usb")]

    mcu = _mcu_part(h.mcu)
    parts = [mcu, imu_phrase]
    parts += [f"baro {'/'.join(baros)}"] * bool(baros)
    parts += [f"compass {'/'.join(internal_mags)}"] * bool(internal_mags)
    parts += [f.split(":", 1)[1] + " OSD" for f in feats if f.startswith("osd:")]
    parts += ["SD card"] * ("sdcard" in feats) + ["dataflash logging"] * ("dataflash" in feats)
    parts += [f"{len(serial_ports)} serial ports"] * bool(serial_ports) + [f"{pwm} PWM outputs"] * bool(pwm)
    parts += ["CAN"] * ("can" in feats) + ["IOMCU"] * ("iomcu" in feats)
    if flash_kb and flash_kb <= 1024:
        parts.append("1MB flash (reduced feature set)")
    if kind != "flight_controller":
        parts.append({"periph": "AP_Periph DroneCAN node", "iomcu": "IO coprocessor firmware"}[kind])

    based_on = next((i.split("/")[0] for i in h.includes if i.endswith("/hwdef.dat")), None)
    batt = {k: v for k, v in d.items() if k.startswith("HAL_BATT") or k in (
        "BOARD_RSSI_ANA_PIN", "HAL_DEFAULT_AIRSPEED_PIN", "HAL_OSD_TYPE_DEFAULT",
        "HAL_IMU_TEMP_DEFAULT", "DEFAULT_NTF_LED_TYPES", "HAL_FRAME_TYPE_DEFAULT")}
    rel = f"ardupilot/{HWDEF}/{name}/hwdef.dat"
    details = {
        "summary": f"{name}{f' ({brand})' if brand else ''} — " + "; ".join(p for p in parts if p),
        "kind": kind, **({"title": title} if title else {}),
        **({"based_on": based_on} if based_on else {}), "mcu_variant": h.mcu,
        "apj_board_id": h.directives.get("APJ_BOARD_ID"), "flash_kb": flash_kb or None,
        "imus": imus, "imu_slots": imu_slots, "baros": baros, "compasses": compasses,
        "pwm_outputs": pwm, "i2c_order": h.directives.get("I2C_ORDER"),
        **({"iomcu_uart": h.directives["IOMCU_UART"]} if "IOMCU_UART" in h.directives else {}),
        "defaults": batt, **({"defaults_parm": dict(list(parm.items())[:80])} if parm else {}),
        **({"unresolved_includes": h.missing} if h.missing else {}),
        "url": _blob("ardupilot", f"{HWDEF}/{name}/hwdef.dat"),
    }
    return {"firmware": "ardupilot", "name": name, "manufacturer": brand, "mcu": mcu,
            "sensors": imu_chips + baros + internal_mags, "features": feats, "uarts": uarts,
            "details": details, "source": rel}


def ardupilot_boards() -> list[dict]:
    root = AP / HWDEF
    return [_ap_board(p.parent.name) for p in sorted(root.glob("*/hwdef.dat"))]


# ---------------------------------------------------------------- iNav

def _inav_version() -> str:
    return next((v for v in reversed(INAV_VERSIONS) if (SOURCES / f"inav-{v}").exists()),
                INAV_VERSIONS[-1])


def _inav_mcu(macro: str) -> str:
    if macro == "sitl":
        return "SITL"
    m = re.match(r"(stm32|at32)([a-z]\d\d[\dx])", macro)
    return (m.group(1) + m.group(2)).upper().replace("X", "x") if m else macro


_INAV_OUTPUT = re.compile(r"DEF_TIM\(.*TIM_USE_(OUTPUT_AUTO|MC_MOTOR|MC_SERVO|FW_MOTOR|FW_SERVO)")
_INAV_DEFAULTS = re.compile(r"DEFAULT_\w+|\w+_ALIGN|CURRENT_METER_(SCALE|OFFSET)|VBAT_SCALE_DEFAULT|"
                            r"SERIALRX_PROVIDER|ENABLE_BLACKBOX_LOGGING_ON_\w+|MAX_PWM_OUTPUT_PORTS")


def _inav_board(version: str, tdir: Path, macro: str, variant: str, opts: str,
                siblings: list[str]) -> dict:
    d, _, _ = _preprocess(_read_c(tdir / "target.h"), [variant])
    tc = tdir / "target.c"
    body = _preprocess(_read_c(tc), [variant])[2] if tc.exists() else []
    outputs = sum(1 for line in body if _INAV_OUTPUT.search(line))
    imus = _chips(d, r"USE_IMU_(\w+)$", _NOT_A_CHIP)
    baros = _chips(d, r"USE_BARO_(?:SPI_)?(\w+)$", _NOT_A_CHIP)
    mags = _chips(d, r"USE_MAG_(\w+)$", _NOT_A_CHIP)
    flash = [c for c in _chips(d, r"USE_FLASH_(\w+)$") if re.search(r"\d", c)]
    uarts = _c_uarts({k: v for k, v in d.items()  # iNav pins only count with USE_UARTn/USE_SOFTSERIALn
                      if not (m := re.match(r"(UART|SOFTSERIAL)_?(\d+)_", k))
                      or f"USE_{m.group(1)}{m.group(2)}" in d}, {})
    feats = [f for k, f in (("USE_MAX7456", "osd:MAX7456"), ("USE_SDCARD", "sdcard"),
                            ("USE_LED_STRIP", "led_strip"), ("USE_PINIO", "pinio"),
                            ("USE_DUAL_GYRO", "dual_gyro"), ("USE_PITOT_ADC", "airspeed_adc"),
                            ("USE_DRONECAN", "can"), ("USE_UART_INVERTER", "uart_inverter"),
                            ("BEEPER", "beeper")) if k in d]
    if flash or "USE_FLASHFS" in d:
        feats += ["flash"] + [f"flash:{c}" for c in flash]
    feats += ["baro"] * bool(baros) + ["mag"] * bool(mags)
    brand = _bf_board_brands().get(variant) or _guess_brand(variant)
    mcu = _inav_mcu(macro)

    imu_text = " or ".join(imus)
    if "ICM42605" in imus:  # iNav's ICM42605 driver also detects ICM42686P and ICM42688P
        imu_text = imu_text.replace("ICM42605", "ICM42605/ICM42688P")
    parts = [mcu, f"IMU {imu_text}" if imus else "no IMU driver"]
    parts += ["dual gyro"] * ("dual_gyro" in feats)
    parts += [f"baro drivers {'/'.join(baros)}"] * bool(baros)
    parts += ["MAX7456 OSD"] * ("osd:MAX7456" in feats) + ["SD card"] * ("sdcard" in feats)
    parts += [f"SPI flash ({'/'.join(flash)} driver)" if flash else "SPI flash"] * ("flash" in feats)
    parts += [p for p in (_uart_phrase(uarts),) if p] + [f"{outputs} motor/servo outputs"] * bool(outputs)
    rel = f"inav-{version}/src/main/target/{tdir.name}/target.h"
    details = {
        "summary": f"{variant}{f' ({brand})' if brand else ''} — " + "; ".join(parts),
        "version": version, "target_dir": tdir.name,
        **({"variants": siblings} if len(siblings) > 1 else {}),
        "released": "SKIP_RELEASES" not in opts,
        **({"build_options": opts.split()} if opts.split() else {}),
        "board_identifier": d.get("TARGET_BOARD_IDENTIFIER", "").strip('"') or None,
        "imu_drivers": imus, "outputs": outputs,
        "defaults": {k: v or True for k, v in d.items() if _INAV_DEFAULTS.fullmatch(k)},
        "url": _blob(f"inav-{version}", rel.split("/", 1)[1]),
    }
    return {"firmware": "inav", "name": variant, "manufacturer": brand, "mcu": mcu,
            "sensors": imus + baros + mags, "features": feats, "uarts": uarts,
            "details": details, "source": rel}


def inav_boards() -> list[dict]:
    version = _inav_version()
    root = SOURCES / f"inav-{version}" / "src/main/target"
    rows = []
    for cm in sorted(root.glob("*/CMakeLists.txt")):
        if not (cm.parent / "target.h").exists():
            continue
        text = re.sub(r"#.*", "", cm.read_text(errors="replace"))
        targets = re.findall(r"target_(\w+)\(\s*(\w+)([^)]*)\)", text)
        names = [t[1] for t in targets]
        rows += [_inav_board(version, cm.parent, macro, v, opts, names) for macro, v, opts in targets]
    return rows


# ---------------------------------------------------------------- ExpressLRS

_BAND = {"2400": "2.4GHz", "900": "900MHz", "dual": "2.4GHz+900MHz"}


def _elrs_mw(level: object) -> int | None:
    """power_min/power_max are PowerLevels_e indices (POWERMGNT.h), not mW."""
    mw = (10, 25, 50, 100, 250, 500, 1000, 2000)
    return mw[level] if isinstance(level, int) and 0 <= level < len(mw) else None


def elrs_hardware() -> list[dict]:
    root = SOURCES / "elrs-targets"
    data = json.loads((root / "targets.json").read_text())
    rows = []
    for mkey, m in data.items():
        brand = m.get("name", mkey)
        for cat, devs in m.items():
            if cat == "name" or not isinstance(devs, dict):
                continue
            role, band = cat.split("_", 1)
            for key, dv in devs.items():
                layout, lrel = {}, None
                if lf := dv.get("layout_file"):
                    for sub in (role.upper(), "TX" if role == "rx" else "RX"):
                        if (root / sub / lf).exists():
                            lrel = f"{sub}/{lf}"
                            layout = json.loads((root / lrel).read_text())
                            break
                hw = {k: v for k, v in {**layout, **dv.get("overlay", {})}.items()
                      if not k.startswith("/")}
                fw = dv.get("firmware", "")
                radio = ("LR1121" if "LR1121" in fw else "SX1272" if "SX1272" in fw
                         else "SX128x" if band == "2400" else "SX127x")
                pwm = len(hw.get("pwm_outputs", []))
                feats = ["receiver" if role == "rx" else "transmitter", f"band:{_BAND.get(band, band)}",
                         f"radio:{radio}"]
                feats += [f for cond, f in (
                    ("radio_nss_2" in hw, "dual_radio"), ("ant_ctrl" in hw, "antenna_diversity"),
                    (any(k in hw for k in ("power_txen", "power_apc2", "power_enable")), "pa"),
                    (any(k in hw for k in ("power_rxen", "power_lna_gain")), "lna"),
                    (pwm > 0, f"pwm:{pwm}"), ("vbat" in hw, "vbat_sense"),
                    (hw.get("use_backpack") or "backpack_en" in hw, "backpack"),
                    ("screen_type" in hw, "screen"), ("vtx_nss" in hw, "builtin_vtx"),
                    ("gyro_type" in hw, "gyro"), ("led_rgb" in hw, "rgb_led"),
                    ("misc_fan_en" in hw or "fan" in dv.get("features", []), "fan"),
                    ("wifi" in dv.get("upload_methods", []), "wifi_update"),
                ) if cond]
                mw = _elrs_mw(hw.get("power_max"))
                mcu = dv.get("platform", "").upper()
                uarts = ({"serial": {"tx": f"GPIO{hw['serial_tx']}", "rx": f"GPIO{hw['serial_rx']}"}}
                         if "serial_tx" in hw and mcu.startswith("ESP") else {})
                name = dv.get("product_name", key)
                parts = [f"{brand} {_BAND.get(band, band)} {'receiver' if role == 'rx' else 'TX module'}",
                         f"{mcu} + {radio}"]
                parts += ["dual radios (true diversity/Gemini)"] * ("dual_radio" in feats)
                parts += ["antenna diversity"] * ("antenna_diversity" in feats)
                parts += [f"{pwm} PWM outputs"] * bool(pwm) + [f"max {mw} mW"] * bool(mw)
                details = {
                    "summary": f"{name} — " + "; ".join(parts),
                    "target": f"{mkey}.{cat}.{key}", "firmware": fw,
                    "min_version": dv.get("min_version"), "upload_methods": dv.get("upload_methods"),
                    **({"prior_target_name": dv["prior_target_name"]} if "prior_target_name" in dv else {}),
                    **({"lua_name": dv["lua_name"]} if "lua_name" in dv else {}),
                    **({"layout_file": lrel} if lrel else {}),
                    **({"max_power_mw": mw, "min_power_mw": _elrs_mw(hw.get("power_min"))}
                       if mw else {}),
                    "url": _blob("elrs-targets", lrel or "targets.json"),
                }
                rows.append({"firmware": "elrs", "name": name, "manufacturer": brand, "mcu": mcu,
                             "sensors": [radio], "features": feats, "uarts": uarts,
                             "details": details, "source": "elrs-targets/targets.json"})
    return rows


# ---------------------------------------------------------------- AM32

_AM32_MCU = {"F051": "STM32F051", "G071": "STM32G071", "AT421": "AT32F421", "AT415": "AT32F415",
             "L431": "STM32L431", "G431": "STM32G431", "GDE23": "GD32E230", "F031": "STM32F031",
             "G031": "STM32G031", "CH32V203": "CH32V203", "SITL": "SITL"}


def am32_targets() -> list[dict]:
    rel = "am32/Inc/targets.h"
    lines = _c_lines((SOURCES / rel).read_text(errors="replace"))
    blocks: dict[str, tuple[int, dict[str, str]]] = {}
    depth, cur = 0, None
    for i, line in enumerate(lines, 1):
        m = _DIRECTIVE.match(line)
        if not m:
            continue
        kw, rest = m.group(1), m.group(2).split()
        if kw.startswith("if"):
            depth += 1
            if depth == 1 and kw == "ifdef" and rest:
                cur = blocks.setdefault(rest[0], (i, {}))[1]
        elif kw == "endif":
            depth -= 1
            cur = None if depth == 0 else cur
        elif kw == "define" and cur is not None and rest:
            cur[rest[0]] = " ".join(rest[1:])
    rows, seen = [], set()
    for block, (line, d) in blocks.items():
        fname = d.get("FILE_NAME", "").strip('"').strip()
        if not fname or fname in seen:
            continue
        seen.add(fname)
        groups = [k for k in d if k.startswith("HARDWARE_GROUP_")]
        mcus = [k.removeprefix("MCU_") for g in groups for k in blocks.get(g, (0, {}))[1]
                if k.startswith("MCU_")] + [k.removeprefix("MCU_") for k in d if k.startswith("MCU_")]
        mcu = _AM32_MCU.get(mcus[0], mcus[0]) if mcus else fname.rsplit("_", 1)[-1]
        feats = [f for cond, f in (
            ("USE_SERIAL_TELEMETRY" in d, "serial_telemetry"),
            (any(k in d for k in ("MILLIVOLT_PER_AMP", "CURRENT_ADC_PIN", "USE_INTERNAL_AMP")),
             "current_sense"),
            (any(k in d for k in ("TARGET_VOLTAGE_DIVIDER", "VOLTAGE_ADC_PIN")), "voltage_sense"),
            (any(k in d for k in ("USE_LED_STRIP", "USE_RGB_LED")), "led"),
            ("DRONECAN_SUPPORT" in d, "dronecan"),
        ) if cond]
        brand = _guess_brand(fname)
        fw_name = d.get("FIRMWARE_NAME", "").strip('"').strip()
        details = {
            "summary": f"{fname}{f' ({brand})' if brand else ''} — AM32 ESC target '{fw_name}'; {mcu}"
                       + "".join(f"; {f.replace('_', ' ')}" for f in feats),
            "firmware_name": fw_name, "hardware_groups": groups,
            "defaults": {k: v for k, v in d.items() if k in (
                "DEAD_TIME", "MILLIVOLT_PER_AMP", "CURRENT_OFFSET", "TARGET_VOLTAGE_DIVIDER",
                "TARGET_MIN_BEMF_COUNTS", "RAMP_SPEED_LOW_RPM", "RAMP_SPEED_HIGH_RPM")},
            "url": _blob("am32", "Inc/targets.h", f"#L{line}"),
        }
        rows.append({"firmware": "am32", "name": fname, "manufacturer": brand, "mcu": mcu,
                     "sensors": [], "features": feats, "uarts": {}, "details": details,
                     "source": f"{rel}:{line}"})
    return rows


# ---------------------------------------------------------------- combined

@cache
def _rows() -> tuple[dict, ...]:
    rows: list[dict] = []
    for fn in (betaflight_boards, ardupilot_boards, inav_boards, elrs_hardware, am32_targets):
        try:
            rows += fn()
        except FileNotFoundError as e:  # a source not fetched yet shouldn't sink the rest
            print(f"  (boards: skipping {fn.__name__}: {e})")
    return tuple(rows)


def all_boards() -> list[dict]:
    return list(_rows())


def _summary_chunk(r: dict) -> dict:
    d = r["details"]
    lines = [d["summary"], f"Firmware: {FW_LABEL[r['firmware']]}. Manufacturer: "
             f"{r.get('manufacturer') or 'unknown'}. MCU: {r.get('mcu') or 'unknown'}."]
    if r["sensors"]:
        lines.append("Sensors/chips: " + ", ".join(r["sensors"]))
    if r["features"]:
        lines.append("Features: " + ", ".join(r["features"]))
    for port, u in r["uarts"].items():
        bits = [f"{k.upper()} {v}" for k, v in u.items() if k in ("tx", "rx")]
        extra = [u["port"]] if "port" in u else []
        extra += [str(u["protocol"])] if "protocol" in u else []
        extra += u.get("roles", [])
        lines.append(f"{port}: " + " ".join(bits + ([f"({', '.join(extra)})"] if extra else [])))
    for key in ("board_name", "title", "based_on", "firmware", "prior_target_name", "firmware_name"):
        if d.get(key):
            lines.append(f"{key}: {d[key]}")
    if d.get("defaults"):
        lines.append("Defaults: " + "; ".join(f"{k}={v}" for k, v in d["defaults"].items()))
    return {"title": f"{FW_LABEL[r['firmware']]} board {r['name']}", "section": "hardware",
            "body": "\n".join(lines), "kind": "board", "firmware": r["firmware"], "version": "",
            "source": r["source"], "url": d["url"]}


def _readme_chunks() -> list[dict]:
    """READMEs rarely spell the target name the way users type it, so make sure it's in the title."""
    docs: list[tuple[Path, str, str, str]] = []
    for hw in sorted((AP / HWDEF).glob("*/hwdef.dat")):
        if p := _readme(hw.parent):
            docs.append((p, hw.parent.name, "ardupilot",
                         _blob("ardupilot", f"{HWDEF}/{hw.parent.name}/{p.name}")))
    version = _inav_version()
    for p in sorted((SOURCES / f"inav-{version}" / "src/main/target").glob("*/*.md")):
        rel = p.relative_to(SOURCES / f"inav-{version}").as_posix()
        docs.append((p, p.parent.name, "inav", _blob(f"inav-{version}", rel)))
    out = []
    for path, name, fw, url in docs:
        for c in _doc_chunks(path, name, "board", fw, "", url):
            if _norm(name) not in _norm(c["title"]):
                c["title"] = f"{c['title']} ({name})"
            out.append(c)
    return out


def board_chunks() -> list[dict]:
    """One generated summary per board (so FTS finds boards by chip or feature) plus the
    ArduPilot hwdef READMEs and iNav target READMEs, split by heading."""
    return [_summary_chunk(r) for r in _rows()] + _readme_chunks()


if __name__ == "__main__":
    from collections import Counter

    rows = all_boards()
    chunks = board_chunks()
    print("boards:", dict(Counter(r["firmware"] for r in rows)))
    print("chunks:", dict(Counter(c["firmware"] for c in chunks)))
    picks = [("betaflight", "SPEEDYBEEF405V4"), ("betaflight", "MATEKH743"),
             ("ardupilot", "CubeOrange"), ("ardupilot", "KakuteH7"), ("inav", "MATEKF405"),
             ("elrs", "RadioMaster RP3 Diversity 2.4GHz RX"), ("am32", "NEUTRON_L431")]
    by_key = {(r["firmware"], r["name"]): r for r in rows}
    for key in picks:
        if r := by_key.get(key):
            print(f"\n{r['details']['summary']}\n  features: {r['features']}"
                  f"\n  uarts: {json.dumps(r['uarts'])}")
