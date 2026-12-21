"""Tools: schema, dispatch, result capping.

Three separations that are worth getting right on day one:

1. The schema (`Tool.schema()`) is model-facing text; the function is code.
   Never derive one from the other by introspection at call time -- a
   parameter rename would silently change the prompt.
2. Results are capped. A tool that returns 2 MB does not "work"; it destroys
   the context window and the session dies two turns later, far from the cause.
3. A failing tool produces a RESULT, not an exception. The loop must always be
   able to tell the model "that failed, here is why" and continue.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import io
import json
import os
import subprocess
import traceback
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

DEFAULT_MAX_OUTPUT = 6000
DEFAULT_TIMEOUT_S = 30.0

# --- effect classes --------------------------------------------------------
#
# Resuming a crashed session re-runs tool calls whose result never landed. That
# is correct for a read, harmless for a write with identical arguments, and
# wrong for anything that already reached the outside world: a retried POST is a
# second order, not a repair. Every tool therefore declares one of these.
#
#   none        pure read -- re-running is always safe
#   idempotent  same arguments produce the same state -- safe to re-run
#   external    re-running is NOT safe: either the effect already left this
#               process (a POST, a deploy), or the write is local but not
#               idempotent (an append-style note that becomes note-2.md the
#               second time). A replay must come from the ledger, and an
#               unclosed window must never be re-run silently.
#
# The third class is named `external` for the common case, but the rule it
# encodes is "I cannot promise a second run is harmless" -- which is what the
# resume path actually needs to know.
EFFECT_NONE = "none"
EFFECT_IDEMPOTENT = "idempotent"
EFFECT_EXTERNAL = "external"
EFFECT_CLASSES = (EFFECT_NONE, EFFECT_IDEMPOTENT, EFFECT_EXTERNAL)


def validate_arguments(schema: Any, arguments: Any, path: str = "arguments") -> str | None:
    """Check `arguments` against the subset of JSON Schema tool schemas use.

    Returns an error sentence, or None when the call looks valid. This is the
    cheap half of "checked inputs": a missing required field or a string where
    an integer was asked for is the most common model mistake, and running the
    tool anyway produces a traceback that teaches the model nothing. Checking
    first turns it into "argument 'limit' must be an integer" -- and for a
    write tool, means the write never happened.

    Deliberately a subset: `required`, `type`, `enum`, `items`, nested
    `properties`, plus `additionalProperties: false` when a schema sets it.
    Unknown keywords are ignored. This is validation for the model's benefit,
    not a conformance suite for JSON Schema.
    """
    if not isinstance(schema, dict):
        return None

    def type_of(value: Any) -> str:
        if value is None:
            return "null"
        if isinstance(value, bool):
            return "boolean"
        if isinstance(value, int):
            return "integer"
        if isinstance(value, float):
            return "number"
        if isinstance(value, str):
            return "string"
        if isinstance(value, list):
            return "array"
        if isinstance(value, dict):
            return "object"
        return type(value).__name__

    expected = schema.get("type")
    if isinstance(expected, str):
        actual = type_of(arguments)
        ok = (
            actual == expected
            or (expected == "number" and actual == "integer")
            or (expected == "null" and arguments is None)
        )
        if not ok:
            return f"{path} must be a {expected}, got {actual} ({arguments!r:.60})"

    if "enum" in schema:
        choices = schema.get("enum") or []
        # Compare JSON encodings: Python's True == 1 would let a boolean through
        # an enum of [1], and this is exactly the kind of argument confusion the
        # check exists to catch.
        import json as _json

        encoded = _json.dumps(arguments, ensure_ascii=False, sort_keys=True, default=str)
        allowed = {_json.dumps(choice, ensure_ascii=False, sort_keys=True, default=str) for choice in choices}
        if encoded not in allowed:
            return f"{path} must be one of {choices!r}, got {arguments!r:.60}"

    if isinstance(arguments, dict):
        for name in schema.get("required") or []:
            if name not in arguments:
                return f"{path} is missing required argument {name!r}"
        properties = schema.get("properties")
        if isinstance(properties, dict):
            if schema.get("additionalProperties") is False:
                extra = sorted(set(arguments) - set(properties))
                if extra:
                    return f"{path} has unexpected argument(s) {extra}"
            for name, sub in properties.items():
                if name in arguments:
                    problem = validate_arguments(sub, arguments[name], f"{path}.{name}")
                    if problem:
                        return problem
    if isinstance(arguments, list):
        items = schema.get("items")
        if isinstance(items, dict):
            for index, value in enumerate(arguments):
                problem = validate_arguments(items, value, f"{path}[{index}]")
                if problem:
                    return problem
    return None


def truncate(text: str, limit: int) -> tuple[str, bool]:
    """Head/tail keep, middle dropped. The result never exceeds `limit`.

    The marker length is subtracted first: a cap that the marker itself breaks
    is not a cap, and you find that out at the worst possible moment -- when the
    context is already full.
    """
    if limit <= 0 or len(text) <= limit:
        return text, False
    # If the marker alone would exceed the cap there is no room for a marker:
    # hard-cut and say so. Returning 48 chars for limit=10 breaks the contract
    # callers rely on, and the failure is invisible until the context is full.
    minimal_marker = "\n\n...[elided]...\n\n"
    if limit <= len(minimal_marker):
        return text[:limit], True
    removed = len(text)  # provisional; recomputed once the marker size is known
    marker = ""
    for _ in range(3):  # converges in one pass; the loop is for the digit count
        budget = max(0, limit - len(marker))
        head = int(budget * 0.65)
        tail = budget - head
        removed = len(text) - head - tail
        new_marker = f"\n\n...[{removed} chars elided by tool-output cap]...\n\n"
        if len(new_marker) == len(marker):
            marker = new_marker
            break
        marker = new_marker
    budget = max(0, limit - len(marker))
    head = int(budget * 0.65)
    tail = budget - head
    result = text[:head] + marker + (text[-tail:] if tail else "")
    if len(result) > limit:
        # The marker did not fit either: the cap wins, always.
        return text[:limit], True
    return result, True


@dataclass
class ToolResult:
    call_id: str
    name: str
    content: str
    is_error: bool = False
    truncated: bool = False
    duration_ms: int = 0
    # True when the content came from the effect ledger instead of a fresh
    # execution (crash-resume). The model sees the same text; the difference is
    # that the outside world was not touched a second time.
    replayed: bool = False
    # Set when the effect window was entered but never closed: the tool may or
    # may not have run. Nothing was re-executed; the model is told so instead of
    # being handed a comforting lie.
    effect_unknown: bool = False

    def as_event_data(self) -> dict[str, Any]:
        data = {
            "call_id": self.call_id,
            "name": self.name,
            "content": self.content,
            "is_error": self.is_error,
            "truncated": self.truncated,
            "duration_ms": self.duration_ms,
        }
        if self.replayed:
            data["replayed"] = True
        if self.effect_unknown:
            data["effect_unknown"] = True
        return data


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    fn: Callable[..., Any]
    max_output_chars: int = DEFAULT_MAX_OUTPUT
    timeout_s: float = DEFAULT_TIMEOUT_S
    # A dormant tool costs nothing until it is mounted. The model cannot call
    # it, and its schema is not sent -- but its one-line summary is, inside the
    # loader tool's description.
    mounted: bool = True
    # Who registered it ("kernel" or a plugin name). Only used to make a
    # name-collision message actionable -- otherwise the author has to grep
    # every installed plugin to find out who took the name.
    owner: str = ""
    # How a re-run after a crash is allowed to behave. See EFFECT_* above. The
    # default is the safe-by-accident one: a plugin author who thinks about
    # nothing gets "none", which is why the kernel's own bash tool is marked
    # explicitly rather than inheriting it.
    effect: str = EFFECT_NONE
    # Argument names that hold workspace-relative file paths this tool will
    # modify, e.g. ("path",) for write_file/edit. Only declared paths are
    # snapshotted before the call -- the checkpoint layer must not guess.
    writes: tuple[str, ...] = ()

    def effect_class(self) -> str:
        return self.effect if self.effect in EFFECT_CLASSES else EFFECT_NONE

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


# Names the kernel itself owns. A plugin must never take one of these: it would
# shadow a capability the model (and the approval gate) assumes is the real one.
# Today a plugin that tries is usually stopped by the duplicate check, but only
# because the kernel happens to register first -- that is an accident of load
# order, not a policy. This makes it a policy.
# Every tool the kernel registers itself reserves its name. The five built-ins
# were listed and the four meta tools (load_tools, load_skill, make_plugin,
# list_plugins) were not, so "kernel names are reserved" was only two thirds
# true -- a plugin could shadow the loader that mounts it.
RESERVED_CORE_NAMES = frozenset(
    {
        "bash",
        "read_file",
        "write_file",
        "edit",
        "list_dir",
        "glob",
        "grep",
        "todo_write",
        "load_tools",
        "load_skill",
        "delegate",
        "make_plugin",
        "list_plugins",
    }
)


class ToolRegistry:
    """Tools, some always available, some dormant until the model asks.

    Why this exists: every tool schema is sent on EVERY request, and the
    provider adds a function-calling frame per tool on top of the JSON text.
    Six tools measured 601 tokens of fixed cost -- 85% of a 700-token budget,
    before the model has read the question. Mounting tools on demand moves that
    cost from "always" to "only when the task needs them", the same trade the
    skill catalog makes for prose.
    """

    def __init__(self, max_parallel: int = 4, policy=None):
        self._tools: dict[str, Tool] = {}
        self.max_parallel = max_parallel
        self.policy = policy          # hooks.Policy | None
        self.before_hooks = []        # plugin hooks: fn(ToolCall) -> Verdict|str|None
        self.after_hooks = []         # plugin hooks: fn(ToolResult) -> ToolResult|None
        self.on_block = None          # callable(call, verdict) for the event stream
        # Workspace root (set by default_tools) and where snapshots for this
        # session go (set by the shell when checkpoints are on). Both must be
        # present for a write_file/edit to be snapshotted.
        self.root: Path | None = None
        self.checkpoint_dir: Path | None = None
        self._checkpoint_store = None

    # Every provider requires this shape for a function name, and the web UI
    # renders it: an unvalidated name is both a protocol error and an XSS vector.
    _NAME_RE = __import__("re").compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")

    def add(self, tool: Tool) -> Tool:
        if not self._NAME_RE.match(str(tool.name or "")):
            raise ValueError(
                f"bad tool name {tool.name!r}: letters, digits, underscore and dash only, "
                f"starting with a letter, at most 64 characters"
            )
        if tool.name in self._tools:
            owner = getattr(self._tools[tool.name], "owner", "")
            hint = f" (already provided by {owner!r})" if owner else ""
            raise ValueError(
                f"duplicate tool name: {tool.name}{hint}. Names are global across "
                f"plugins; prefix yours with the plugin name, e.g. "
                f"'myplugin_{tool.name}'."
            )
        self._tools[tool.name] = tool
        return tool

    # -- dormancy -----------------------------------------------------------

    def dormant(self) -> list[Tool]:
        return [self._tools[name] for name in sorted(self._tools) if not self._tools[name].mounted]

    def mount(self, names: list[str]) -> tuple[list[str], list[str]]:
        """Mount by name. Returns (mounted_now, unknown_names)."""
        mounted: list[str] = []
        unknown: list[str] = []
        for raw in names:
            key = "-".join(str(raw).strip().lower().split())
            tool = self._tools.get(key)
            if tool is None:
                unknown.append(str(raw))
                continue
            if not tool.mounted:
                tool.mounted = True
                mounted.append(tool.name)
        return mounted, unknown

    def mark_dormant(self, names: list[str] | None = None) -> None:
        """Make tools dormant. `None` = everything currently registered."""
        targets = self._tools.values() if names is None else (
            self._tools[n] for n in names if n in self._tools
        )
        for tool in targets:
            tool.mounted = False

    def mount_all(self) -> None:
        for tool in self._tools.values():
            tool.mounted = True

    def tool(
        self,
        name: str,
        description: str,
        parameters: dict[str, Any],
        max_output_chars: int = DEFAULT_MAX_OUTPUT,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        effect: str = EFFECT_NONE,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def register(fn: Callable[..., Any]) -> Callable[..., Any]:
            self.add(
                Tool(
                    name=name,
                    description=description,
                    parameters=parameters,
                    fn=fn,
                    max_output_chars=max_output_chars,
                    timeout_s=timeout_s,
                    effect=effect,
                )
            )
            return fn

        return register

    def get(self, name: str) -> "Tool | None":
        """The tool behind a name, mounted or not. Callers that only need the
        schema use `schema()`; `ppcat tools` needs the effect class and the
        one-line description, which live on the Tool itself."""
        return self._tools.get(str(name or ""))

    def effect_of(self, name: str) -> str:
        """Effect class of a registered tool. Unknown names are treated as
        external: a tool that is not registered cannot be vouched for."""
        tool = self._tools.get(str(name or ""))
        return tool.effect_class() if tool is not None else EFFECT_EXTERNAL

    def names(self) -> list[str]:
        """Every registered name, mounted or not."""
        return sorted(self._tools)

    def mounted_names(self) -> list[str]:
        return sorted(name for name, tool in self._tools.items() if tool.mounted)

    def schema(self) -> list[dict[str, Any]]:
        """Mounted tools only -- this is what goes on the wire."""
        return [self._tools[name].schema() for name in self.mounted_names()]

    def run(
        self,
        calls: list[dict[str, Any]],
        cancel: "CancelToken | None" = None,
    ) -> list[ToolResult]:
        """Execute calls; never raises. Order of results matches order of calls."""
        results: list[ToolResult | None] = [None] * len(calls)
        runnable: list[int] = []
        for i, call in enumerate(calls):
            if cancel is not None and cancel.is_set():
                results[i] = ToolResult(
                    call_id=str(call.get("id") or f"call_{i}"),
                    name=str(call.get("name") or "?"),
                    content="cancelled before execution",
                    is_error=True,
                )
            else:
                runnable.append(i)

        # Approval happens HERE, on the calling thread, before anything is
        # submitted. It used to happen inside the worker, where the interactive
        # `[y/N]` prompt raced the per-tool timeout: the caller recorded "timed
        # out" while the worker was still waiting on input, and pressing y then
        # ran the tool anyway. A reported failure that still executed is the
        # worst of both answers.
        approved: dict[int, dict[str, Any]] = {}
        for i in list(runnable):
            blocked, prepared = self._precheck(calls[i])
            if blocked is not None:
                results[i] = blocked
                runnable.remove(i)
            else:
                approved[i] = prepared

        if runnable:
            # No `with` block: its __exit__ calls shutdown(wait=True), which
            # blocks until every worker returns -- making the per-tool timeout
            # meaningless for a tool that never returns.
            pool = ThreadPoolExecutor(max_workers=min(self.max_parallel, len(runnable)))
            try:
                futures = {
                    i: pool.submit(self._run_one, approved.get(i, calls[i]), True)
                    for i in runnable
                }
                for i, future in futures.items():
                    call = calls[i]
                    tool = self._tools.get(str(call.get("name") or ""))
                    limit = getattr(tool, "timeout_s", None) if tool else None
                    try:
                        results[i] = future.result(timeout=limit)
                    except FuturesTimeout:
                        # The thread is abandoned, not killed: Python cannot
                        # interrupt a running callable. Say so, don't hide it.
                        results[i] = ToolResult(
                            call_id=str(call.get("id") or f"call_{i}"),
                            name=str(call.get("name") or "?"),
                            content=(
                                f"ERROR: tool {call.get('name')!r} timed out after {limit}s. "
                                f"The call was abandoned and may still be running in the "
                                f"background; reduce the work per call."
                            ),
                            is_error=True,
                        )
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

        return [r for r in results if r is not None]

    def _precheck(self, call: dict[str, Any]) -> tuple["ToolResult | None", dict[str, Any]]:
        """Policy + before-hooks for one call, on the caller's thread.

        Returns (blocked_result, arguments_to_use). The approval prompt lives in
        here; it must not run inside the worker that the per-tool timeout owns.
        """
        if not ((self.policy is not None and self.policy.active) or self.before_hooks):
            return None, call
        from .hooks import ToolCall

        call_id = str(call.get("id") or "call_0")
        name = str(call.get("name") or "")
        arguments = call.get("arguments") or {}
        verdict = self._judge(ToolCall(id=call_id, name=name, arguments=arguments))
        if not verdict.allowed:
            if self.on_block is not None:
                try:
                    self.on_block({"name": name, "arguments": arguments,
                                   "reason": verdict.reason,
                                   "needs_approval": verdict.needs_approval})
                except Exception:  # noqa: BLE001 - a hook must not break the run
                    pass
            return (
                ToolResult(
                    call_id=call_id,
                    name=name or "?",
                    content=f"BLOCKED: {verdict.reason}",
                    is_error=True,
                ),
                call,
            )
        if verdict.rewrite is not None:
            return None, dict(call, arguments=verdict.rewrite)
        return None, call

    def _judge(self, call) -> "Verdict":
        from .hooks import Verdict

        if self.policy is not None and self.policy.active:
            verdict = self.policy.check(call)
            if not verdict.allowed:
                return verdict
        for hook in self.before_hooks:
            try:
                outcome = hook(call)
            except Exception as exc:  # noqa: BLE001
                # Fail CLOSED. before-hooks are the documented seam for stopping
                # a call, so a hook that raises must not become "allowed" --
                # a broken safety hook that waves everything through is worse
                # than no hook at all, because the user believes it is installed.
                return Verdict.deny(
                    f"before hook 抛异常（{type(exc).__name__}: {exc}），已按拒绝处理。"
                    "请修好或移除这个 hook。"
                )
            if outcome is None:
                continue
            if isinstance(outcome, Verdict) and not outcome.allowed:
                return outcome
            if isinstance(outcome, str) and outcome:
                return Verdict.deny(outcome)
        return Verdict.allow()

    def _apply_after(self, result: "ToolResult") -> "ToolResult":
        for hook in self.after_hooks:
            try:
                updated = hook(result)
            except Exception:  # noqa: BLE001
                continue
            if updated is not None:
                result = updated
        return result

    def _snapshot_before(self, tool: Tool, arguments: dict[str, Any], call_id: str) -> None:
        """Copy each declared write target before the tool changes it.

        A failed snapshot never blocks the write -- the user asked for the
        change -- but it is reported on stderr so a skipped backup cannot turn
        into a silent "restore does nothing".
        """
        if not self.checkpoint_dir or self.root is None or not tool.writes:
            return
        from .checkpoint import CheckpointStore

        if self._checkpoint_store is None:
            self._checkpoint_store = CheckpointStore(self.root, self.checkpoint_dir)
        store = self._checkpoint_store
        for key in tool.writes:
            raw = arguments.get(key)
            if not isinstance(raw, str) or not raw:
                continue
            try:
                target = _resolve_inside(self.root, raw)
            except (PermissionError, ValueError, OSError):
                continue                 # the tool itself will report the bad path
            try:
                store.backup(target, call_id=call_id)
            except Exception as exc:     # noqa: BLE001 - backup must not break the run
                import sys as _sys

                print(f"[checkpoint] 未能备份 {raw}: {type(exc).__name__}: {exc}", file=_sys.stderr)

    def _run_one(self, call: dict[str, Any], judged: bool = False) -> ToolResult:
        import time

        started = time.monotonic()
        call_id = str(call.get("id") or "call_0")
        name = str(call.get("name") or "")
        arguments = call.get("arguments") or {}
        if not judged and ((self.policy is not None and self.policy.active) or self.before_hooks):
            from .hooks import ToolCall, Verdict

            verdict = self._judge(ToolCall(id=call_id, name=name, arguments=arguments))
            if not verdict.allowed:
                if self.on_block is not None:
                    try:
                        self.on_block({"name": name, "arguments": arguments,
                                       "reason": verdict.reason,
                                       "needs_approval": verdict.needs_approval})
                    except Exception:  # noqa: BLE001 - a hook must not break the run
                        pass
                return ToolResult(
                    call_id=call_id,
                    name=name or "?",
                    content=f"BLOCKED: {verdict.reason}",
                    is_error=True,
                )
            if verdict.rewrite is not None:
                arguments = verdict.rewrite

        tool = self._tools.get(name)
        if tool is None:
            return ToolResult(
                call_id=call_id,
                name=name or "?",
                content=f"ERROR: no such tool {name!r}. Available: {', '.join(self.names())}",
                is_error=True,
            )
        if tool is not None and not tool.mounted:
            return ToolResult(
                call_id=call_id,
                name=name,
                content=(
                    f"ERROR: tool {name!r} is registered but not mounted. Its schema is not "
                    f"loaded, so it cannot run. Call load_tools with its name first."
                ),
                is_error=True,
            )
        if not isinstance(arguments, dict):
            return ToolResult(
                call_id=call_id,
                name=name,
                content=f"ERROR: arguments must be an object, got {type(arguments).__name__}",
                is_error=True,
            )
        # Validate before calling: a bad argument must not reach the tool. The
        # error names the field and echoes the schema so the next attempt can be
        # right; and for a write tool it means nothing was written by accident.
        problem = validate_arguments(tool.parameters, arguments)
        if problem:
            return ToolResult(
                call_id=call_id,
                name=name,
                content=(
                    f"ERROR: invalid arguments for {name}: {problem}\n"
                    f"expected schema: {json.dumps(tool.parameters, ensure_ascii=False)}"
                ),
                is_error=True,
            )
        self._snapshot_before(tool, arguments, call_id)
        try:
            value = tool.fn(**arguments)
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
            is_error = False
        except TypeError as exc:
            # Bad arguments from the model are the most common failure; report
            # the schema back so the next attempt can succeed.
            text = (
                f"ERROR: bad arguments for {name}: {exc}\n"
                f"expected schema: {json.dumps(tool.parameters, ensure_ascii=False)}"
            )
            is_error = True
        except Exception as exc:  # noqa: BLE001 - a tool must never kill the loop
            text = f"ERROR: {type(exc).__name__}: {exc}\n{traceback.format_exc(limit=3)}"
            is_error = True

        text, truncated = truncate(text, tool.max_output_chars)
        result = ToolResult(
            call_id=call_id,
            name=name,
            content=text,
            is_error=is_error,
            truncated=truncated,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        return self._apply_after(result)


# --- the built-in tool set -------------------------------------------------


class CancelToken:
    """Shared cancellation flag. Set from a signal handler, read by the loop.

    Cancellation is per-turn, not per-session. A token that can only be set is a
    token that ends the session: the web shell keeps one token per session, so a
    single "stop" click used to make every later turn return `cancelled` before
    the model was even called -- while the page still said the session could be
    resumed. `reset()` is what makes "one turn was cancelled" different from
    "this conversation is over".
    """

    def __init__(self) -> None:
        self._flag = False
        self.reason = ""

    def set(self, reason: str = "user") -> None:
        self._flag = True
        self.reason = reason

    def is_set(self) -> bool:
        return self._flag

    def reset(self) -> None:
        """Clear the flag for a new turn. Never call this to hide a real signal:
        the loop's own Ctrl-C handler sets it again on the next interrupt."""
        self._flag = False
        self.reason = ""


