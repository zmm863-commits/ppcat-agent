"""The loop: model -> tools -> model, and everything that can stop it.

The loop itself is short on purpose. What it is NOT allowed to do:

  * build its own request   (log.messages() owns that)
  * decide its own tools    (the registry owns that)
  * swallow a provider failure (a failure is an event, then it stops)

Everything the loop touches is injected, so a different platform can substitute
any piece without editing this file.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from .budget import Compactor, estimate_tokens
from .events import (
    ASSISTANT_MESSAGE,
    CHECK,
    COMPACTION,
    EFFECT,
    ERROR,
    LOOP_END,
    TOOL_RESULT,
    USER_MESSAGE,
)
from .log import SessionLog
from .report import DEFAULT_PRICE_IN, DEFAULT_PRICE_OUT
from .provider import (
    Chunk,
    Done,
    Provider,
    ProviderError,
    TextDelta,
    ToolCallComplete,
)
from .skills import SkillRegistry, build_system_prompt
from .tools import EFFECT_EXTERNAL, CancelToken, Tool, ToolRegistry, ToolResult

EventSink = Callable[[str, dict[str, Any]], None]


@dataclass
class CheckSpec:
    """A command the harness runs before accepting the model's "done".

    This is the difference between "the model stopped talking" and "the work is
    verified". Without it, a session ends when the model runs out of things to
    say -- which is exactly when nothing has been checked.
    """

    command: str
    rounds: int = 3
    timeout_s: float = 180.0
    max_output_chars: int = 6000


@dataclass
class CheckOutcome:
    passed: bool
    exit_code: int
    output: str
    timed_out: bool = False


def run_check(spec: CheckSpec, cwd: Path, policy: Any = None) -> CheckOutcome:
    """Run the check command. Never raises; a broken check is a failed check.

    `policy` is optional and exists because `check` is a shell command that does
    not pass through the tool registry. Without this the `--block-dangerous`
    gate covers every tool EXCEPT the one command the harness runs by itself.
    """
    if policy is not None and getattr(policy, "active", False):
        from .hooks import ToolCall

        verdict = policy.check(ToolCall(id="check", name="check", arguments={"command": spec.command}))
        if not verdict.allowed:
            return CheckOutcome(False, 126, f"check 命令被策略拦下：{verdict.reason}")
    try:
        proc = subprocess.run(
            spec.command,
            shell=True,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=spec.timeout_s,
        )
    except subprocess.TimeoutExpired:
        return CheckOutcome(False, 124, f"check timed out after {spec.timeout_s:.0f}s", True)
    except OSError as exc:
        return CheckOutcome(False, 127, f"could not run check: {exc}")
    output = (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr else "")
    output = output.strip() or "(no output)"
    if len(output) > spec.max_output_chars:
        head = spec.max_output_chars // 2
        output = output[:head] + "\n...[check output truncated]...\n" + output[-head:]
    return CheckOutcome(proc.returncode == 0, proc.returncode, output)


def repair_prompt(outcome: CheckOutcome) -> str:
    """The message the model sees after failing its own check.

    It is phrased as an engine report, not as the user speaking: the model must
    fix the work, not argue with the person.
    """
    return (
        "[自动自检未通过 · 由引擎运行，不是用户说的话]\n"
        f"命令退出码 {outcome.exit_code}。输出如下：\n"
        "---\n"
        f"{outcome.output}\n"
        "---\n"
        "请修复后重新提交。只改必要的地方，不要重写整个文件。"
    )
Summarizer = Callable[[list[dict[str, Any]]], Optional[str]]

SUMMARY_SYSTEM = (
    "You compress conversation history for another model that will continue the "
    "work. Keep: the user's goals, decisions already made, concrete facts, file "
    "paths, command results that matter, and open questions. Drop: greetings, "
    "repetition, and your own deliberation. Write compact prose, no headings, "
    "no preamble. Reply with the summary only."
)


@dataclass
class LoopResult:
    text: str
    stop_reason: str
    steps: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    session_id: str = ""
    tool_calls: int = 0
    # Estimated spend for this turn, from the per-step usage in the log and the
    # prices in force. An estimate, not an invoice -- but it is monotonic and it
    # is the number a --max-cost cap is compared against.
    cost_usd: float = 0.0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


def ensure_tool_loader(registry: ToolRegistry) -> None:
    """Register `load_tools` whenever something is dormant.

    The catalog lives inside this tool's own description, not in the system
    prompt: that is exactly where a model looks when deciding what it can do,
    and it keeps the prompt free of a list that would otherwise be copied on
    every request.
    """
    dormant = registry.dormant()
    if not dormant or "load_tools" in registry.names():
        return

    # Short labels, not full descriptions. A long catalog makes the loader cost
    # as much as the tools it replaces -- measured, not assumed
    # (bench/tool_lazy_bench.py).
    catalog = "\n".join(
        f"- `{tool.name}`: {' '.join(tool.description.split())[:28]}" for tool in dormant
    )
    names = [tool.name for tool in dormant]

    def load_tools(names: list[str]) -> str:
        mounted, unknown = registry.mount(names if isinstance(names, list) else [names])
        parts = []
        if mounted:
            parts.append(f"mounted: {', '.join(mounted)}. Available from the next step.")
        if unknown:
            parts.append(f"unknown: {', '.join(unknown)}. Nothing was mounted for these.")
        return "\n".join(parts) or "nothing to do"

    registry.add(
        Tool(
            name="load_tools",
            description=(
                "Load capability tools before using them. Sending a tool's schema "
                "costs tokens on every request, so the tools below are NOT loaded "
                "yet and CANNOT be called until you mount them here.\n\n"
                f"Available to load:\n{catalog}\n\n"
                "Mount what the task needs, then call it on the next step."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": f"Tool names to mount, from: {', '.join(names)}",
                    }
                },
                "required": ["names"],
            },
            fn=load_tools,
            max_output_chars=2000,
        )
    )


def register_skill_tool(registry: ToolRegistry, skills: SkillRegistry) -> None:
    """Expose `load_skill`. The enum of names is what makes it reliable."""
    name, description, parameters = skills.as_tool()

    def load_skill(name: str) -> str:
        # Let the error propagate: the registry turns it into an is_error
        # result, which is visible to the model AND to the log. Returning a
        # string that starts with "ERROR:" would hide the failure from both.
        try:
            return skills.body(name)
        except KeyError as exc:
            raise ValueError(exc.args[0]) from exc

    registry.add(
        Tool(
            name=name,
            description=description,
            parameters=parameters,
            fn=load_skill,
            # A skill body is the one result we do NOT want silently truncated:
            # half a procedure is worse than none.
            max_output_chars=60_000,
        )
    )


def new_session(
    path: Path | str,
    persona: str,
    skills: SkillRegistry | None = None,
    model: str = "unknown",
    extra_prompt: str = "",
) -> SessionLog:
    log = SessionLog.create(
        Path(path), build_system_prompt(persona, skills, extra_prompt), model
    )
    # Durable from the first byte: an interrupted session must still be readable.
    return log


# One durable note per plan-mode run: the policy allow-list is what stops a
# write; this tells the model up front instead of letting it burn a step on a
# call that will come back BLOCKED.
PLAN_GUIDANCE = (
    "[引擎提示 · plan 模式（只读）] 本次运行只允许只读工具：read_file / list_dir / glob / "
    "grep / todo_write，以及 load_tools / load_skill / list_plugins / delegate。"
    "write_file / edit / bash、插件工具与 MCP 工具都会被拒绝。\n"
    "先用只读工具把需要的事实查清楚，然后输出一份可执行的分步计划：每一步写清改哪个文件、"
    "做什么改动、怎么验证。不要声称已经修改或执行过任何东西；用户确认后会切回普通模式执行。"
)


class Agent:
    def __init__(
        self,
        provider: Provider,
        tools: ToolRegistry,
        log: SessionLog,
        max_steps: int = 12,
        token_limit: int = 12_000,
        cancel: CancelToken | None = None,
        compactor: Compactor | None = None,
        on_event: EventSink | None = None,
        summarizer: Summarizer | None = None,
        auto_summarize: bool = True,
        check: CheckSpec | None = None,
        rerun_unknown: bool = False,
        max_cost: float | None = None,
        price_in: float | None = None,
        price_out: float | None = None,
        plan: bool = False,
    ):
        self.provider = provider
        self.tools = tools
        self.log = log
        self.max_steps = max_steps
        self.token_limit = token_limit
        self.cancel = cancel or CancelToken()
        self.check = check
        self._check_count = 0
        self._truncations = 0
        self.on_event = on_event or (lambda kind, data: None)
        # Summarising is on by default because it only ever runs when the
        # budget is already exceeded -- at that point the alternative is
        # dropping history outright. It is not free (one extra model call), so
        # it is switchable for tests and for offline providers.
        self.summarizer: Summarizer | None = (
            summarizer
            if summarizer is not None
            else (self._model_summary if auto_summarize else None)
        )
        self.compactor = compactor or Compactor(summarizer=self.summarizer)
        self._budget_checked = False
        # An unclosed effect window is UNKNOWN state. Re-running it is a decision
        # somebody has to make out loud, so the default is "don't, and say so".
        self.rerun_unknown = rerun_unknown
        # Cost is a stop reason like any other. Because prices are per million
        # tokens and a task is a handful of turns, this is the cheapest guard in
        # the harness -- and the only one that bounds a runaway loop in money.
        self.max_cost = max_cost
        self.price_in = DEFAULT_PRICE_IN if price_in is None else float(price_in)
        self.price_out = DEFAULT_PRICE_OUT if price_out is None else float(price_out)
        self.cost_usd = 0.0
        # How many steps had to fall back to the local estimate because the
        # provider did not report usage. A cost number whose provenance is
        # unknown is worse than no number: it looks authoritative.
        self.estimated_steps = 0
        self.reported_steps = 0
        # Plan mode: the shell installed a read-only allow-list on the policy
        # and the loop adds one engine note so the model knows why writes fail.
        self.plan = bool(plan)
        ensure_tool_loader(self.tools)
        # `delegate` (registered by the shell) calls back into the current
        # agent, so a fresh Agent on a reused registry always rebinds it.
        self.tools.delegate_runner = self._run_delegate
        # Usage of read-only sub-agents this agent spawned. The delegate tool
        # records the child's totals here; the loop folds them into its own
        # counts right after the batch that contained the call.
        self._delegated_prompt = 0
        self._delegated_completion = 0
        self._delegated_tool_calls = 0
        # Two `delegate` calls in one tool batch run on different threads; the
        # counters and cost they add to must not lose an update.
        self._delegate_lock = threading.Lock()

    # -- main entry ---------------------------------------------------------

    def run(self, message: str | None = None) -> LoopResult:
        """One turn. `message=None` resumes from the log instead of adding one."""
        # A new turn starts uncancelled. Without this, one "stop" click in the
        # web shell (which reuses a session's token) cancelled every later turn
        # of that conversation before the first model call.
        self.cancel.reset()
        self._check_budget_once()
        self._delegated_prompt = 0
        self._delegated_completion = 0
        self._delegated_tool_calls = 0
        # Two `delegate` calls in one tool batch run on different threads; the
        # counters and cost they add to must not lose an update.
        self._delegate_lock = threading.Lock()
        command_name: str | None = None
        references: list[str] = []
        if message is not None and message.strip():
            # `.ppcat/commands/<name>.md` prompt templates: /name args expands
            # before the message is recorded, so the log holds what the model
            # saw, plus which command produced it.
            from .commands import expand as expand_command

            message, command_name = expand_command(self._workspace(), message)
            # `@path` references are attached after command expansion (a
            # command body can contain them) and before the message is logged,
            # so the log holds the attached text plus which files went in.
            from .references import expand as expand_references

            message, references = expand_references(self._workspace(), message)
        if message is not None and message.strip():
            data = {"text": message.strip()}
            if command_name:
                data["command"] = command_name
            if references:
                data["references"] = references
            if self.plan:
                data["plan"] = True
            self.log.append(USER_MESSAGE, data, durable=True)
        if self.plan:
            # Durable so replay shows the model was told it is read-only, and
            # the log carries the same note the request did.
            self.log.append(
                USER_MESSAGE, {"text": PLAN_GUIDANCE, "origin": "engine:plan"}, durable=True
            )

        prompt_tokens = 0
        completion_tokens = 0
        tool_call_count = 0
        last_text = ""

        try:
            return self._run_body(message, prompt_tokens, completion_tokens, tool_call_count, last_text)
        except Exception as exc:
            # Every session must end with a terminal event, even a failed one.
            # Otherwise the log has no verdict and tooling reads "none".
            spent_in = sum(
                (e.data.get("usage") or {}).get("prompt_tokens") or 0
                for e in self.log.events
                if e.kind == ASSISTANT_MESSAGE
            )
            spent_out = sum(
                (e.data.get("usage") or {}).get("completion_tokens") or 0
                for e in self.log.events
                if e.kind == ASSISTANT_MESSAGE
            )
            # R17: the step count is reconstructable from the log, so a failed
            # turn must not claim 0 steps -- `ppcat replay` read that literally.
            steps_done = sum(1 for e in self.log.events if e.kind == ASSISTANT_MESSAGE)
            self.log.append(
                LOOP_END,
                {
                    "reason": "error",
                    "steps": steps_done,
                    "prompt_tokens": spent_in,
                    "completion_tokens": spent_out,
                    "cost_usd": round(self.cost_usd, 6),
                    "usage_source": (
                        "estimated" if self.estimated_steps and not self.reported_steps
                        else "mixed" if self.estimated_steps else "provider"
                    ),
                    "error": f"{type(exc).__name__}: {exc}"[:400],
                },
                durable=True,
            )
            raise

    def _run_body(self, message, prompt_tokens, completion_tokens, tool_call_count, last_text):
        # Resume: re-run tool calls that were recorded but never answered.
        pending = self.log.pending_tool_calls()
        if pending:
            self.on_event("resume", {"pending_calls": len(pending)})
            self._execute(pending, record=True)
            dp, dc, dt = self._take_delegated()
            prompt_tokens += dp
            completion_tokens += dc
            tool_call_count += dt

        for step in range(1, self.max_steps + 1):
            # Checked before the next model call, never mid-batch: a tool batch
            # already in flight is finished, so the workspace is never left with
            # half a step's effects on the floor.
            if self.max_cost is not None and self.cost_usd >= self.max_cost:
                self.on_event(
                    "cost_exceeded",
                    {"spent": round(self.cost_usd, 6), "cap": self.max_cost},
                )
                return self._end(
                    last_text, "cost", step - 1, prompt_tokens, completion_tokens,
                    tool_call_count,
                )
            if self.cancel.is_set():
                return self._end(
                    last_text, "cancelled", step - 1, prompt_tokens, completion_tokens,
                    tool_call_count,
                )

            messages, report = self._assemble()
            if report is not None:
                self.log.append(COMPACTION, report.as_event_data())
                self.on_event("compaction", report.as_event_data())

            try:
                text, calls, done = self._stream(messages)
            except ProviderError as exc:
                # A reply cut off by the output cap is a SIZE problem, not a
                # broken session. Killing the turn there throws away everything
                # learned so far; the model can simply write the file in parts.
                if str(exc).startswith("TRUNCATED") and self._truncations < 2:
                    self._truncations += 1
                    guidance = (
                        "[引擎提示 · 上一次回复被输出上限截断，工具参数不完整，已丢弃]\n"
                        "不要一次写一个很大的文件。拆开来写：先 write_file 写一个带结尾标记的"
                        "骨架，再用 edit 逐段补上；单次写入控制在 150 行以内。"
                    )
                    self.log.append(
                        USER_MESSAGE, {"text": guidance, "origin": "engine:budget"}, durable=True
                    )
                    self.on_event("truncated", {"attempt": self._truncations})
                    continue
                raise
            # One pair of numbers, used for BOTH the token total and the cost.
            # Computing cost from `done.usage` while the total falls back to an
            # estimate is how a session ends up claiming 2,753 tokens and $0.0000.
            reported = done.usage.prompt_tokens is not None
            step_prompt = done.usage.prompt_tokens or estimate_tokens(
                messages, self.tools.schema()
            )
            step_completion = done.usage.completion_tokens or estimate_tokens(
                [{"role": "assistant", "content": text}]
            )
            if reported:
                self.reported_steps += 1
            else:
                self.estimated_steps += 1
            prompt_tokens += step_prompt
            completion_tokens += step_completion
            if text:
                last_text = text

            # The intent to call a tool is durable BEFORE the tool runs. That is
            # the whole crash-resume story.
            records = self._unique_ids(
                [{"id": c.id, "name": c.name, "arguments": c.arguments} for c in calls]
            )
            self.log.append(
                ASSISTANT_MESSAGE,
                {
                    "text": text,
                    "tool_calls": records,
                    # Per-step usage: without this the session total is the only
                    # number available, and you cannot tell which step got
                    # expensive -- or validate a token estimator at all.
                    "usage": {
                        "prompt_tokens": done.usage.prompt_tokens,
                        "completion_tokens": done.usage.completion_tokens,
                    },
                },
                durable=bool(records),
            )

            self.cost_usd += (
                step_prompt * self.price_in + step_completion * self.price_out
            ) / 1_000_000

            if not records:
                # The model stopped talking. That is not the same as "done".
                if self.check is None:
                    return self._end(
                        last_text, done.reason, step, prompt_tokens, completion_tokens,
                        tool_call_count,
                    )
                outcome = run_check(
                    self.check, self._workspace(), getattr(self.tools, "policy", None)
                )
                self._check_count += 1
                self.log.append(
                    CHECK,
                    {
                        "round": self._check_count,
                        "command": self.check.command,
                        "exit_code": outcome.exit_code,
                        "passed": outcome.passed,
                        "timed_out": outcome.timed_out,
                        "output": outcome.output,
                    },
                    durable=True,
                )
                self.on_event(
                    "check",
                    {
                        "round": self._check_count,
                        "passed": outcome.passed,
                        "exit_code": outcome.exit_code,
                        "output": outcome.output[:1200],
                    },
                )
                if outcome.passed:
                    return self._end(
                        last_text, "verified", step, prompt_tokens, completion_tokens,
                        tool_call_count,
                    )
                if self._check_count > self.check.rounds:
                    return self._end(
                        last_text, "check_failed", step, prompt_tokens, completion_tokens,
                        tool_call_count,
                    )
                # Hand the failure back as an engine report, not as the user.
                self.log.append(
                    USER_MESSAGE,
                    {"text": repair_prompt(outcome), "origin": "engine:check"},
                    durable=True,
                )
                self.on_event("repair", {"round": self._check_count})
                continue

            tool_call_count += len(records)
            for call in records:
                self.on_event("tool_call", {"name": call["name"], "arguments": call["arguments"]})
            results = self._execute(records, record=True)
            for result in results:
                self.on_event("tool_result", result.as_event_data())
            # A delegate call in this batch may have run a child agent; fold
            # the child's usage into this loop's totals (cost was added to
            # self.cost_usd by the delegate runner already).
            dp, dc, dt = self._take_delegated()
            prompt_tokens += dp
            completion_tokens += dc
            tool_call_count += dt

            if self.cancel.is_set():
                return self._end(
                    last_text, "cancelled", step, prompt_tokens, completion_tokens,
                    tool_call_count,
                )

        # Out of steps with a check configured: run it anyway. "max_steps" alone
        # tells the user nothing about whether the work product is any good --
        # and a run that burned its whole budget deserves a verdict, not a shrug.
        if self.check is not None:
            outcome = run_check(
                self.check, self._workspace(), getattr(self.tools, "policy", None)
            )
            self._check_count += 1
            self.log.append(
                CHECK,
                {
                    "round": self._check_count,
                    "command": self.check.command,
                    "exit_code": outcome.exit_code,
                    "passed": outcome.passed,
                    "timed_out": outcome.timed_out,
                    "output": outcome.output,
                    "after": "max_steps",
                },
                durable=True,
            )
            self.on_event(
                "check",
                {
                    "round": self._check_count,
                    "passed": outcome.passed,
                    "exit_code": outcome.exit_code,
                    "output": outcome.output[:1200],
                },
            )
            return self._end(
                last_text,
                "verified" if outcome.passed else "check_failed",
                self.max_steps,
                prompt_tokens,
                completion_tokens,
                tool_call_count,
            )

        return self._end(
            last_text, "max_steps", self.max_steps, prompt_tokens, completion_tokens,
            tool_call_count,
        )

    # -- internals ----------------------------------------------------------

    def _workspace(self) -> Path:
        """Where the check command runs: the workspace root, not the log dir."""
        path = Path(self.log.path)
        # `.agentkit` is the pre-rename data directory. Only `.ppcat` was
        # recognised, so a session resumed from an old log ran its check in
        # whatever directory the process happened to start in.
        if path.parent.name == "sessions" and path.parent.parent.name in (".ppcat", ".agentkit"):
            return path.parent.parent.parent
        return Path.cwd()

    def _check_budget_once(self) -> None:
        """A budget smaller than the fixed cost is a config error, not a state.

        Without this, every step emits a "still over limit" compaction warning
        and the real cause -- tool schemas alone exceed the budget -- stays
        invisible for the whole session.
        """
        if self._budget_checked:
            return
        self._budget_checked = True
        tools = self.tools.schema()
        if not tools:
            return
        baseline = estimate_tokens([])
        fixed = max(0, estimate_tokens([], tools) - baseline)
        if fixed >= self.token_limit:
            message = (
                f"token_limit={self.token_limit} is smaller than the fixed request cost "
                f"({fixed} tokens for {len(tools)} tool schemas). Compaction cannot "
                f"create room; raise token_limit above ~{fixed + 600} or register fewer tools."
            )
            self.log.append(ERROR, {"stage": "budget", "message": message}, durable=True)
            self.on_event("error", {"stage": "budget", "message": message})

    def _model_summary(self, messages: list[dict[str, Any]]) -> str | None:
        """Compress history with the model. Returns None on any failure.

        Returning None (instead of raising) is the contract the compactor
        depends on: a failed summary degrades to dropping, it never ends the
        turn. A summary is a nicety; the task is not.
        """
        if not messages:
            return None
        text_parts: list[str] = []
        done: Done | None = None
        try:
            for chunk in self.provider.stream(
                [
                    {"role": "system", "content": SUMMARY_SYSTEM},
                    {"role": "user", "content": _transcript(messages)},
                ],
                [],
            ):
                if isinstance(chunk, TextDelta):
                    text_parts.append(chunk.text)
                elif isinstance(chunk, Done):
                    done = chunk
                    break
        except ProviderError as exc:
            self.on_event("summary_failed", {"message": str(exc)})
            return None
        except Exception as exc:  # noqa: BLE001 - never let history compaction kill a turn
            self.on_event("summary_failed", {"message": f"{type(exc).__name__}: {exc}"})
            return None
        if done is None:
            self.on_event("summary_failed", {"message": "summarizer produced no Done"})
            return None
        summary = "".join(text_parts).strip()
        return summary or None

    def _unique_ids(self, calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Guarantee call ids are unique across the whole session.

        Resuming re-runs a provider whose ids may restart from zero, so the
        second turn can hand us `call_1` again. A duplicated id makes a result
        attach to the wrong call -- and `messages()` keys results by id, so the
        request would silently pair a tool result with a different turn. Cheaper
        to rename than to debug.
        """
        seen: set[str] = set()
        for event in self.log.events:
            for call in event.data.get("tool_calls") or []:
                seen.add(str(call.get("id") or ""))
        out: list[dict[str, Any]] = []
        for call in calls:
            raw = str(call.get("id") or "call")
            candidate = raw
            n = 2
            while candidate in seen:
                candidate = f"{raw}-{n}"
                n += 1
            seen.add(candidate)
            out.append({**call, "id": candidate})
        return out

    def _assemble(self):
        """Request = log messages, possibly compacted. There is no second path."""
        messages = self.log.messages()
        if not messages:
            raise RuntimeError(
                "session log has no system prompt; create it with new_session()"
            )
        # Tool schemas are part of every request but compaction cannot touch
        # them. Hand that cost to the compactor explicitly so the report can
        # show how much of the budget the tools alone consumed.
        tools = self.tools.schema()
        fixed = 0
        if tools:
            baseline = estimate_tokens([])
            fixed = max(0, estimate_tokens([], tools) - baseline)
        messages_for_fit, report = self.compactor.fit(
            messages, self.token_limit, fixed_overhead=fixed
        )
        return messages_for_fit, report

    def _stream(
        self, messages: list[dict[str, Any]]
    ) -> tuple[str, list[ToolCallComplete], Done]:
        text_parts: list[str] = []
        calls: list[ToolCallComplete] = []
        done: Done | None = None
        try:
            for chunk in self.provider.stream(messages, self.tools.schema()):
                if isinstance(chunk, TextDelta):
                    text_parts.append(chunk.text)
                    self.on_event("text", {"text": chunk.text})
                elif isinstance(chunk, ToolCallComplete):
                    calls.append(chunk)
                elif isinstance(chunk, Done):
                    if done is not None:
                        raise ProviderError("provider yielded more than one Done")
                    done = chunk
                    break
                else:  # pragma: no cover - guards future chunk types
                    raise ProviderError(f"unknown chunk type: {type(chunk).__name__}")
        except ProviderError as exc:
            self.log.append(ERROR, {"stage": "provider", "message": str(exc)}, durable=True)
            self.on_event("error", {"message": str(exc)})
            raise

        if done is None:
            message = "provider stream ended without a Done chunk"
            self.log.append(ERROR, {"stage": "provider", "message": message}, durable=True)
            self.on_event("error", {"message": message})
            raise ProviderError(message)
        return "".join(text_parts), calls, done

    def _execute(self, calls: Sequence[dict[str, Any]], record: bool) -> list[ToolResult]:
        """Run calls, with the effect ledger deciding what a replay may touch.

        Three cases, and only three:

          * no ledger entry   -> the call never started; open a window and run it
          * `begin` only      -> the process died in the window; the effect may
                                 or may not have happened, so do NOT re-run it
                                 (that is the double-charge case) and tell the
                                 model exactly that
          * `done`            -> it happened and we know the answer; serve the
                                 recorded result without touching the world

        Reads and idempotent writes skip all of this: re-running `ls` or writing
        the same bytes twice is not an event worth a ledger.
        """
        calls = list(calls)
        if not record:
            return self.tools.run(calls, cancel=self.cancel)

        ledger = self.log.effect_states()
        results: list[ToolResult | None] = [None] * len(calls)
        todo: list[dict[str, Any]] = []
        todo_at: list[int] = []
        windows: list[int] = []

        for i, call in enumerate(calls):
            call_id = str(call.get("id") or f"call_{i}")
            name = str(call.get("name") or "?")
            if self.tools.effect_of(name) != EFFECT_EXTERNAL:
                todo.append(call)
                todo_at.append(i)
                continue
            state = ledger.get(call_id) or {}
            phase = str(state.get("phase") or "")
            if phase == "done" and state.get("result"):
                results[i] = ToolResult(
                    call_id=call_id,
                    name=name,
                    content=str((state.get("result") or {}).get("content") or ""),
                    is_error=bool((state.get("result") or {}).get("is_error")),
                    truncated=bool((state.get("result") or {}).get("truncated")),
                    duration_ms=int((state.get("result") or {}).get("duration_ms") or 0),
                    replayed=True,
                )
                self.on_event("effect_replay", {"name": name})
                continue
            if phase == "begin" and not self.rerun_unknown:
                results[i] = ToolResult(
                    call_id=call_id,
                    name=name,
                    is_error=True,
                    effect_unknown=True,
                    # No "ERROR:" prefix -- the result already carries is_error,
                    # and doubling it reads like a stack trace.
                    content=(
                        f"{name} was started by a previous process that died before the "
                        "result landed. Its effect outside the workspace is UNKNOWN, so it "
                        "was not re-run -- repeating an effect that already happened is worse "
                        "than leaving one undone. Check the external state (or ask the user) "
                        "and issue a new call only if it is still needed."
                    ),
                )
                self.on_event("effect_unknown", {"name": name})
                continue
            # Either no entry at all, or an explicit --rerun-unknown decision.
            windows.append(i)
            todo.append(call)
            todo_at.append(i)

        attempts = {i: int((ledger.get(str(calls[i].get("id") or "")) or {}).get("attempt") or 0) + 1
                    for i in windows}
        for i in windows:
            call = calls[i]
            # Durable BEFORE the tool runs. This is the window; it is also the
            # only way a later process can tell "never started" from "started
            # and vanished".
            self.log.append(
                EFFECT,
                {
                    "call_id": str(call.get("id") or f"call_{i}"),
                    "name": str(call.get("name") or "?"),
                    "phase": "begin",
                    "attempt": attempts.get(i, 1),
                },
                durable=True,
            )

        fresh = self.tools.run(todo, cancel=self.cancel) if todo else []
        for at, result in zip(todo_at, fresh):
            results[at] = result

        for i, result in enumerate(results):
            if result is None:
                continue
            call = calls[i]
            if (
                self.tools.effect_of(str(call.get("name") or "")) == EFFECT_EXTERNAL
                and not result.replayed
                # An unknown window stays unknown: writing `done` here would
                # retire the only record that the outside world is still a
                # question -- and a later --rerun-unknown could never fix it.
                and not result.effect_unknown
            ):
                # Close the window with the answer in it: a resume can then serve
                # the result without executing anything.
                self.log.append(
                    EFFECT,
                    {
                        "call_id": result.call_id,
                        "name": result.name,
                        "phase": "done",
                        "attempt": attempts.get(i, 1),
                        "result": result.as_event_data(),
                    },
                    durable=True,
                )
            # Durable: a landed result must never be re-run after a crash.
            self.log.append(TOOL_RESULT, result.as_event_data(), durable=True)
        return [r for r in results if r is not None]

    def _run_delegate(self, prompt: str) -> str:
        """Bound by Agent.__init__ onto the tool registry as delegate_runner."""
        from .delegate import run_delegate

        return run_delegate(self, prompt)

    def _record_delegated(
        self, prompt_tokens: int, completion_tokens: int, tool_calls: int, cost_usd: float
    ) -> None:
        """Add a sub-agent's spend. Called by delegate.run_delegate (from the
        tool's worker thread, possibly two at once), so it takes the lock."""
        with self._delegate_lock:
            self._delegated_prompt += int(prompt_tokens or 0)
            self._delegated_completion += int(completion_tokens or 0)
            self._delegated_tool_calls += int(tool_calls or 0)
            self.cost_usd += float(cost_usd or 0.0)

    def _take_delegated(self) -> tuple[int, int, int]:
        values = (
            self._delegated_prompt,
            self._delegated_completion,
            self._delegated_tool_calls,
        )
        self._delegated_prompt = 0
        self._delegated_completion = 0
        self._delegated_tool_calls = 0
        # Two `delegate` calls in one tool batch run on different threads; the
        # counters and cost they add to must not lose an update.
        self._delegate_lock = threading.Lock()
        return values

    def _end(
        self,
        text: str,
        reason: str,
        steps: int,
        prompt_tokens: int,
        completion_tokens: int,
        tool_calls: int,
    ) -> LoopResult:
        self.log.append(
            LOOP_END,
            {
                "reason": reason,
                "steps": steps,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "cost_usd": round(self.cost_usd, 6),
                # "estimated" means: the dollars are the local estimate, not the
                # provider's own count. Anyone quoting this number needs to know.
                "usage_source": (
                    "estimated" if self.estimated_steps and not self.reported_steps
                    else "mixed" if self.estimated_steps else "provider"
                ),
                "estimated_steps": self.estimated_steps,
                "reported_steps": self.reported_steps,
            },
            durable=True,
        )
        result = LoopResult(
            text=text,
            stop_reason=reason,
            steps=steps,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            session_id=str(self.log.path),
            tool_calls=tool_calls,
            cost_usd=round(self.cost_usd, 6),
        )
        self.on_event("loop_end", {"reason": reason, "steps": steps})
        return result


def _transcript(messages: list[dict[str, Any]], per_message: int = 2000) -> str:
    """Render history for the summarizer. Plain text, no JSON, no tool schema."""
    lines: list[str] = []
    for message in messages:
        role = str(message.get("role") or "?")
        body = message.get("content")
        text = "" if body is None else str(body)
        if len(text) > per_message:
            text = text[:per_message] + f"...[+{len(text) - per_message} chars]"
        parts = [f"[{role}] {text}"]
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            parts.append(f"  -> {fn.get('name')}({fn.get('arguments')})")
        lines.append("\n".join(parts))
    return "\n\n".join(lines)
