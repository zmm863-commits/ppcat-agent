"""Read-only sub-agent: the `delegate` tool.

Exploration fills a context window fast, and most of it is throw-away: the
answer is "this is in src/app.py, lines 12-40", not the forty files that were
opened to find out. A sub-agent answers one focused question in its own
context and returns only the answer. This one is deliberately narrow:

* **read-only**: its tool set is exactly read_file / list_dir / glob / grep.
  It cannot write, edit, run shell commands, use plugins or MCP, or spawn
  another delegate (no recursion).
* **same budget**: the child runs on the parent's provider, cancel token and
  remaining cost cap (when the parent has `max_cost`), with the parent's
  prices. Its prompt/completion tokens, tool-call count and cost are added to
  the parent's totals, so `--max-cost` and the session report cover both
  loops; the answer's header says what the child spent.
* **own log, ordinary format**: each child is a normal session log under
  `<parent-log-dir>/<parent-stem>.delegates/NNN.jsonl` (a directory, so the
  session lists do not mistake it for a top-level session). The parent log
  keeps the delegate call, the returned answer and the child log path -- one
  truth, with a pointer.
* **visible but prefixed in the event stream**: child events are forwarded to
  the parent's sink as one `subagent` event per child event
  (`{"task", "event", "data", "log"}` -- e.g. `--json-stream` consumers see
  `{"type": "subagent", ...}`). The plain CLI sink ignores that kind; the web
  UI leaves unknown kinds alone; the child log has the full detail.
* The child does not see the parent's conversation; it gets only the prompt.
* **failure is paid for too**: if the child raises mid-run (provider error,
  crash), `run()` has already written what it spent into the child log's
  `loop.end`; the parent's totals get those tokens and the child cost before
  the error is re-raised to the tool result. So "spent" is never silently lost.
* **persona can be replaced**: set `delegate_persona` on the registry (CLI
  `--delegate-persona`, config `delegate_persona`, web Hub option) to put a
  project-specific instruction where the default read-only-explorer prompt
  would be. The tool list stays the same -- the persona cannot add writes.
* **two delegates may run at once** (same tool batch): each gets its own
  child log number (lock-protected), and parent counters are added under the
  agent's delegate lock.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

_READ_ONLY_TOOLS = ("read_file", "list_dir", "glob", "grep")
_MAX_CHILD_STEPS = 8
# A sub-agent makes several model calls; the registry's default 30s tool
# timeout would kill an ordinary question halfway through.
_DELEGATE_TIMEOUT_S = 600.0

_CHILD_PERSONA = """You are a read-only exploration sub-agent started by the main coding agent to answer one focused question.
You can read files and search the workspace (read_file, list_dir, glob, grep). You cannot edit files, run commands, use plugins or spawn another agent.
Be concise and specific: cite the file paths (and line numbers where useful) you rely on. Finish with the answer itself; do not ask follow-up questions. If something cannot be determined from the workspace, say what you checked and what remains unknown."""

_LOCK = threading.Lock()
_EMIT_LOCK = threading.Lock()


def register_delegate_tool(registry, persona: str = "") -> None:
    """Expose `delegate`. Idempotent; needs the registry's delegate_runner,
    which Agent.__init__ binds to the current agent on every construction.
    `persona` replaces the default read-only-explorer prompt for children."""
    from .tools import Tool

    if persona:
        registry.delegate_persona = str(persona).strip()
    if "delegate" in registry.names():
        return

    def delegate(prompt: str) -> str:
        runner = getattr(registry, "delegate_runner", None)
        if runner is None:
            raise RuntimeError("delegate is not available in this session")
        return runner(prompt)

    registry.add(
        Tool(
            name="delegate",
            description=(
                "Ask a read-only sub-agent one focused question about the workspace "
                "(where something is, how it works, what calls what). It can read "
                "files and search but cannot change anything; it returns a concise "
                "answer and the path of its own session log. Use this for exploration "
                "instead of reading many files into this conversation."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "The focused question for the sub-agent",
                    }
                },
                "required": ["prompt"],
            },
            fn=delegate,
            timeout_s=_DELEGATE_TIMEOUT_S,
            # Read-only: no external effect, safe to re-run if a crash left the
            # call without a result (it costs tokens again, nothing else).
            effect="none",
            owner="kernel",
        )
    )


def _next_child_log(parent_log: Path) -> Path:
    """Reserve the next child log path. The number is only half the job: two
    delegates in one tool batch run on different threads, and if the file is
    created after the lock is released they both pick 001 (the second child
    then dies on the session lock). So create the empty file with O_EXCL while
    still holding the lock -- that also makes numbering safe across processes.
    """
    base = parent_log.parent / f"{parent_log.stem}.delegates"
    with _LOCK:
        base.mkdir(parents=True, exist_ok=True)
        while True:
            used: list[int] = []
            for child in base.glob("*.jsonl"):
                if child.stem.isdigit():
                    used.append(int(child.stem))
            index = (max(used) if used else 0) + 1
            path = base / f"{index:03d}.jsonl"
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                continue               # another process took the number; re-scan
            os.close(fd)
            return path


def run_delegate(parent, prompt: str) -> str:
    """Run one read-only child and return its answer as the tool result text."""
    from .loop import Agent, new_session
    from .tools import ToolRegistry, default_tools

    prompt = str(prompt or "").strip()
    if not prompt:
        raise ValueError("prompt must not be empty")
    workspace = parent._workspace()

    remaining = None
    if parent.max_cost is not None:
        remaining = max(0.0, parent.max_cost - parent.cost_usd)
        if remaining <= 0:
            return "[delegate] 预算已用尽（max_cost），没有启动子任务"

    child_log_path = _next_child_log(Path(parent.log.path))
    full = default_tools(workspace)
    child_tools = ToolRegistry()
    child_tools.root = workspace
    for name in _READ_ONLY_TOOLS:
        tool = full.get(name)
        if tool is not None:
            child_tools.add(tool)
    persona = str(getattr(parent.tools, "delegate_persona", "") or "").strip() or _CHILD_PERSONA

    def forward(kind: str, data: dict) -> None:
        """Child events -> one `subagent` event on the parent's sink.
        Serialized (two children can run at once) and best-effort: a broken
        event sink must not turn into a failed child."""
        record = {
            "task": prompt[:120],
            "event": kind,
            "data": data,
            "log": str(child_log_path),
        }
        with _EMIT_LOCK:
            try:
                parent.on_event("subagent", record)
            except Exception:       # noqa: BLE001 - the stream is not the work
                pass

    child_log = new_session(child_log_path, persona, model="delegate")
    child = Agent(
        provider=parent.provider,
        tools=child_tools,
        log=child_log,
        max_steps=_MAX_CHILD_STEPS,
        token_limit=parent.token_limit,
        cancel=parent.cancel,
        on_event=forward,
        auto_summarize=False,
        max_cost=remaining,
        price_in=parent.price_in,
        price_out=parent.price_out,
    )
    started = time.monotonic()
    try:
        result = child.run(prompt)
    except BaseException:
        # The child failed mid-run. Agent.run() has already written loop.end
        # (with the tokens spent so far) into the child log and re-raised;
        # account for that before letting the error become a tool result.
        spent_p = spent_c = spent_tools = 0
        try:
            for event in child_log.events:
                if event.kind == "assistant.message":
                    usage = event.data.get("usage") or {}
                    spent_p += int(usage.get("prompt_tokens") or 0)
                    spent_c += int(usage.get("completion_tokens") or 0)
                    spent_tools += len(event.data.get("tool_calls") or [])
                elif event.kind == "loop.end":
                    spent_p = int(event.data.get("prompt_tokens") or spent_p)
                    spent_c = int(event.data.get("completion_tokens") or spent_c)
        except Exception:           # noqa: BLE001 - never mask the real error
            pass
        parent._record_delegated(spent_p, spent_c, spent_tools, child.cost_usd)
        raise
    finally:
        child_log.close()
    secs = time.monotonic() - started

    # Same budget: a child that ran to a stop reason is added to the parent's
    # totals. The parent loop folds these into its token / tool-call counts
    # right after the batch that contained this call (see loop._take_delegated).
    parent._record_delegated(
        result.prompt_tokens, result.completion_tokens, result.tool_calls, result.cost_usd
    )

    answer = (result.text or "").strip() or "(no answer)"
    return (
        f"[sub-agent] steps={result.steps} stop={result.stop_reason} "
        f"tools={result.tool_calls} tokens={result.prompt_tokens}/{result.completion_tokens} "
        f"cost=${result.cost_usd:.4f} {secs:.1f}s log={child_log_path}\n"
        f"{answer}"
    )