def _resolve_inside(root: Path, raw: str) -> Path:
    candidate = (root / raw).resolve() if not os.path.isabs(raw) else Path(raw).resolve()
    root = root.resolve()
    if candidate != root and root not in candidate.parents:
        raise PermissionError(f"path escapes workspace: {raw}")
    return candidate


def default_tools(
    root: Path | str = ".",
    lazy: bool = False,
    core: tuple[str, ...] = (),
) -> ToolRegistry:
    """bash + read/write/list, confined to `root`. Deliberately small.

    `lazy=True` registers everything as dormant except `core` and the loader, so
    a request only pays for the schemas the model actually mounted. `core=()`
    means nothing is available until the model calls `load_tools`, which is the
    cheapest possible request shape.
    """
    root = Path(root).resolve()
    registry = ToolRegistry()
    registry.root = root

    registry.add(
        Tool(
            name="bash",
            description=(
                "Run a shell command in the workspace. Non-interactive, output capped. "
                "Use it for inspection and for running tests."
            ),
            parameters={
                "type": "object",
                "properties": {"command": {"type": "string", "description": "Shell command"}},
                "required": ["command"],
            },
            fn=lambda command: _bash(root, command),
            timeout_s=60.0,
            max_output_chars=6000,
            # A shell command can POST, push, send, deploy. We cannot tell an
            # `ls` from a `curl -X POST`, so the tool is classified by what it
            # CAN do, not by what it usually does.
            effect=EFFECT_EXTERNAL,
        )
    )

    registry.add(
        Tool(
            name="read_file",
            description="Read a UTF-8 text file. Returns at most `limit` lines.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "offset": {"type": "integer", "description": "1-based first line"},
                    "limit": {"type": "integer", "description": "Max lines (default 200)"},
                },
                "required": ["path"],
            },
            fn=lambda path, offset=1, limit=200: _read(root, path, offset, limit),
        )
    )

    registry.add(
        Tool(
            name="write_file",
            description="Create or overwrite a UTF-8 text file.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
            fn=lambda path, content: _write(root, path, content),
            effect=EFFECT_IDEMPOTENT,
            writes=("path",),
        )
    )

    registry.add(
        Tool(
            name="edit",
            description=(
                "Replace an exact string in an existing file. Use this to fix or "
                "extend a file you already wrote instead of rewriting the whole "
                "thing. old_string must be unique unless replace_all is true."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_string": {"type": "string", "description": "Exact text to find"},
                    "new_string": {"type": "string", "description": "Replacement text"},
                    "replace_all": {"type": "boolean", "description": "Replace every occurrence"},
                },
                "required": ["path", "old_string", "new_string"],
            },
            fn=lambda path, old_string, new_string, replace_all=False: _edit(
                root, path, old_string, new_string, replace_all
            ),
            effect=EFFECT_IDEMPOTENT,
            writes=("path",),
        )
    )

    registry.add(
        Tool(
            name="list_dir",
            description="List a directory inside the workspace.",
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
            fn=lambda path=".": _list(root, path),
        )
    )

    # grep/glob are built in rather than left to `bash` on purpose: a coding
    # agent on Windows cmd has no grep, and a shell pipeline gets shell quoting
    # wrong on paths with spaces. Both are read-only.
    registry.add(
        Tool(
            name="glob",
            description=(
                "Find files by path pattern, e.g. '**/*.py' or 'docs/*.md'. Returns paths "
                "relative to the workspace root, sorted. Use this instead of guessing file "
                "names; use grep to search contents. Skips hidden directories."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "glob pattern, ** allowed, relative to path"},
                    "path": {"type": "string", "description": "directory to search under, default workspace root"},
                },
                "required": ["pattern"],
            },
            fn=lambda pattern, path=".": _glob(root, pattern, path),
        )
    )

    registry.add(
        Tool(
            name="grep",
            description=(
                "Search file contents with a regular expression. Returns matching lines as "
                "'path:line: text' with optional context; skips binary files and hidden/"
                "dependency directories (.git, node_modules, __pycache__, .ppcat)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Python regular expression"},
                    "path": {"type": "string", "description": "file or directory under the workspace, default '.'"},
                    "include": {"type": "string", "description": "only files whose name/path matches this glob, e.g. '*.py'"},
                    "ignore_case": {"type": "boolean", "description": "case-insensitive match"},
                    "context": {"type": "integer", "description": "lines of context before/after each match (0-5, default 0)"},
                    "max_results": {"type": "integer", "description": "stop after N matching lines (default 60, max 200)"},
                },
                "required": ["pattern"],
            },
            fn=lambda pattern, path=".", include="", ignore_case=False, context=0, max_results=60: _grep(
                root, pattern, path, include, ignore_case, context, max_results
            ),
        )
    )

    registry.add(
        Tool(
            name="todo_write",
            description=(
                "Replace the task's todo list with the given items. Use for multi-step work: "
                "keep exactly one item in_progress, mark items completed as you finish them, "
                "and resend the full list on each update. The list is shown back to you so "
                "you can see progress; it is part of the session transcript."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "content": {"type": "string", "description": "what to do, short"},
                                "status": {
                                    "type": "string",
                                    "enum": ["pending", "in_progress", "completed"],
                                },
                            },
                            "required": ["content", "status"],
                        },
                    }
                },
                "required": ["items"],
            },
            fn=lambda items: _todo_write(items),
        )
    )
    if lazy:
        for name in registry.names():
            registry._tools[name].mounted = name in core
    return registry


