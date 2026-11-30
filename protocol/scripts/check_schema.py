#!/usr/bin/env python3
"""Validate every fixture against the schema's required fields.

Deliberately does not import `jsonschema`: a contributor should not have to
install anything to run this repository's own checks.
"""

from __future__ import annotations

import glob
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]


def main() -> int:
    schema = json.loads((ROOT / "event.schema.json").read_text(encoding="utf-8"))
    required = {
        rule["if"]["properties"]["kind"]["const"]: rule["then"]["properties"]["data"].get("required", [])
        for rule in schema["allOf"]
    }
    problems = []
    files = sorted(glob.glob(str(ROOT / "fixtures" / "*.jsonl")))
    if not files:
        print("no fixtures found", file=sys.stderr)
        return 1
    for path in files:
        name = pathlib.Path(path).name
        seqs = []
        for lineno, line in enumerate(open(path, encoding="utf-8"), 1):
            if not line.strip():
                continue
            event = json.loads(line)
            for key in ("seq", "ts", "kind", "data"):
                if key not in event:
                    problems.append(f"{name}:{lineno} missing {key}")
            for key in required.get(event.get("kind"), []):
                if key not in event["data"]:
                    problems.append(f"{name}:{lineno} {event['kind']} missing data.{key}")
            seqs.append(event.get("seq"))
        if seqs != list(range(1, len(seqs) + 1)):
            problems.append(f"{name} seq is not contiguous from 1: {seqs}")

    if problems:
        print("\n".join(problems))
        return 1
    print(f"ok: {len(files)} fixtures, {sum(1 for _ in files)} files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
