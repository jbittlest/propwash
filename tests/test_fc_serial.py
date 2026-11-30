"""The USB CLI reader against a fake flight controller that enters the CLI like Betaflight."""

import time

import pytest

from propwash.tools import fc_serial

VERSION = b"# Betaflight / STM32F7X2 (F722) 2025.12.2 Mar 23 2026 (79065c9) MSP API: 1.47\r\n"


class FakeFC:
    """'#' sets a pending CLI request that fires after `guard` s with no further input.
    With reset_on_every_byte (Betaflight 2025.12.2 on a real F722), every incoming byte
    clears the pending request first, so "#\\r\\n" is ignored."""

    def __init__(self, reset_on_every_byte: bool = True, guard: float = 0.1):
        self.reset_on_every_byte, self.guard = reset_on_every_byte, guard
        self.pending = self.in_cli = False
        self.last = 0.0
        self.out = b""
        self.line = b""
        self.sent: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.sent.append(data)
        for b in data:
            ch = bytes([b])
            self.last = time.monotonic()
            if self.in_cli:
                self.line += ch
                if self.line.endswith(b"\r\n"):
                    self._command(self.line[:-2].decode())
                    self.line = b""
                continue
            if self.reset_on_every_byte:
                self.pending = False
            if ch == b"#":
                self.pending = True

    def _command(self, cmd: str) -> None:
        if cmd == "exit":
            self.in_cli = False
            self.out += b"\r\nRebooting"
        elif cmd == "version":
            self.out += b"version\r\n" + VERSION + b"\r\n# "
        else:
            self.out += cmd.encode() + b"\r\n\r\n# "

    def read(self, n: int) -> bytes:
        if self.pending and time.monotonic() - self.last >= self.guard:
            self.pending, self.in_cli = False, True
            self.out += b"\r\nEntering CLI Mode, type 'exit' to reboot, or 'help'\r\n\r\n# "
        chunk, self.out = self.out[:n], self.out[n:]
        if not chunk:
            time.sleep(0.01)
        return chunk

    def reset_input_buffer(self) -> None:
        self.out = b""

    def close(self) -> None:
        pass


@pytest.fixture
def fc(monkeypatch):
    fake = FakeFC()
    monkeypatch.setattr(fc_serial, "_open", lambda port: fake)
    return fake


def test_the_model_ignores_hash_followed_by_enter():
    fake = FakeFC()
    fake.write(b"#\r\n")
    time.sleep(0.15)
    assert fake.read(4096) == b"" and not fake.in_cli


def test_read_cli_enters_with_a_bare_hash_and_reads(fc):
    r = fc_serial.read_cli("fake", ["version"])
    assert "error" not in r, r
    assert r["outputs"]["version"].startswith("# Betaflight / STM32F7X2 (F722) 2025.12.2")
    assert fc.sent[0] == b"#"                       # never "#\r\n"
    assert fc.sent[-1] == b"exit\r\n" and not fc.in_cli


def test_read_cli_reports_silence_and_still_refuses_writes(monkeypatch):
    silent = FakeFC()
    silent.write = lambda data: silent.sent.append(data)  # hears nothing
    monkeypatch.setattr(fc_serial, "_open", lambda port: silent)
    r = fc_serial.read_cli("fake", ["version"])
    assert "sent nothing back" in r["error"]
    assert silent.sent.count(b"#") == 2             # retried once
    assert "refusing" in fc_serial.read_cli("fake", ["save"])["error"]
