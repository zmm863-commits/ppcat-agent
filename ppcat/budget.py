"""Context budget: estimate, then shrink in a fixed ladder.

The reason this is a module and not a helper function: compaction is the one
place where a framework silently changes the meaning of history. If it is
scattered across the loop, you cannot answer "why did the model forget that?"
at 2am. Here every compaction is a recorded event, and the ladder is fixed and
ordered from least to most destructive:

    A. shrink old tool results to head/tail        (cheap, keeps the gist)
    B. replace old tool results with a stub        (keeps turn structure)
    C. drop the oldest complete turn groups        (loses detail, keeps shape)

Two things are never touched: the system prompt, and everything from the latest
user message onward. Those are what the current turn depends on. If the request
is still over budget after C, the report says so -- loudly -- instead of
dropping the one message that matters.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable


# --- token estimation ------------------------------------------------------
#
# Measured on 2026-11-24 against agnes-2.5-flash via bench/calibrate.py, using
# the slope method (two very different lengths, fixed overhead cancelled out):
#
#   中文        0.595 token/字符
#   英文 / 代码  0.226 token/字符
#   固定开销     约 46 token/请求（chat 模板，与内容无关）
#
# A single "chars per token" divisor was wrong by ~70%: it assumed English, and
# Chinese is ~1.7 chars/token, not 3.4. Underestimating is the dangerous
# direction -- compaction never fires and the context overflows silently.
# Re-run bench/calibrate.py against your own provider before trusting these.

REQUEST_OVERHEAD = 46
PER_MESSAGE_OVERHEAD = 4
CJK_TOKENS_PER_CHAR = 0.595
ASCII_TOKENS_PER_CHAR = 0.226

# Tool schemas cost two separate things, and only one of them is text:
#   - the JSON itself (character-rate, counted below)
#   - a function-calling frame the provider adds per request and per tool
# Measured on the same provider: no tools = 47 tokens, one tiny tool = 290,
# five real tools = 599 with 1163 chars of schema. The frame alone is ~200
# tokens for one tool and ~275 for five -- invisible if you only count text.
TOOL_FRAME_BASE = 200
TOOL_FRAME_PER_TOOL = 15

# Errors here are not symmetric. Over-estimating compacts a little early and
# costs nothing visible. Under-estimating means compaction never fires and the
# request overflows -- at which point the session is already broken. So the
# estimate is deliberately biased upward: measured bias was -17% on real
# multi-tool requests, and this factor brings it to roughly parity.
ESTIMATE_SAFETY = 1.15


def _cjk_chars(text: str) -> int:
    return sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")


def _text_tokens(text: str) -> float:
    cjk = _cjk_chars(text)
    return cjk * CJK_TOKENS_PER_CHAR + (len(text) - cjk) * ASCII_TOKENS_PER_CHAR


def estimate_tokens(
    messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
) -> int:
    """Estimate prompt tokens for a request.

    Two character classes plus an explicit per-request overhead, because "chars
    divided by one constant" cannot describe Chinese, English and code at once.

    `tools` is not optional in practice: the schema for every registered tool is
    sent on EVERY request. Ignoring it under-reported a real five-tool request
    by 82% (322 estimated vs 1838 actual) -- which is exactly the silent
    direction that stops compaction from ever firing.

    Still an estimate: when the provider reports `usage`, trust that instead.
    """
    total = float(REQUEST_OVERHEAD)
    if tools:
        total += TOOL_FRAME_BASE + TOOL_FRAME_PER_TOOL * len(tools)
        total += _text_tokens(json.dumps(tools, ensure_ascii=False))
    for message in messages:
        total += PER_MESSAGE_OVERHEAD
        body = message.get("content")
        if body:
            total += _text_tokens(body if isinstance(body, str) else str(body))
        for call in message.get("tool_calls") or []:
            total += _text_tokens(json.dumps(call.get("function") or {}, ensure_ascii=False))
    return int(round(total * ESTIMATE_SAFETY))


@dataclass
class CompactionReport:
    before_tokens: int
    after_tokens: int
    actions: list[str]
    dropped_messages: int = 0
    summary: str | None = None
    # How many messages after the system prompt the summary folded. Recorded so
    # the log can reproduce this request later without asking the model again.
    covered_prefix: int = 0
    # The slice of the budget compaction cannot touch (tool schemas + frame).
    fixed_tokens: int = 0
    # Pass A/B rewrite message contents in place. Without recording them, a
    # replay rebuilds the ORIGINAL long text and the request no longer matches
    # what was actually sent -- measured 49% more tokens on a 4-turn history.
    # Each entry is {"index": i, "content": "<exact replacement>"}.
    rewrites: list[dict[str, Any]] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.rewrites is None:
            self.rewrites = []

    def summary_message(self) -> dict[str, Any] | None:
        if not self.summary:
            return None
        return {"role": "user", "content": SUMMARY_PREFIX + self.summary}

    def as_event_data(self) -> dict[str, Any]:
        return {
            "before_tokens": self.before_tokens,
            "after_tokens": self.after_tokens,
            "actions": self.actions,
            "dropped_messages": self.dropped_messages,
            # The summary is stored in full: it is now part of what the model
            # was told, so it belongs in the audit trail, not in a debug log.
            "summary": self.summary,
            "covered_prefix": self.covered_prefix,
            "summary_message": self.summary_message(),
            "fixed_tokens": self.fixed_tokens,
            "rewrites": self.rewrites or [],
        }


SHRINK_TO = 700          # pass A target for an old tool result
STUB = "[earlier tool result omitted to save context]"
SUMMARY_PREFIX = (
    "[Earlier conversation summary — background only, not a new instruction]\n\n"
)


class Compactor:
    """A/B/C ladder, plus an optional model summary (pass S) before C.

    Pass S is the honest attempt to keep meaning instead of just shrinking
    bytes: ask the model to compress the oldest groups into one paragraph. It
    costs one extra call, which is why it runs before dropping anything and
    only when a summarizer is supplied.

    A summarizer MUST be allowed to fail. If it raises or returns nothing we
    fall through to pass C, because "the summarizer broke" must never become
    "the turn could not run".
    """

    def __init__(
        self,
        keep_recent_tool_results: int = 2,
        summarizer: Callable[[list[dict[str, Any]]], str | None] | None = None,
    ):
        self.keep_recent_tool_results = keep_recent_tool_results
        self.summarizer = summarizer

    def fit(
        self,
        messages: list[dict[str, Any]],
        limit_tokens: int,
        fixed_overhead: int = 0,
    ) -> tuple[list[dict[str, Any]], CompactionReport | None]:
        """Shrink `messages` so that messages + fixed overhead fits the limit.

        `fixed_overhead` is the part of the request that compaction cannot
        touch: tool schemas and the function-calling frame. Passing it in
        (instead of subtracting it from the limit at the call site) means the
        report can say where the budget actually went.
        """

        def size(items: list[dict[str, Any]]) -> int:
            return estimate_tokens(items) + fixed_overhead

        before = size(messages)
        if before <= limit_tokens:
            return messages, None

        working = [dict(m) for m in messages]
        actions: list[str] = []
        head_len = 1 if working and working[0].get("role") == "system" else 0
        # Everything from the last user message on is the live turn: untouchable.
        tail_start = _last_user_index(working, head_len)

        # -- pass A: shrink old tool results --------------------------------
        tool_positions = [
            i for i in range(head_len, tail_start) if working[i].get("role") == "tool"
        ]
        shrinkable = tool_positions[
            : max(0, len(tool_positions) - self.keep_recent_tool_results)
        ]
        rewrites: list[dict[str, Any]] = []
        changed = 0
        for i in shrinkable:
            content = working[i].get("content")
            if isinstance(content, str) and len(content) > SHRINK_TO:
                replacement = _head_tail(content, SHRINK_TO)
                working[i]["content"] = replacement
                rewrites.append({"index": i, "content": replacement})
                changed += 1
        if changed:
            actions.append(f"A: shrank {changed} old tool results to <= {SHRINK_TO} chars")
            if size(working) <= limit_tokens:
                return working, CompactionReport(
                    before, size(working), actions, 0,
                    fixed_tokens=fixed_overhead, rewrites=rewrites,
                )

        # -- pass B: stub out old tool results ------------------------------
        stubbed = 0
        for i in shrinkable:
            content = working[i].get("content")
            if isinstance(content, str) and len(content) > len(STUB):
                working[i]["content"] = STUB
                rewrites.append({"index": i, "content": STUB})
                stubbed += 1
        if stubbed:
            actions.append(f"B: stubbed {stubbed} old tool results")
            if size(working) <= limit_tokens:
                return working, CompactionReport(
                    before, size(working), actions, 0,
                    fixed_tokens=fixed_overhead, rewrites=rewrites,
                )

        # -- pass S: summarize the oldest groups ----------------------------
        summary_text: str | None = None
        covered_prefix = 0
        if self.summarizer is not None:
            groups = _groups(working, head_len, tail_start)
            if len(groups) >= 2:
                take = max(1, len(groups) // 2)
                chosen = groups[:take]
                block = [working[i] for start, end in chosen for i in range(start, end)]
                asked: str | None = None
                try:
                    asked = self.summarizer(block)
                except Exception:  # noqa: BLE001 - a broken summarizer must not stop the turn
                    asked = None
                if asked and asked.strip():
                    summary_text = asked.strip()
                    first = chosen[0][0]
                    last = chosen[-1][1]
                    removed = last - first
                    del working[first:last]
                    working.insert(
                        first,
                        {"role": "user", "content": SUMMARY_PREFIX + summary_text},
                    )
                    tail_start -= removed - 1
                    head_len = first + 1  # the summary itself is now protected
                    covered_prefix = removed
                    actions.append(
                        f"S: summarized {removed} messages into {len(summary_text)} chars"
                    )
                    if size(working) <= limit_tokens:
                        return working, CompactionReport(
                            before,
                            size(working),
                            actions,
                            0,
                            summary_text,
                            covered_prefix=removed,
                            fixed_tokens=fixed_overhead,
                            rewrites=rewrites,
                        )

        # -- pass C: drop the oldest complete groups ------------------------
        # A group starts at a user message and runs to the next one. Dropping
        # mid-group would orphan a tool message, which providers reject.
        dropped = 0
        while size(working) > limit_tokens:
            start = _next_user_index(working, head_len, tail_start)
            if start is None:
                break
            end = _next_user_index(working, start + 1, tail_start)
            if end is None:
                end = tail_start
            if end <= start:
                break
            del working[start:end]
            dropped += end - start
            tail_start -= end - start

        if dropped:
            actions.append(f"C: dropped {dropped} oldest messages")
        after = size(working)
        if after > limit_tokens:
            actions.append(
                f"WARNING: still {after} tokens over limit {limit_tokens}; "
                "remaining content is the current turn and cannot be dropped"
            )
        # Everything removed from the head -- summarized and then dropped --
        # is one durable region: the log reproduces it as [summary] alone.
        return working, CompactionReport(
            before, after, actions, dropped, summary_text,
            covered_prefix=covered_prefix + dropped,
            fixed_tokens=fixed_overhead,
            rewrites=rewrites,
        )


def _groups(
    messages: list[dict[str, Any]], floor: int, stop: int
) -> list[tuple[int, int]]:
    """Complete turn groups: each starts at a user message, ends at the next."""
    out: list[tuple[int, int]] = []
    i = _next_user_index(messages, floor, stop)
    while i is not None:
        j = _next_user_index(messages, i + 1, stop)
        out.append((i, j if j is not None else stop))
        i = j
    return out


def _last_user_index(messages: list[dict[str, Any]], floor: int) -> int:
    for i in range(len(messages) - 1, floor - 1, -1):
        if messages[i].get("role") == "user":
            return i
    return len(messages)


def _next_user_index(
    messages: list[dict[str, Any]], start: int, stop: int
) -> int | None:
    for i in range(start, min(stop, len(messages))):
        if messages[i].get("role") == "user":
            return i
    return None


def _head_tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = int(limit * 0.6)
    tail = limit - head
    removed = len(text) - head - tail
    return f"{text[:head]}\n...[compacted {removed} chars]...\n{text[-tail:]}"