def _bash(root: Path, command: str) -> str:
    # shell=True resolves to cmd.exe on Windows, where the Unix tooling most
    # prompts assume does not exist. plat.run_shell picks the interpreter
    # explicitly and normalises decoding.
    from .plat import run_shell

    return run_shell(command, root, timeout=60.0)


# One line of a log or a minified bundle can be tens of megabytes. Reading it
# is unavoidable, putting all of it in the transcript is not.
MAX_LINE_CHARS = 2000


def _bounded_lines(target: Path, max_chars: int = MAX_LINE_CHARS):
    """Yield (text, truncated, byte_size) per line, reading bounded chunks.

    `readline(size)` is the important part: it caps what one call pulls into
    memory, so a single 64 MiB line costs a few KiB instead of 64 MiB. The rest
    of an over-long line is still consumed -- the count of lines must stay
    honest -- but it is thrown away instead of kept.
    """
    limit = max(1024, max_chars * 4)   # room for multi-byte characters
    with target.open("rb") as handle:
        while True:
            chunk = handle.readline(limit)
            if not chunk:
                return
            truncated = False
            size = len(chunk)
            if not chunk.endswith(b"\n") and len(chunk) >= limit:
                truncated = True
                while True:
                    more = handle.readline(limit)
                    if not more:
                        break
                    size += len(more)
                    if more.endswith(b"\n"):
                        break
            yield chunk.decode("utf-8", errors="replace").rstrip("\r\n"), truncated, size


