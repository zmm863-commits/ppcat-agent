"""The protocol surface: one canonical description of a session log.

`ppcat-replay` is what another implementation of this protocol has to match.
It reads a log and prints a single JSON object:

    {"messages": [...], "pending": [...], "terminal": {...}, "system": "..."}

Everything about the kernel that is *semantics* lives in that object. A C, Rust
or MicroPython implementation that can produce the same JSON from the same log
is a conforming implementation -- it does not need to share a line of code with
this one.

That is the point: the portable asset is the log and the rules for reading it,
not Python.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from .log import SessionLog, read_events

PROTOCOL_NAME = "agentlog"
PROTOCOL_VERSION = "1"
PROTOCOL_ID = f"{PROTOCOL_NAME}/{PROTOCOL_VERSION}"


def describe(path: str | Path) -> dict[str, Any]:
    """Canonical, implementation-neutral view of one session log."""
    # Read-only: no lock, so describing a fixture never leaves a
    # .lock file beside it and never blocks a concurrent writer.
    log = SessionLog.load(Path(path), lock=False)
    events = read_events(Path(path))

    terminal: dict[str, Any] | None = None
    compactions: list[dict[str, Any]] = []
    effects: list[dict[str, Any]] = []
    for event in events:
        if event.kind == "loop.end":
            terminal = {
                "reason": event.data.get("reason"),
                "steps": event.data.get("steps"),
                "seq": event.seq,
            }
        elif event.kind == "effect":
            effects.append(
                {
                    "seq": event.seq,
                    "call_id": event.data.get("call_id"),
                    "name": event.data.get("name"),
                    "phase": event.data.get("phase"),
                    "attempt": event.data.get("attempt", 1),
                    "has_result": bool(event.data.get("result")),
                }
            )
        elif event.kind == "compaction":
            compactions.append({
                "seq": event.seq,
                "covered_prefix": event.data.get("covered_prefix"),
                "has_summary": bool(event.data.get("summary_message")),
            })

    return {
        "protocol": PROTOCOL_ID,
        "system": log.system_prompt(),
        "messages": log.messages(),
        "pending": log.pending_tool_calls(),
        "terminal": terminal,
        "compactions": compactions,
        "effects": effects,
        "events": len(events),
    }


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print("usage: python -m ppcat.protocol replay <session.jsonl>", file=sys.stderr)
        print("       python -m ppcat.protocol version", file=sys.stderr)
        return 0 if argv else 2
    if argv[0] == "version":
        print(PROTOCOL_ID)
        return 0
    if argv[0] == "replay":
        if len(argv) < 2:
            print("error: replay needs a log path", file=sys.stderr)
            return 2
        print(json.dumps(describe(argv[1]), ensure_ascii=False, indent=2))
        return 0
    print(f"error: unknown command {argv[0]!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
