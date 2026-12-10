"""Event vocabulary.

The session log is an append-only list of these. Nothing else is durable:
if a fact is not an event, it does not exist after a crash.

Design note: an assistant turn records BOTH its text and its tool calls in a
single `assistant.message` event. That is deliberate — it means a request can
always be rebuilt from the log alone (see log.messages()), and it means running
a tool is always preceded by a durable record of the intent to run it.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

# --- event kinds -----------------------------------------------------------

SESSION_START = "session.start"
USER_MESSAGE = "user.message"
ASSISTANT_MESSAGE = "assistant.message"
TOOL_RESULT = "tool.result"
# Two-phase record for a tool call whose effect leaves the process (a shell
# command that posted a form, sent a message, moved money). `begin` is written
# before the tool runs, `done` after it returns, carrying the result. A crash
# between them leaves a window the log can SEE, which is the difference between
# "we might have double-charged and we know it" and "we might have".
EFFECT = "effect"
COMPACTION = "compaction"
RETRY = "retry"
CHECK = "check.result"
LOOP_END = "loop.end"
ERROR = "error"

ALL_KINDS = (
    SESSION_START,
    USER_MESSAGE,
    ASSISTANT_MESSAGE,
    TOOL_RESULT,
    EFFECT,
    COMPACTION,
    RETRY,
    CHECK,
    LOOP_END,
    ERROR,
)


def now() -> str:
    # Fixed format: time.strftime("%z") is empty on some platforms, which would
    # silently make every timestamp in the log a different shape.
    from .plat import utc_timestamp

    return utc_timestamp()


@dataclass
class Event:
    seq: int
    ts: str
    kind: str
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"seq": self.seq, "ts": self.ts, "kind": self.kind, "data": self.data}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Event":
        kind = raw.get("kind")
        if kind not in ALL_KINDS:
            raise ValueError(f"unknown event kind: {kind!r}")
        return cls(
            seq=int(raw["seq"]),
            ts=str(raw.get("ts") or ""),
            kind=kind,
            data=raw.get("data") or {},
        )