def _read(root: Path, path: str, offset: int = 1, limit: int = 200) -> str:
    """Read a window of lines by streaming.

    `read_text().splitlines()` allocated the WHOLE file before slicing five
    lines out of it: a 64 MiB file cost 192 MiB of peak memory, which on a
    phone or a Pi is an OOM from one `cat big.log`.
    """
    target = _resolve_inside(root, path)
    if not target.is_file():
        # Raising, not returning "ERROR: ...": a returned string came back as
        # is_error=False, so the log and the report recorded a failure as a
        # success. Exceptions are what the registry already maps to errors.
        raise FileNotFoundError(f"not a file: {path}")
    start = max(0, int(offset) - 1)
    want = max(1, int(limit))
    window: list[str] = []
    total = 0
    for index, (line, truncated, size) in enumerate(_bounded_lines(target)):
        total = index + 1
        if index < start or len(window) >= want:
            continue
        if len(line) > MAX_LINE_CHARS:
            line, truncated, size = line[:MAX_LINE_CHARS], True, size
        if truncated:
            line = f"{line}…[line is {size} bytes]"
        window.append(line)
    numbered = "\n".join(f"{start + i + 1:>5} {line}" for i, line in enumerate(window))
    shown = start + len(window)
    return f"{numbered}\n\n[{shown}/{total} lines shown]" if numbered else "(empty file)"


