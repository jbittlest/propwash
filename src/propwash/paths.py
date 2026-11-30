"""Where propwash keeps its data.

PROPWASH_DATA wins. Otherwise a source checkout (editable install, the MCP server
config) uses <repo>/data wherever it is launched from, and an installed package uses
./data: its own parents[2] would be somewhere inside site-packages.

The dir is made absolute once, here: env files, compose and systemd pass `~` through
unexpanded, and the SITL tooling runs make and the binary from other working dirs.
"""

import os
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
ROOT = PACKAGE.parents[1]
FIXTURES = PACKAGE / "fixtures"  # committed, read-only inputs (SITL harvests)


def _default_data() -> Path:
    if (ROOT / "pyproject.toml").is_file() and (ROOT / "src" / "propwash").is_dir():
        return ROOT / "data"
    return Path.cwd() / "data"


def data_dir(value: str | None = None) -> Path:
    """The absolute data dir for a PROPWASH_DATA value (empty or None: the default)."""
    value = (value or "").strip()
    return (Path(value).expanduser() if value else _default_data()).resolve()


DATA = data_dir(os.environ.get("PROPWASH_DATA"))
SOURCES = DATA / "sources"
DOWNLOADS = DATA / "downloads"
DB_PATH = DATA / "propwash.db"
BIN = DATA / "bin"

for _p in (DATA, SOURCES, DOWNLOADS, BIN):
    _p.mkdir(parents=True, exist_ok=True)
