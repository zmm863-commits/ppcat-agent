"""Validate the token estimator against real per-step usage.

The session total is not enough: a two-step turn costs the sum of two requests,
so comparing that total to one assembled request is meaningless. Every
`assistant.message` now records the provider's own usage, and
`SessionLog.messages_at(seq)` rebuilds the request exactly as it was, so this
compares like with like -- request by request.

    python3 bench/validate_estimator.py <session.jsonl> [--tools-workspace DIR]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ppcat.budget import estimate_tokens  # noqa: E402
from ppcat.log import SessionLog  # noqa: E402
from ppcat.tools import default_tools  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("log")
    parser.add_argument(
        "--tools-workspace",
        default=".",
        help="workspace whose default tool set was active in that session",
    )
    args = parser.parse_args()

    log = SessionLog.load(Path(args.log))
    tools = default_tools(args.tools_workspace).schema()

    rows = []
    for event in log.events:
        if event.kind != "assistant.message":
            continue
        usage = event.data.get("usage") or {}
        actual = usage.get("prompt_tokens")
        if not actual:
            continue
        messages = log.messages_at(event.seq)
        estimated = estimate_tokens(messages, tools)
        rows.append(
            {
                "seq": event.seq,
                "messages": len(messages),
                "actual": actual,
                "estimated": estimated,
                "error_pct": round(100 * (estimated - actual) / actual, 1),
            }
        )

    if not rows:
        print("no per-step usage recorded in this log", file=sys.stderr)
        return 1

    print()
    print(f"  {Path(args.log).name}")
    print(f"  {'步 (seq)':<10}{'消息数':>7}{'真实':>8}{'估算':>8}{'偏差':>9}")
    for row in rows:
        print(
            f"  {row['seq']:<10}{row['messages']:>7}{row['actual']:>8}"
            f"{row['estimated']:>8}{row['error_pct']:>8}%"
        )
    mean_abs = sum(abs(r["error_pct"]) for r in rows) / len(rows)
    print()
    print(f"  平均绝对偏差：{mean_abs:.1f}%  （{len(rows)} 个真实请求）")
    print()
    print(json.dumps({"rows": rows, "mean_abs_error_pct": round(mean_abs, 1)}, ensure_ascii=False, indent=2))
    log.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