def _write(root: Path, path: str, content: str) -> str:
    target = _resolve_inside(root, path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"wrote {len(content)} chars to {target.relative_to(root)}"


def _edit(root: Path, path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
    """Exact-string edit.

    Ambiguity is an error, not a guess: silently editing the wrong occurrence is
    the worst failure mode for an agent that cannot see the file. The error
    message tells it how to disambiguate, which is what turns a failed edit into
    a successful second attempt.
    """
    target = _resolve_inside(root, path)
    if not target.is_file():
        raise FileNotFoundError(f"not a file: {path}")
    if not old_string:
        raise ValueError("old_string must not be empty")
    text = target.read_text(encoding="utf-8")
    count = text.count(old_string)
    if count == 0:
        raise ValueError(
            "old_string not found. Read the file first and copy the exact text "
            "(whitespace and indentation included)."
        )
    if count > 1 and not replace_all:
        raise ValueError(
            f"old_string appears {count} times. Include more surrounding context, "
            f"or pass replace_all=true."
        )
    replacements = count if replace_all else 1
    target.write_text(text.replace(old_string, new_string, -1 if replace_all else 1), encoding="utf-8")
    return f"edited {target.relative_to(root)}: {replacements} replacement(s)"


# Directories no coding agent wants scanned: they are dependency dumps or
# hidden state, and matching a minified bundle is never the answer.
_GREP_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".ppcat", ".agentkit",
                   ".venv", "venv", ".pytest_cache", ".mypy_cache"}
_GLOB_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".ppcat", ".agentkit"}
_GREP_MAX_BYTES = 2 * 1024 * 1024   # a source file bigger than this is not a file to grep


