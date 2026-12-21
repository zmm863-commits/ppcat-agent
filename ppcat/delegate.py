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
* **silent in the event stream**: child text/tool events do not go to the
  parent's sink; the parent's `tool_call` / `tool_result` events already show
  the delegate call and its returned answer. The child log has everything.
* The child does not see the parent's conversation; it gets only the prompt.

Known limit: if the child raises before finishing (provider error), the
tokens it already spent are not added to the parent's accounting; the child
log still has whatever was recorded. A completed child (any stop reason) is
always accounted.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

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


def register_delegate_tool(registry) -> None:
    """Expose `delegate`. Idempotent; needs the registry's delegate_runner,
    which Agent.__init__ binds to the current agent on every construction."""
    from .tools import Tool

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
    base = parent_log.parent / f"{parent_log.stem}.delegates"
    with _LOCK:
        base.mkdir(parents=True, exist_ok=True)
        used: list[int] = []
        for child in base.glob("*.jsonl"):
            if child.stem.isdigit():
                used.append(int(child.stem))
        index = (max(used) if used else 0) + 1
        return base / f"{index:03d}.jsonl"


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
    child_log = new_session(child_log_path, _CHILD_PERSONA, model="delegate")
    child = Agent(
        provider=parent.provider,
        tools=child_tools,
        log=child_log,
        max_steps=_MAX_CHILD_STEPS,
        token_limit=parent.token_limit,
        cancel=parent.cancel,
        # Silent: the parent's tool_call/tool_result carry the summary; the
        # child's own events live in its log.
        on_event=None,
        auto_summarize=False,
        max_cost=remaining,
        price_in=parent.price_in,
        price_out=parent.price_out,
    )
    started = time.monotonic()
    try:
        result = child.run(prompt)
    finally:
        child_log.close()
    secs = time.monotonic() - started

    # Same budget: a child that ran to a stop reason is added to the parent's
    # totals. The parent loop folds these into its token / tool-call counts
    # right after the batch that contained this call (see loop._take_delegated).
    parent.cost_usd += result.cost_usd
    parent._delegated_prompt += int(result.prompt_tokens or 0)
    parent._delegated_completion += int(result.completion_tokens or 0)
    parent._delegated_tool_calls += int(result.tool_calls or 0)

    answer = (result.text or "").strip() or "(no answer)"
    return (
        f"[sub-agent] steps={result.steps} stop={result.stop_reason} "
        f"tools={result.tool_calls} tokens={result.prompt_tokens}/{result.completion_tokens} "
        f"cost=${result.cost_usd:.4f} {secs:.1f}s log={child_log_path}\n"
        f"{answer}"
    )
