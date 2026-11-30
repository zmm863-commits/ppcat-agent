"""Build a wheel without any build tooling.

A wheel is a zip with a specific layout, and this project has zero dependencies,
so it can build its own artifact with nothing but the standard library. That
matters here for a concrete reason: this machine cannot fetch `wheel` from PyPI
(hash mismatch on the mirror), and a package you cannot build on the machine you
develop on is a package you cannot verify.

    python3 scripts/build_wheel.py          # -> dist/ppcat_harness-0.2.0-py3-none-any.whl

The output is a normal wheel: `pip install dist/*.whl` works anywhere.
"""

from __future__ import annotations

import hashlib
import sys
import zipfile
from base64 import urlsafe_b64encode
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"


def read_meta() -> tuple[str, str, str]:
    """Pull name/version/summary out of pyproject.toml without a TOML parser dep."""
    import sys

    sys.path.insert(0, str(ROOT))
    from ppcat import tomlfx

    data = tomlfx.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    return project["name"], project["version"], project.get("description", "")


def want(path: Path) -> bool:
    if "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
        return False
    if path.name.startswith("."):
        return False
    return path.is_file()


def main() -> int:
    name, version, summary = read_meta()
    module = name.replace("-", "_")
    dist_info = f"{module}-{version}.dist-info"
    wheel_name = f"{module}-{version}-py3-none-any.whl"
    DIST.mkdir(exist_ok=True)
    target = DIST / wheel_name

    package_dir = ROOT / "ppcat"
    files: list[tuple[Path, str]] = []
    for path in sorted(package_dir.rglob("*")):
        if want(path):
            files.append((path, f"ppcat/{path.relative_to(package_dir).as_posix()}"))

    metadata = (
        "Metadata-Version: 2.1\n"
        f"Name: {name}\n"
        f"Version: {version}\n"
        f"Summary: {summary}\n"
        "Requires-Python: >=3.9\n"
        "License: MIT\n"
        "License-File: LICENSE\n"
        "\n"
        f"{summary}\n"
    )
    wheel_meta = (
        "Wheel-Version: 1.0\n"
        "Generator: ppcat-build-wheel (stdlib)\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    )
    entry_points = "[console_scripts]\nppcat = ppcat.cli:main\n"

    records: list[tuple[str, str, str]] = []

    def digest(data: bytes) -> str:
        h = hashlib.sha256(data).digest()
        return "sha256=" + urlsafe_b64encode(h).decode().rstrip("=")

    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        for path, arcname in files:
            blob = path.read_bytes()
            zf.writestr(arcname, blob)
            records.append((arcname, digest(blob), str(len(blob))))
        # Ship every licence the package contains, not just the kernel's: the
        # agentlog spec under protocol/ is Apache-2.0 and travels in the sdist.
        licence_files = [
            (ROOT / "LICENSE", f"{dist_info}/licenses/LICENSE"),
            (ROOT / "protocol" / "LICENSE", f"{dist_info}/licenses/LICENSE.agentlog"),
            (ROOT / "protocol" / "NOTICE", f"{dist_info}/licenses/NOTICE.agentlog"),
        ]
        for source, arcname in licence_files:
            if not source.is_file():
                continue
            blob = source.read_bytes()
            zf.writestr(arcname, blob)
            records.append((arcname, digest(blob), str(len(blob))))
        for arcname, text in [
            (f"{dist_info}/METADATA", metadata),
            (f"{dist_info}/WHEEL", wheel_meta),
            (f"{dist_info}/entry_points.txt", entry_points),
        ]:
            blob = text.encode("utf-8")
            zf.writestr(arcname, blob)
            records.append((arcname, digest(blob), str(len(blob))))

        record_lines = "\n".join(f"{p},{h},{s}" for p, h, s in records)
        record_lines += f"\n{dist_info}/RECORD,,\n"
        zf.writestr(f"{dist_info}/RECORD", record_lines.encode("utf-8"))

    print(f"[built] {target}  ({target.stat().st_size:,} bytes, {len(files)} package files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
