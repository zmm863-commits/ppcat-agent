#!/usr/bin/env python3
"""Regenerate (or verify) the frozen expected outputs.

`--check` is what CI runs: it fails when a fixture's expected output no longer
matches the reference implementation, which usually means someone changed the
spec without bumping the version.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]


def load_reference():
    target = ROOT / "reference" / "agentlog_ref.py"
    spec = importlib.util.spec_from_file_location("agentlog_ref", target)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    check = "--check" in argv
    reference = load_reference()
    changed = []
    for log in sorted((ROOT / "fixtures").glob("*.jsonl")):
        expected_path = log.with_suffix(".expected.json")
        actual = reference.describe(log)
        if check:
            if not expected_path.is_file():
                changed.append(f"{log.name}: missing {expected_path.name}")
                continue
            expected = json.loads(expected_path.read_text(encoding="utf-8"))
            if expected != actual:
                changed.append(f"{log.name}: expected file is stale")
        else:
            expected_path.write_text(
                json.dumps(actual, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            print(f"froze {expected_path.name}")
    if check:
        if changed:
            print("\n".join(changed))
            print("\nrun: python3 scripts/freeze_fixtures.py", file=sys.stderr)
            return 1
        print("ok: fixtures match the reference implementation")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
