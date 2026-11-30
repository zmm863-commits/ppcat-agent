"""Plugins: a file that adds tools and skills without editing the kernel.

The seams already exist -- the tool registry, the skill registry, the persona,
the event sink are all injected -- so a plugin system is mostly a matter of
exposing them under a stable name and loading files in a predictable order.

Two rules this loader keeps, both learned the hard way in this project:

1. A broken plugin is a REPORTED failure, never a crash. One bad third-party
   file must not make `ppcat run` unusable for everything else.
2. Plugins run with the same authority as the agent. There is no sandbox here,
   so the only honest thing to do is say so loudly in the docs and in `--help`.

A plugin is a Python file with a `register(ctx)` function:

    def register(ctx):
        ctx.add_tool(...)
        ctx.add_skill(name="...", description="...", body="...")
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import importlib.util
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .skills import SkillRegistry
from .tools import Tool, ToolRegistry


@dataclass
class PluginContext:
    """What a plugin is allowed to touch."""

    tools: ToolRegistry
    skills: SkillRegistry
    workspace: Path
    options: dict[str, Any] = field(default_factory=dict)
    persona_suffixes: list[str] = field(default_factory=list)
    # name -> {"description", "handler", "args_hint"}. A command runs directly,
    # without the model: instant, free, and deterministic.
    commands: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Hooks a plugin can install. before_tool may refuse a call; after_tool may
    # rewrite its result (redaction, truncation, annotation).
    before_tool: list[Callable[..., Any]] = field(default_factory=list)
    after_tool: list[Callable[..., Any]] = field(default_factory=list)

    def add_tool(
        self,
        name: str,
        description: str,
        parameters: dict[str, Any],
        fn: Callable[..., Any] | None = None,
        max_output_chars: int = 6000,
        timeout_s: float = 30.0,
        mounted: bool = True,
        handler: Callable[..., Any] | None = None,
    ) -> Tool:
        # `handler=` is the name people (and models) reach for first. Accepting
        # both beats making every plugin author read the signature twice.
        fn = fn or handler
        if fn is None:
            raise ValueError("add_tool needs a callable: pass fn=... (or handler=...)")
        return self.tools.add(
            Tool(
                name=name,
                description=description,
                parameters=parameters,
                fn=fn,
                max_output_chars=max_output_chars,
                timeout_s=timeout_s,
                mounted=mounted,
            )
        )

    def add_skill(self, name: str, description: str, body: str) -> None:
        self.skills.add(name=name, description=description, body=body)

    def add_command(
        self,
        name: str,
        description: str,
        handler: Callable[[str], Any] | None = None,
        args_hint: str = "",
        fn: Callable[[str], Any] | None = None,
    ) -> None:
        handler = handler or fn
        if handler is None:
            raise ValueError("add_command needs a callable: pass handler=... (or fn=...)")
        clean = name.strip().lstrip("/")
        if not clean or " " in clean:
            raise ValueError(f"bad command name: {name!r}")
        self.commands[clean] = {
            "name": clean,
            "description": description,
            "handler": handler,
            "args_hint": args_hint,
        }

    def add_before_tool(self, fn: Callable[..., Any]) -> None:
        """Inspect a call before it runs. Return None to pass, a string or a
        Verdict to refuse."""
        if not callable(fn):
            raise ValueError("add_before_tool needs a callable: fn(call)")
        self.before_tool.append(fn)

    def add_after_tool(self, fn: Callable[..., Any]) -> None:
        """Rewrite a result after it ran. Return the (possibly new) result, or
        None to leave it alone."""
        if not callable(fn):
            raise ValueError("add_after_tool needs a callable: fn(result)")
        self.after_tool.append(fn)

    def add_persona_line(self, text: str) -> None:
        """Append one line to the persona (adding, never replacing)."""
        line = " ".join(text.split())
        if line:
            self.persona_suffixes.append(line)

    def get(self, key: str, default: Any = None) -> Any:
        return self.options.get(key, default)


@dataclass
class LoadedPlugin:
    path: str
    ok: bool
    error: str = ""


def load_plugins(paths: list[str] | None, ctx: PluginContext) -> list[LoadedPlugin]:
    """Import each plugin file and call register(ctx). Never raises."""
    loaded: list[LoadedPlugin] = []
    for raw in paths or []:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = (ctx.workspace / path).resolve()
        if not path.is_file():
            loaded.append(LoadedPlugin(str(path), False, "file not found"))
            continue
        module_name = f"ppcat_plugin_{path.stem}_{abs(hash(str(path))) % 100000}"
        try:
            spec = importlib.util.spec_from_file_location(module_name, path)
            if spec is None or spec.loader is None:
                raise ImportError("not a loadable python file")
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            spec.loader.exec_module(module)
        except (Exception, SystemExit) as exc:  # noqa: BLE001
            # SystemExit inherits BaseException, so `except Exception` missed it
            # and a plugin calling sys.exit() killed the whole run -- despite
            # this function promising it never raises.
            loaded.append(LoadedPlugin(str(path), False, f"{type(exc).__name__}: {exc}"))
            continue

        register = getattr(module, "register", None)
        if not callable(register):
            loaded.append(LoadedPlugin(str(path), False, "no register(ctx) function"))
            continue
        try:
            register(ctx)
        except (Exception, SystemExit) as exc:  # noqa: BLE001
            loaded.append(LoadedPlugin(str(path), False, f"register() raised: {type(exc).__name__}: {exc}"))
            continue
        loaded.append(LoadedPlugin(str(path), True))
    return loaded


def describe(loaded: list[LoadedPlugin]) -> str:
    lines = []
    for item in loaded:
        name = Path(item.path).name
        lines.append(f"  {name:<28}{'ok' if item.ok else 'FAILED: ' + item.error}")
    return "\n".join(lines)