def _iter_files(base: Path, skip_dirs: set[str]):
    """Yield files under `base`, pruning the noisy directories by name."""
    import os as _os

    if base.is_file():
        yield base
        return
    for dirpath, dirnames, filenames in _os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs and not d.startswith("."))
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            path = Path(dirpath) / name
            if path.is_file():
                yield path


def _glob(root: Path, pattern: str, path: str = ".") -> str:
    pattern = str(pattern or "").strip()
    if not pattern:
        raise ValueError("pattern must not be empty")
    if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
        raise ValueError("pattern must be relative to the workspace and must not contain '..'")
    base = _resolve_inside(root, path)
    if not base.is_dir():
        raise NotADirectoryError(f"not a directory: {path}")
    matches: list[str] = []
    # Path.glob handles `**`; each candidate is filtered again so a hidden
    # directory (or a dependency dump) does not leak into the list.
    for candidate in base.glob(pattern):
        try:
            rel = candidate.relative_to(root)
        except ValueError:
            continue
        if any(part in _GLOB_SKIP_DIRS for part in rel.parts):
            continue
        if not candidate.is_file():
            continue
        matches.append(rel.as_posix())
        if len(matches) >= 300:
            break
    if len(matches) >= 300:
        return "\n".join(sorted(set(matches))[:300]) + "\n…(stopped at 300 matches; narrow the pattern)"
    return "\n".join(sorted(set(matches))) or "no files match"


