"""Put the in-browser analyzer into a site build: hosted/build_site.py calls copy_into(site).

    site/analyzer/worker.js, core.js       the Web Worker and its engine
    site/analyzer/vendor/browser_wasi_shim  the WASI shim the decoder runs under (MIT OR Apache-2.0)
    site/analyzer/py/                       the Python it runs (py-files.json), and index.json
                                            listing it for worker.js

blackbox_decode.wasm is not copied: hosted/decoder/build-wasm.sh writes it to
site/analyzer/blackbox_decode.wasm, and a rebuild leaves it in place.

Needs the project's environment (uv run): rapidfuzz's pure-Python sources come from the
installed package, at the version uv.lock pins. Run directly to stage a tree for testing:
    uv run python hosted/analyzer/build_site_part.py OUT
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
from importlib import metadata, util
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
PACKAGE = REPO / "src" / "propwash"
SHIM = REPO / "hosted" / "vendor" / "browser_wasi_shim"
STATIC = ("worker.js", "core.js")
# Never shipped, whatever a manifest edit says: the private transcript tooling and its data.
_PRIVATE = ("youtube", "transcript")


def copy_into(out: Path) -> None:
    dest = Path(out) / "analyzer"
    dest.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((HERE / "py-files.json").read_text())

    for name in STATIC:
        shutil.copyfile(HERE / name, dest / name)
    vendor = dest / "vendor" / SHIM.name
    if vendor.exists():
        shutil.rmtree(vendor)
    shutil.copytree(SHIM, vendor)

    py = dest / "py"
    if py.exists():
        shutil.rmtree(py)
    files: dict[str, Path] = {}
    for rel in manifest["propwash"]:
        files[f"propwash/{rel}"] = PACKAGE / rel
    for rel in manifest["hosted"]:
        files[rel] = HERE / rel
    files.update(_rapidfuzz(manifest["rapidfuzz"]["version"]))
    bad = [rel for rel in files if any(p in rel.lower() for p in _PRIVATE)]
    if bad:
        raise SystemExit(f"build_site_part: refusing to publish {bad}")
    for rel, src in files.items():
        target = py / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)
    # Every file worker.js loads, and a digest of them, so a cached index can't pair with new files.
    names = sorted(rel for rel in files if rel.endswith(".py"))
    digest = hashlib.sha256(b"".join((py / rel).read_bytes() for rel in names)).hexdigest()[:16]
    (py / "index.json").write_text(json.dumps({"files": names, "digest": digest}, indent=1) + "\n")


def _rapidfuzz(version: str) -> dict[str, Path]:
    spec = util.find_spec("rapidfuzz")
    if spec is None or not spec.submodule_search_locations:
        raise SystemExit("build_site_part: rapidfuzz isn't installed; run the site build with the project's "
                         "environment (uv run python hosted/build_site.py)")
    have = metadata.version("rapidfuzz")
    if have != version:
        raise SystemExit(f"build_site_part: rapidfuzz {have} is installed, py-files.json pins {version}")
    root = Path(next(iter(spec.submodule_search_locations)))
    out = {f"rapidfuzz/{p.relative_to(root).as_posix()}": p for p in sorted(root.rglob("*.py"))
           if "__pyinstaller" not in p.parts and "__pycache__" not in p.parts}
    lic = next((f for f in metadata.files("rapidfuzz") or [] if f.name == "LICENSE"), None)
    if lic is None:
        raise SystemExit("build_site_part: rapidfuzz's LICENSE isn't in its installed metadata")
    out["rapidfuzz/LICENSE"] = Path(lic.locate())
    return out


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: build_site_part.py OUT")
    copy_into(Path(sys.argv[1]))
    print(f"analyzer -> {Path(sys.argv[1]) / 'analyzer'}")
