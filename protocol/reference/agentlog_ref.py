#!/usr/bin/env python3
"""agentlog reference implementation.

Written from `README.md` alone, not copied from any product's source. That
matters: if this file and the conformance fixtures agree, the spec is
implementable; if they disagree, either the spec is ambiguous or one of them is
wrong, and both are worth fixing.

Deliberately boring: standard library only, no classes, no cleverness. A reader
should be able to check any line against the spec text.

    python3 reference/agentlog_ref.py <session.jsonl>    # canonical JSON
    python3 reference/agentlog_ref.py --version
"""

from __future__ import annotations

import json
import sys

NAME = "agentlog"
VERSION = "1"
PROTOCOL_ID = f"{NAME}/{VERSION}"

# Unknown kinds are skipped, never fatal: a newer writer must not brick an older
# reader (spec section 6). Malformed JSON is still an error.
KNOWN_KINDS = {
    "session.start",
    "user.message",
    "assistant.message",
    "tool.result",
    # 1.1.0: the two-phase window around a tool call whose effect leaves the
    # process. Readers that predate it skip it (spec section 6), which is why
    # adding a kind is compatible and changing an existing one would not be.
    "effect",
    "loop.end",
    "compaction",
    "retry",
    "check.result",
    "error",
}


class LogError(Exception):
    pass


def read_events(path):
    events = []
    with open(path, encoding="utf-8") as fh:
        lines = fh.readlines()
    for index, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            # A crash mid-write leaves one truncated tail line; only the LAST
            # line may be incomplete. Anything else is corruption.
            if index == len(lines):
                break
            raise LogError(f"{path}:{index}: corrupt event: {exc}") from exc
        if event.get("kind") in KNOWN_KINDS:
            events.append(event)
    # seq is positional. Skipping an unknown kind must not look like a gap.
    for position, event in enumerate(events, 1):
        event["seq"] = position
    return events


def build_messages(events):
    system = ""
    for event in events:
        if event["kind"] == "session.start":
            system = str(event.get("data", {}).get("system") or "")
            break

    # A tool result may only be emitted next to a call that has one.
    results = {}
    for event in events:
        if event["kind"] == "tool.result":
            data = event.get("data", {})
            results[str(data.get("call_id") or "")] = str(data.get("content") or "")

    messages = []
    if system:
        messages.append({"role": "system", "content": system})

    for event in events:
        kind = event["kind"]
        data = event.get("data", {})
        if kind == "user.message":
            messages.append({"role": "user", "content": str(data.get("text") or "")})
            continue
        if kind != "assistant.message":
            continue

        text = str(data.get("text") or "")
        calls = list(data.get("tool_calls") or [])
        if any(str(call.get("id") or "") not in results for call in calls):
            # Incomplete turn: withhold it entirely (text included). The loop
            # will resume it; half a turn in history confuses the next request.
            continue

        entry = {"role": "assistant", "content": text}
        if calls:
            entry["tool_calls"] = [
                {
                    "id": call["id"],
                    "type": "function",
                    "function": {
                        "name": call["name"],
                        "arguments": json.dumps(call.get("arguments") or {}, ensure_ascii=False),
                    },
                }
                for call in calls
            ]
        if text or calls:
            messages.append(entry)
        for call in calls:
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": results[call["id"]],
                }
            )

    return apply_compactions(messages, events)


def apply_compactions(messages, events):
    for event in events:
        if event["kind"] != "compaction":
            continue
        covered = int(event.get("data", {}).get("covered_prefix") or 0)
        if covered <= 0:
            continue
        head = 1 if messages and messages[0].get("role") == "system" else 0
        if len(messages) < head + covered:
            continue
        summary = event["data"].get("summary_message")
        keep = [dict(summary)] if summary else []
        messages = messages[:head] + keep + messages[head + covered:]
    return messages


def pending_calls(events):
    recorded = []
    answered = set()
    for event in events:
        kind = event["kind"]
        data = event.get("data", {})
        if kind == "assistant.message":
            recorded.extend(data.get("tool_calls") or [])
        elif kind == "tool.result":
            answered.add(str(data.get("call_id") or ""))
    return [call for call in recorded if str(call.get("id") or "") not in answered]


def describe(path):
    events = read_events(path)

    terminal = None
    compactions = []
    effects = []
    for event in events:
        if event["kind"] == "loop.end":
            terminal = {
                "reason": event.get("data", {}).get("reason"),
                "steps": event.get("data", {}).get("steps"),
                "seq": event["seq"],
            }
        elif event["kind"] == "effect":
            data = event.get("data", {})
            effects.append(
                {
                    "seq": event["seq"],
                    "call_id": data.get("call_id"),
                    "name": data.get("name"),
                    "phase": data.get("phase"),
                    "attempt": data.get("attempt", 1),
                    "has_result": bool(data.get("result")),
                }
            )
        elif event["kind"] == "compaction":
            data = event.get("data", {})
            compactions.append(
                {
                    "seq": event["seq"],
                    "covered_prefix": data.get("covered_prefix"),
                    "has_summary": bool(data.get("summary_message")),
                }
            )

    system = ""
    for event in events:
        if event["kind"] == "session.start":
            system = str(event.get("data", {}).get("system") or "")
            break

    return {
        "protocol": PROTOCOL_ID,
        "system": system,
        "messages": build_messages(events),
        "pending": pending_calls(events),
        "terminal": terminal,
        "compactions": compactions,
        "effects": effects,
        "events": len(events),
    }


def main(argv):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0 if argv else 2
    if argv[0] == "--version":
        print(PROTOCOL_ID)
        return 0
    try:
        print(json.dumps(describe(argv[-1]), ensure_ascii=False, indent=2))
    except (OSError, LogError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