def _grep(root: Path, pattern: str, path: str = ".", include: str = "",
          ignore_case: bool = False, context: int = 0, max_results: int = 60) -> str:
    import fnmatch as _fnmatch
    import re as _re

    if not str(pattern or ""):
        raise ValueError("pattern must not be empty")
    try:
        rx = _re.compile(pattern, _re.IGNORECASE if ignore_case else 0)
    except _re.error as exc:
        raise ValueError(f"bad regular expression: {exc}") from exc
    base = _resolve_inside(root, path)
    if not base.exists():
        raise FileNotFoundError(f"no such path: {path}")
    try:
        limit = max(1, min(int(max_results or 60), 200))
    except (TypeError, ValueError):
        limit = 60
    try:
        ctx = max(0, min(int(context or 0), 5))
    except (TypeError, ValueError):
        ctx = 0

    out: list[str] = []
    hits = 0
    truncated = False
    for file_path in _iter_files(base, _GREP_SKIP_DIRS):
        if include:
            try:
                rel_try = file_path.relative_to(root).as_posix()
            except ValueError:
                rel_try = file_path.name
            if not (
                _fnmatch.fnmatch(file_path.name, include)
                or _fnmatch.fnmatch(rel_try, include)
            ):
                continue
        try:
            size = file_path.stat().st_size
        except OSError:
            continue
        if size > _GREP_MAX_BYTES:
            continue
        try:
            raw = file_path.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue                       # binary
        text = raw.decode("utf-8", "replace")
        lines = text.splitlines()
        matched_indexes = [i for i, line in enumerate(lines) if rx.search(line)]
        if not matched_indexes:
            continue
        rel = file_path.relative_to(root).as_posix()
        shown: set[int] = set()
        for index in matched_indexes:
            if hits >= limit:
                truncated = True
                break
            lo, hi = max(0, index - ctx), min(len(lines), index + ctx + 1)
            for i in range(lo, hi):
                if i in shown:
                    continue
                shown.add(i)
                marker = ":" if i == index else "-"
                out.append(f"{rel}{marker}{i + 1}{marker} {lines[i][:400]}")
            if ctx:
                out.append("--")
            hits += 1
        if truncated:
            break
    if not hits:
        return f"no matches for {pattern!r}" + (f" in {path}" if path not in (".", "") else "")
    body = "\n".join(out).rstrip()
    if body.endswith("--"):
        body = body[:-2].rstrip()
    if truncated:
        body += f"\n…(stopped at {limit} matching lines; narrow the pattern or include)"
    return body


