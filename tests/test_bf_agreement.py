"""The numbers README.md quotes for the Betaflight extractor, recomputed from the sources.

Skipped until `propwash fetch` has cloned them; CI's weekly index job fetches everything,
so a change upstream (or in the extractor) that moves a number fails there rather than
leaving the README wrong.
"""

from __future__ import annotations

import pytest

from propwash.ingest import betaflight, bf_reference
from propwash.paths import FIXTURES, SOURCES

SITL_VERSIONS = ["4.4.3", "4.5.5", "2025.12.5", "2026.6.1", "2026.6.2"]  # the committed SITL harvests
# Real-FC `get` dumps in Betaflight's docs that the generic build doesn't match: that
# board's own configuration (DShot burst, a dashboard on I2C, an FC mounted at 45 degrees).
DOCS_DUMP_AGREE = 1082
DOCS_DUMP_DISAGREE = {
    ("4.5.5", "dshot_burst", "OFF", "ON"),
    ("4.5.5", "dashboard_i2c_bus", "0", "1"),
    ("2025.12.5", "dshot_burst", "OFF", "AUTO"),
    ("2025.12.5", "align_board_yaw", "0", "45"),
}


def need_sources(*versions: str) -> None:
    missing = [v for v in versions if not (SOURCES / f"betaflight-{v}" / "src" / "main" / "cli" / "settings.c").is_file()]
    if missing:
        pytest.skip(f"Betaflight sources not fetched: {', '.join(missing)}")


def test_the_sitl_fixtures_are_the_versions_quoted():
    assert sorted(p.stem for p in (FIXTURES / "betaflight-sitl").glob("*.json")) == sorted(SITL_VERSIONS)


@pytest.mark.parametrize("version", SITL_VERSIONS)
def test_static_extraction_agrees_with_sitl_on_everything_both_cover(version):
    need_sources(version)
    v = betaflight.validate(version)
    assert v["sitl"] and v["overlap"] > 250
    for field, ratio in v["agreement"].items():
        agree, total = map(int, ratio.split("/"))
        assert total > 0 and agree == total, (field, ratio, v["mismatches"][:5])


def test_docs_dump_agreement():
    if not bf_reference.GUIDES.is_dir():
        pytest.skip("betaflight-docs not fetched")
    versions = sorted(set(bf_reference.DUMP_VERSION.values()))
    need_sources(*versions)
    rows = [r for v in versions for r in betaflight.parse_version(v)]
    stats = bf_reference.enrich(rows)
    assert set(stats["static_disagree"]) == DOCS_DUMP_DISAGREE
    assert (stats["static_agree"], len(stats["static_disagree"])) == (DOCS_DUMP_AGREE, len(DOCS_DUMP_DISAGREE))


def test_max_aux_channels_assumes_an_fpu_and_says_sitl_differs():
    """Every current FC MCU has an FPU (14 aux channels); SITL has none (6)."""
    need_sources("4.5.5")
    row = next(r for r in betaflight.parse_version("4.5.5") if r["name"] == "max_aux_channels")
    assert row["default_value"] == "14"
    assert row["extra"]["target_dependent"] is True and row["extra"]["sitl_default"] == "6"
