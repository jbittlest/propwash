"""knowledge.normalize_version: what a pilot types (or a log header says) -> the indexed release."""

import pytest

from propwash import knowledge


@pytest.mark.parametrize(("firmware", "asked", "indexed"), [
    ("betaflight", "4.5", "4.5.5"),
    ("betaflight", "4.5.5", "4.5.5"),
    ("betaflight", "v4.4", "4.4.3"),
    ("betaflight", "4.5.1", "4.5.5"),          # unindexed patch: its own line, not the newest firmware
    ("betaflight", "2025.12.2", "2025.12.5"),
    ("betaflight", "2026.6", "2026.6.2"),
    ("betaflight", "2026.6.1", "2026.6.1"),     # indexed itself, beside the newer 2026.6.2
    ("inav", "9", "9.1.0"),
    ("inav", "8.0.0", "8.0.1"),
    ("betaflight", "4.2.0", "4.2.11"),
    ("betaflight", "3.5", "3.5.7"),
    ("inav", "2.6.0", "2.6.1"),
    ("betaflight", "3.1.0", "3.1.0"),          # a line that isn't indexed stays as asked
])
def test_normalize_version(firmware, asked, indexed):
    assert knowledge.normalize_version(firmware, asked) == indexed