def _todo_write(items: Any) -> str:
    """Render a todo list. Stateless on purpose: the model resends the whole
    list, so the transcript is the only place it lives -- a replay shows it."""
    if not isinstance(items, list):
        raise ValueError("items must be a list")
    marks = {"pending": "[ ]", "in_progress": "[>]", "completed": "[x]"}
    lines: list[str] = []
    done = 0
    for index, item in enumerate(items[:100], 1):
        if not isinstance(item, dict):
            raise ValueError("each item must be an object with content and status")
        content = " ".join(str(item.get("content") or "").split())[:200] or "(no content)"
        status = str(item.get("status") or "pending")
        if status not in marks:
            raise ValueError(f"item {index}: status must be pending, in_progress or completed")
        if status == "completed":
            done += 1
        lines.append(f"{index}. {marks[status]} {content}")
    total = len(lines)
    body = "\n".join(lines) or "(empty todo list)"
    return f"Todo list updated ({done}/{total} done):\n{body}"


def _list(root: Path, path: str = ".") -> str:
    target = _resolve_inside(root, path)
    if not target.is_dir():
        raise NotADirectoryError(f"not a directory: {path}")
    entries = []
    for child in sorted(target.iterdir())[:200]:
        suffix = "/" if child.is_dir() else ""
        entries.append(f"{child.name}{suffix}")
    return "\n".join(entries) or "(empty)"
