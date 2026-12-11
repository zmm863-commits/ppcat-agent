"""Turn session logs into a usage record.

A log tells you what happened. It does not tell you what it cost, which step
was expensive, whether compaction ever fired, or which tool keeps failing. This
module answers those four questions from the logs alone -- no instrumentation in
the kernel, because the kernel already recorded everything that matters.

The point is not a dashboard. It is the loop: change something, run for a while,
read the report, find the one number that moved. Without that loop you are
guessing which part of the harness is actually load-bearing.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .events import (
    ASSISTANT_MESSAGE,
    COMPACTION,
    EFFECT,
    ERROR,
    LOOP_END,
    RETRY,
    SESSION_START,
    TOOL_RESULT,
    USER_MESSAGE,
)
from .log import SessionLog, read_events

# Reference prices per million tokens. Override with --price-in / --price-out;
# the point is the shape of the number, not the vendor.
DEFAULT_PRICE_IN = 0.28
DEFAULT_PRICE_OUT = 1.10


@dataclass
class StepCost:
    seq: int
    messages: int
    prompt_tokens: int
    completion_tokens: int
    tool_calls: int


@dataclass
class SessionReport:
    name: str
    model: str = ""
    user_messages: int = 0
    turns: int = 0
    steps: list[StepCost] = field(default_factory=list)
    compactions: list[dict[str, Any]] = field(default_factory=list)
    retries: int = 0
    tool_calls: dict[str, int] = field(default_factory=dict)
    tool_failures: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    stop_reasons: dict[str, int] = field(default_factory=dict)
    # Why this file could not be read, if it could not. A corrupt session must
    # show up as one bad row, not take the whole report down with a traceback.
    problem: str = ""
    # Parallelism: how many tool calls the model bundles into one step. High is
    # good -- each extra step is a full round trip that re-sends the history.
    calls_per_step: list[int] = field(default_factory=list)
    # Crash-resume, counted: how many external calls were served from the effect
    # ledger instead of being executed again, and how many windows were left
    # open (state unknown). Non-zero here is a fact about the machine, not a
    # failure -- but it is the number to look at after a power cut.
    effect_replays: int = 0
    effect_unknowns: int = 0
    # What the loop itself said each turn cost. Kept beside the token-derived
    # estimate rather than replacing it: when the two disagree, the price table
    # used at run time is not the one used here.
    reported_cost_usd: float = 0.0
    # Where the cost number came from, per turn: "provider" | "mixed" | "estimated".
    # `cost` above is always the token-derived estimate; this says whether the
    # tokens themselves were real.
    usage_sources: dict[str, int] = field(default_factory=dict)

    @property
    def prompt_tokens(self) -> int:
        return sum(s.prompt_tokens for s in self.steps)

    @property
    def completion_tokens(self) -> int:
        return sum(s.completion_tokens for s in self.steps)

    @property
    def tool_call_count(self) -> int:
        return sum(self.tool_calls.values())

    @property
    def avg_calls_per_step(self) -> float:
        if not self.calls_per_step:
            return 0.0
        return sum(self.calls_per_step) / len(self.calls_per_step)

    @property
    def parallel_steps(self) -> int:
        return sum(1 for n in self.calls_per_step if n > 1)

    @property
    def max_calls_in_step(self) -> int:
        return max(self.calls_per_step) if self.calls_per_step else 0

    @property
    def most_expensive_step(self) -> StepCost | None:
        return max(self.steps, key=lambda s: s.prompt_tokens) if self.steps else None

    def cost(self, price_in: float = DEFAULT_PRICE_IN, price_out: float = DEFAULT_PRICE_OUT) -> float:
        return (
            self.prompt_tokens / 1_000_000 * price_in
            + self.completion_tokens / 1_000_000 * price_out
        )

    def as_dict(self, price_in: float, price_out: float) -> dict[str, Any]:
        expensive = self.most_expensive_step
        return {
            "name": self.name,
            "model": self.model,
            "user_messages": self.user_messages,
            "turns": self.turns,
            "steps": len(self.steps),
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cost_usd": round(self.cost(price_in, price_out), 6),
            "most_expensive_step": {
                "seq": expensive.seq,
                "prompt_tokens": expensive.prompt_tokens,
            }
            if expensive
            else None,
            "compactions": len(self.compactions),
            "compaction_levels": [
                action.split(":")[0] for c in self.compactions for action in (c.get("actions") or [])
                if ":" in action
            ],
            "retries": self.retries,
            "tool_calls": self.tool_calls,
            "avg_calls_per_step": round(self.avg_calls_per_step, 2),
            "parallel_steps": self.parallel_steps,
            "max_calls_in_step": self.max_calls_in_step,
            "tool_failures": len(self.tool_failures),
            "errors": self.errors,
            "stop_reasons": self.stop_reasons,
            "effect_replays": self.effect_replays,
            "effect_unknowns": self.effect_unknowns,
            "reported_cost_usd": round(self.reported_cost_usd, 6),
            "usage_sources": self.usage_sources,
        }


def analyze(path: Path | str) -> SessionReport:
    path = Path(path)
    events = read_events(path)
    report = SessionReport(name=path.name)
    call_names: dict[str, str] = {}

    for event in events:
        data = event.data
        if event.kind == SESSION_START:
            report.model = str(data.get("model") or "")
        elif event.kind == USER_MESSAGE:
            report.user_messages += 1
        elif event.kind == ASSISTANT_MESSAGE:
            usage = data.get("usage") or {}
            calls = data.get("tool_calls") or []
            for call in calls:
                name = str(call.get("name") or "?")
                call_names[str(call.get("id") or "")] = name
                report.tool_calls[name] = report.tool_calls.get(name, 0) + 1
            report.calls_per_step.append(len(calls))
            report.steps.append(
                StepCost(
                    seq=event.seq,
                    messages=0,
                    prompt_tokens=int(usage.get("prompt_tokens") or 0),
                    completion_tokens=int(usage.get("completion_tokens") or 0),
                    tool_calls=len(calls),
                )
            )
        elif event.kind == TOOL_RESULT:
            if data.get("replayed"):
                report.effect_replays += 1
            if data.get("effect_unknown"):
                report.effect_unknowns += 1
            if data.get("is_error"):
                report.tool_failures.append(
                    {
                        "seq": event.seq,
                        "name": str(data.get("name") or call_names.get(str(data.get("call_id")), "?")),
                        "content": str(data.get("content") or "")[:200],
                    }
                )
        elif event.kind == COMPACTION:
            report.compactions.append(data)
        elif event.kind == RETRY:
            report.retries += 1
        elif event.kind == ERROR:
            report.errors.append({"seq": event.seq, **data})
        elif event.kind == LOOP_END:
            report.turns += 1
            report.reported_cost_usd += float(data.get("cost_usd") or 0.0)
            source = str(data.get("usage_source") or "estimated")
            report.usage_sources[source] = report.usage_sources.get(source, 0) + 1
            reason = str(data.get("reason") or "?")
            report.stop_reasons[reason] = report.stop_reasons.get(reason, 0) + 1
    return report


def analyze_dir(directory: Path | str) -> list[SessionReport]:
    """Analyse every session in a directory, degrading instead of raising.

    One truncated or hand-edited file used to abort the entire usage report with
    a Python traceback -- the opposite of this project's rule that failures
    become results, not exceptions. A broken file is now a row that says so.
    """
    directory = Path(directory)
    if not directory.exists():
        return []
    reports: list[SessionReport] = []
    for path in sorted(directory.glob("*.jsonl")):
        try:
            reports.append(analyze(path))
        except Exception as exc:  # noqa: BLE001 - one bad file must not hide the rest
            reports.append(SessionReport(name=path.name, problem=f"{type(exc).__name__}: {exc}"[:200]))
    return reports


def render(
    reports: list[SessionReport],
    price_in: float = DEFAULT_PRICE_IN,
    price_out: float = DEFAULT_PRICE_OUT,
) -> str:
    if not reports:
        return "no sessions found"
    broken = [r for r in reports if r.problem]

    lines: list[str] = []
    total_prompt = sum(r.prompt_tokens for r in reports)
    total_completion = sum(r.completion_tokens for r in reports)
    total_cost = sum(r.cost(price_in, price_out) for r in reports)
    total_turns = sum(r.turns for r in reports)
    total_steps = sum(len(r.steps) for r in reports)
    total_tools = sum(r.tool_call_count for r in reports)
    total_failures = sum(len(r.tool_failures) for r in reports)
    total_compactions = sum(len(r.compactions) for r in reports)
    total_retries = sum(r.retries for r in reports)
    total_replays = sum(r.effect_replays for r in reports)
    total_unknowns = sum(r.effect_unknowns for r in reports)

    lines.append("=" * 76)
    readable = len(reports) - len(broken)
    suffix = f"（{len(broken)} 个无法读取）" if broken else ""
    lines.append(f"  使用记录 · {readable} 个会话{suffix}")
    lines.append("=" * 76)
    if broken:
        lines.append("")
        lines.append("  无法读取的会话")
        for report in broken:
            lines.append(f"    {report.name[:30]:<30} {report.problem}")
        lines.append("")
    lines.append(
        f"  轮次 {total_turns}   步 {total_steps}   工具调用 {total_tools}"
        f"   失败 {total_failures}   压缩 {total_compactions}   重试 {total_retries}"
    )
    if total_replays or total_unknowns:
        # Only when it happened. A clean session should not carry a zero row that
        # looks like a warning.
        lines.append(
            f"  续跑：账本回放 {total_replays} 次（没重复打出去）"
            f"   窗口未闭合 {total_unknowns} 次（状态未知，未重跑）"
        )
    estimated_turns = sum(r.usage_sources.get("estimated", 0) for r in reports)
    mixed_turns = sum(r.usage_sources.get("mixed", 0) for r in reports)
    if estimated_turns or mixed_turns:
        lines.append(
            f"  成本来源：{estimated_turns} 轮是本地估算"
            + (f"、{mixed_turns} 轮混合（部分步没拿到用量）" if mixed_turns else "")
            + "；provider 不回 usage 时，上面的金额只能当量级看"
        )
    if total_prompt == 0:
        # The built-in scripted providers do not report usage. Printing
        # "$0.0000" there reads like a bug on a user's very first session.
        lines.append(
            "  prompt/completion 未知 —— 脚本模型不返回用量；接真模型后这里才有数字"
        )
    else:
        lines.append(
            f"  prompt {total_prompt:,}   completion {total_completion:,}"
            f"   成本 ${total_cost:.4f}"
            f"  (按 ${price_in}/M 输入, ${price_out}/M 输出)"
        )
    lines.append("")

    # -- per session ------------------------------------------------------
    lines.append(f"  {'会话':<26}{'轮':>4}{'步':>4}{'工具':>5}{'失败':>5}{'压缩':>5}{'prompt':>10}{'最贵步':>9}")
    for report in reports:
        expensive = report.most_expensive_step
        lines.append(
            f"  {report.name[:26]:<26}{report.turns:>4}{len(report.steps):>4}"
            f"{report.tool_call_count:>5}{len(report.tool_failures):>5}"
            f"{len(report.compactions):>5}{report.prompt_tokens:>10,}"
            f"{(expensive.prompt_tokens if expensive else 0):>9,}"
        )
    lines.append("")

    # -- the three questions ---------------------------------------------
    lines.append("  哪一步最贵")
    ranked = sorted(
        ((r, s) for r in reports for s in r.steps),
        key=lambda pair: pair[1].prompt_tokens,
        reverse=True,
    )[:5]
    if not ranked:
        lines.append("    （没有记录到 usage：日志来自不支持用量回报的 provider）")
    for report, step in ranked:
        share = 100 * step.prompt_tokens / total_prompt if total_prompt else 0
        lines.append(
            f"    {report.name[:22]:<22} seq {step.seq:<4}"
            f"{step.prompt_tokens:>8,} tokens  占总量 {share:>5.1f}%"
            f"  工具 {step.tool_calls}"
        )
    lines.append("")

    lines.append("  压缩触发情况")
    if not total_compactions:
        lines.append("    一次都没触发（说明还没撞到预算上限）")
    for report in reports:
        for compaction in report.compactions:
            actions = "; ".join(compaction.get("actions") or [])
            fixed = int(compaction.get("fixed_tokens") or 0)
            share = (
                f"   其中工具 schema 固定占 {fixed:,} ({100 * fixed / max(1, compaction.get('before_tokens') or 1):.0f}%)"
                if fixed
                else ""
            )
            lines.append(
                f"    {report.name[:22]:<22}"
                f"{compaction.get('before_tokens'):>8,} → {compaction.get('after_tokens'):>7,}"
                f"   {actions}"
            )
            if share:
                lines.append(share)
            if compaction.get("summary"):
                lines.append(f"      摘要 {len(compaction['summary'])} 字符")
    lines.append("")

    lines.append("  工具并行度（一步里发几个调用；多=少往返）")
    total_calls_in_steps = sum(r.tool_call_count for r in reports)
    total_steps_with_calls = sum(1 for r in reports for n in r.calls_per_step if n)
    if not total_steps_with_calls:
        lines.append("    没有工具调用")
    else:
        avg = total_calls_in_steps / total_steps_with_calls
        best = max((r for r in reports), key=lambda r: r.max_calls_in_step, default=None)
        parallel = sum(r.parallel_steps for r in reports)
        lines.append(
            f"    平均每步 {avg:.2f} 个调用；{parallel} 步是并行的；"
            f"单步最多 {best.max_calls_in_step if best else 0} 个"
        )
        for report in reports:
            if report.tool_call_count:
                lines.append(
                    f"    {report.name[:22]:<22} 调用 {report.tool_call_count}"
                    f"  步数 {len(report.steps)}  每步 {report.avg_calls_per_step:.2f}"
                    f"  并行步 {report.parallel_steps}"
                )
    lines.append("")

    lines.append("  工具失败")
    if not total_failures:
        lines.append("    没有失败")
    by_tool: dict[str, int] = {}
    for report in reports:
        for failure in report.tool_failures:
            by_tool[failure["name"]] = by_tool.get(failure["name"], 0) + 1
    for name, count in sorted(by_tool.items(), key=lambda kv: -kv[1]):
        calls = sum(r.tool_calls.get(name, 0) for r in reports)
        rate = 100 * count / calls if calls else 0
        lines.append(f"    {name:<20} 失败 {count} / 调用 {calls}  ({rate:.0f}%)")
    for report in reports:
        for failure in report.tool_failures[:3]:
            lines.append(f"      · {failure['name']}: {failure['content'][:110]}")
    lines.append("")

    lines.append("  轮次结束原因")
    reasons: dict[str, int] = {}
    for report in reports:
        for reason, count in report.stop_reasons.items():
            reasons[reason] = reasons.get(reason, 0) + count
    if not reasons:
        lines.append("    （没有完成的轮次）")
    for reason, count in sorted(reasons.items(), key=lambda kv: -kv[1]):
        lines.append(f"    {reason:<16}{count}")
    lines.append("")

    if total_retries:
        lines.append(f"  重试 {total_retries} 次 —— 这部分时间和成本是被掩盖的，报告里要显式看见它")
        lines.append("")

    total_errors = sum(len(r.errors) for r in reports)
    lines.append("  错误")
    if not total_errors:
        lines.append("    没有")
    for report in reports:
        for error in report.errors:
            stage = error.get("stage") or "?"
            lines.append(f"    {report.name[:22]:<22} [{stage}] {str(error.get('message'))[:120]}")
    lines.append("")

    lines.append("=" * 76)
    return "\n".join(lines)


def to_json(
    reports: list[SessionReport],
    price_in: float = DEFAULT_PRICE_IN,
    price_out: float = DEFAULT_PRICE_OUT,
) -> str:
    return json.dumps(
        {
            "sessions": [r.as_dict(price_in, price_out) for r in reports],
            "totals": {
                "sessions": len(reports),
                "turns": sum(r.turns for r in reports),
                "steps": sum(len(r.steps) for r in reports),
                "prompt_tokens": sum(r.prompt_tokens for r in reports),
                "completion_tokens": sum(r.completion_tokens for r in reports),
                "cost_usd": round(sum(r.cost(price_in, price_out) for r in reports), 6),
                "compactions": sum(len(r.compactions) for r in reports),
                "retries": sum(r.retries for r in reports),
                "tool_failures": sum(len(r.tool_failures) for r in reports),
            },
        },
        ensure_ascii=False,
        indent=2,
    )
