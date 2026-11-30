#!/usr/bin/env python3
"""Build a source distribution with the standard library.

Same reasoning as build_wheel.py: this machine cannot fetch build tooling, and a
package you cannot build where you develop it is a package you cannot verify.
"""

from __future__ import annotations

import io
import sys
import tarfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"

PATTERNS = (
    "ppcat/*.py", "ppcat/webui.html", "tests/*.py", "docs/*.md", "examples/**/*",
    "bench/*.py", "scripts/*.py", "protocol/**/*", "*.toml", "*.md", "LICENSE", "setup.py",
)


def main() -> int:
    sys.path.insert(0, str(ROOT))
    from ppcat import tomlfx

    data = tomlfx.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    name = project["name"].replace("-", "_")
    version = project["version"]
    base = f"{name}-{version}"

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    pkg_info = (
        "Metadata-Version: 2.1\n"
        f"Name: {project['name']}\n"
        f"Version: {version}\n"
        f"Summary: {project.get('description', '')}\n"
        "Requires-Python: >=3.9\n"
        "License: MIT\n"
        "Description-Content-Type: text/markdown\n"
        "\n"
        f"{readme}\n"
    )

    files = []
    for pattern in PATTERNS:
        files += sorted(ROOT.glob(pattern))

    DIST.mkdir(exist_ok=True)
    target = DIST / f"{base}.tar.gz"
    seen = set()
    with tarfile.open(target, "w:gz") as tar:
        def add_bytes(arcname: str, blob: bytes) -> None:
            info = tarfile.TarInfo(arcname)
            info.size = len(blob)
            info.mtime = int(time.time())
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(blob))

        for path in files:
            if not path.is_file() or "__pycache__" in str(path):
                continue
            arcname = f"{base}/{path.relative_to(ROOT).as_posix()}"
            if arcname in seen:
                continue
            seen.add(arcname)
            add_bytes(arcname, path.read_bytes())
        add_bytes(f"{base}/PKG-INFO", pkg_info.encode("utf-8"))

    print(f"[built] {target}  ({target.stat().st_size:,} bytes, {len(seen)} files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
