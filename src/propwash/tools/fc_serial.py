"""Read-only access to a flight controller plugged in over USB.

Betaflight/iNav: enter the CLI and run an allowlist of read commands (version,
diff all, status...). Nothing that writes (set, save, defaults, bl, dfu, flash)
can be sent. Leaving the CLI with `exit` reboots the FC without saving, which is
how the Configurator does it too.

ArduPilot: fetch the parameter table over MAVLink.

Any pyserial URL works, so `socket://127.0.0.1:5761` talks to a Betaflight SITL.
"""

from __future__ import annotations

import re
import time

import serial
from serial.tools import list_ports

READ_ONLY = re.compile(
    r"^(version|status|tasks|diff( all| master| profile| rates| hardware)?( bare)?|"
    r"dump( all| master| profile| rates| hardware)?( bare)?|get( [a-z0-9_]*)?|resource( show( all)?)?|"
    r"serial|feature|aux|mixer|mmix|smix|timer( show)?|dma( show)?|motor|vtxtable|help|"
    r"board_name|manufacturer_id|mcu_id|rxrange|beeper( list)?|batch)$")

FC_USB_IDS = {0x0483: "STM32 VCP (Betaflight/iNav)", 0x2E3C: "AT32 VCP (Betaflight)",
              0x1209: "ArduPilot", 0x2DAE: "CubePilot (ArduPilot)", 0x26AC: "3DR/Pixhawk (ArduPilot)",
              0x3162: "Holybro (ArduPilot)", 0x1FC9: "NXP (ArduPilot/PX4)", 0x10C4: "CP210x USB-serial",
              0x0403: "FTDI USB-serial"}


def list_fc_ports() -> list[dict]:
    out = []
    for p in list_ports.comports():
        if p.device.startswith("/dev/tty.") or any(x in p.device for x in ("Bluetooth", "debug-console")):
            continue  # macOS exposes each port twice; the cu.* node is the one to open
        out.append({"device": p.device, "description": p.description, "manufacturer": p.manufacturer,
                    "vid": f"0x{p.vid:04x}" if p.vid else None, "pid": f"0x{p.pid:04x}" if p.pid else None,
                    "likely": FC_USB_IDS.get(p.vid or -1)})
    return out


def _open(port: str) -> serial.SerialBase:
    return serial.serial_for_url(port, baudrate=115200, timeout=0.1)


def _read_prompt(s: serial.SerialBase, timeout: float, idle: float = 1.5, settle: float = 0.3) -> bytes:
    """Read until the CLI prompt ("\\n# ") is the last thing received and the line
    goes quiet. Comment lines in a diff also start with '#', so the prompt alone
    isn't enough when a read happens to end right after one."""
    buf, start, last = b"", time.time(), time.time()
    while time.time() - start < timeout:
        chunk = s.read(65536)
        if chunk:
            buf += chunk
            last = time.time()
            continue
        quiet = time.time() - last
        if buf.endswith((b"\n# ", b"\r\n# ")) and quiet > settle:
            break
        if buf and quiet > idle:
            break
    return buf


def read_cli(port: str | None = None, commands: list[str] | None = None,
             exit_cli: bool = True) -> dict:
    """Run read-only CLI commands on a Betaflight/iNav FC and return their output."""
    commands = commands or ["version", "diff all"]
    bad = [c for c in commands if not READ_ONLY.match(c.strip().lower())]
    if bad:
        return {"error": f"refusing non-read-only command(s): {bad}. Allowed: version, status, "
                         "diff [all], dump [all], get <name>, resource, serial, feature, aux, tasks..."}
    if port is None:
        cands = [p for p in list_fc_ports() if p["likely"]]
        if not cands:
            return {"error": "No flight controller found on USB.", "ports": list_fc_ports()}
        port = cands[0]["device"]
    try:
        s = _open(port)
    except (serial.SerialException, OSError) as e:
        hint = " Close Betaflight/iNav Configurator or any other app holding the port." if "busy" in str(e).lower() else ""
        return {"error": f"could not open {port}: {e}.{hint}"}
    out: dict = {"port": port, "outputs": {}}
    try:
        # A '#' only sets a pending CLI request: Betaflight/iNav enter the CLI once no byte
        # has followed it for 100 ms, and some versions cancel it on the next byte, so
        # "#\r\n" can be ignored outright. Send a bare '#' (as the Configurator does) after
        # the USB link settles, and once more if no banner comes.
        time.sleep(0.3)
        s.reset_input_buffer()
        raw = b""
        for wait in (1.8, 5.0):
            s.write(b"#")
            raw += _read_prompt(s, timeout=wait)
            if b"CLI" in raw or raw.endswith(b"# "):
                break
        banner = raw.decode("latin-1", "replace")
        if "CLI" not in banner and "#" not in banner:
            if exit_cli:
                s.write(b"exit\r\n")  # ignored unless the FC did enter the CLI after all
            got = f"it sent {len(raw)} byte(s) that weren't a CLI banner" if raw else "it sent nothing back"
            return {"error": f"No CLI prompt ({got}). Close Betaflight/iNav Configurator and anything else "
                             "using the port, unplug and replug the FC, and try again. "
                             "(ArduPilot: use read_ardupilot_params)",
                    "received": banner[-300:]}
        for c in commands:
            s.write(c.encode() + b"\r\n")
            text = _read_prompt(s, timeout=60).decode("latin-1", "replace")
            text = text.replace("\r\n", "\n")
            text = text.removeprefix(c)
            out["outputs"][c] = text.strip("\n").rstrip().removesuffix("#").rstrip()
        if exit_cli:
            s.write(b"exit\r\n")  # reboots without saving
            time.sleep(0.2)
            out["note"] = "Left the CLI with `exit`: the FC rebooted without saving anything."
    finally:
        s.close()
    return out


def read_ardupilot_params(port: str | None = None, baud: int = 115200, timeout: float = 60) -> dict:
    """Fetch every parameter from an ArduPilot FC over MAVLink (read-only)."""
    from pymavlink import mavutil

    if port is None:
        cands = [p for p in list_fc_ports() if p["likely"] and "ArduPilot" in p["likely"]] or \
                [p for p in list_fc_ports() if p["likely"]]
        if not cands:
            return {"error": "No flight controller found on USB.", "ports": list_fc_ports()}
        port = cands[0]["device"]
    m = mavutil.mavlink_connection(port, baud=baud)
    hb = m.wait_heartbeat(timeout=10)
    if hb is None:
        return {"error": f"no MAVLink heartbeat on {port}"}
    m.mav.param_request_list_send(m.target_system, m.target_component)
    params, total, end = {}, None, time.time() + timeout
    while time.time() < end:
        msg = m.recv_match(type="PARAM_VALUE", blocking=True, timeout=2)
        if msg is None:
            if total and len(params) >= total:
                break
            continue
        params[msg.param_id] = msg.param_value
        total = msg.param_count
        if total and len(params) >= total:
            break
    m.close()
    return {"port": port, "autopilot": hb.autopilot, "vehicle_type": hb.type,
            "count": len(params), "expected": total, "params": dict(sorted(params.items()))}
