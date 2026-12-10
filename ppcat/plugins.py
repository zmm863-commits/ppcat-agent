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
    # Which plugin registered each command. The web shell rebuilds a session's
    # plugins on every session while sharing one command table, so the same
    # plugin re-registers its own names constantly; that is not a conflict.
    _command_owner: dict[str, str] = field(default_factory=dict)
    # Hooks a plugin can install. before_tool may refuse a call; after_tool may
    # rewrite its result (redaction, truncation, annotation).
    before_tool: list[Callable[..., Any]] = field(default_factory=list)
    after_tool: list[Callable[..., Any]] = field(default_factory=list)
    # Set by load_plugins while a plugin's register() runs, so hooks can be
    # attributed to the plugin that added them.
    current_plugin: str = ""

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
        effect: str | None = None,
    ) -> Tool:
        # The kernel owns a few names. Taking one would shadow a capability the
        # model and the approval gate assume is the real thing -- refusing it
        # must not depend on the kernel having registered first.
        from .tools import RESERVED_CORE_NAMES

        if str(name or "") in RESERVED_CORE_NAMES:
            raise ValueError(
                f"tool name {name!r} is reserved by the kernel; a plugin may not "
                f"replace a core capability. Pick another name, e.g. "
                f"'myplugin_{name}'."
            )
        # `handler=` is the name people (and models) reach for first. Accepting
        # both beats making every plugin author read the signature twice.
        fn = fn or handler
        if fn is None:
            raise ValueError("add_tool needs a callable: pass fn=... (or handler=...)")
        # A plugin tool is `external` unless its author says otherwise. The
        # kernel's own tools are classified explicitly; a third-party one has not
        # earned that, and guessing "read-only" on a tool that posts to an API is
        # how a resume turns into a duplicate. Authors who know better write
        # effect="none" (pure) or "idempotent" (same args, same state).
        from .tools import EFFECT_EXTERNAL

        return self.tools.add(
            Tool(
                name=name,
                description=description,
                parameters=parameters,
                fn=fn,
                max_output_chars=max_output_chars,
                timeout_s=timeout_s,
                mounted=mounted,
                owner=self.current_plugin or "plugin",
                effect=effect or EFFECT_EXTERNAL,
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
        tool_name = str(name or "")
        from .tools import RESERVED_CORE_NAMES

        if tool_name in RESERVED_CORE_NAMES:
            raise ValueError(
                f"tool name {tool_name!r} is reserved by the kernel; "
                f"a plugin may not replace a core capability. Pick another name "
                f"(prefix it, e.g. 'myplugin_{tool_name}')."
            )
        handler = handler or fn
        if handler is None:
            raise ValueError("add_command needs a callable: pass handler=... (or fn=...)")
        clean = name.strip().lstrip("/")
        if not clean or " " in clean:
            raise ValueError(f"bad command name: {name!r}")
        owner = self._command_owner.get(clean)
        if owner is not None and owner != (self.current_plugin or ""):
            # Tools and skills already refuse to share a name; commands used to
            # overwrite silently, so typing /note could run a different plugin's
            # handler with no indication. One contract, three resources.
            raise ValueError(
                f"duplicate command name: /{clean} is already registered by "
                f"plugin {owner!r}; rename yours or drop the other plugin"
            )
        self._command_owner[clean] = self.current_plugin or ""
        self.commands[clean] = {
            "name": clean,
            "description": description,
            "handler": handler,
            "args_hint": args_hint,
        }

    def snapshot(self) -> dict[str, Any]:
        """Record what a plugin has registered so far, so a failure can undo it.

        Without this, a plugin that raises halfway through register() leaves its
        earlier registrations live: `ppcat tools` then shows a tool whose owning
        plugin reports FAILED, and the model can call it.
        """
        return {
            # Deep enough: `Tool` is mutable (the `mounted` flag flips), so keep
            # the flag alongside the object rather than trusting the same object
            # to still be untouched on rollback.
            "tools": dict(self.tools._tools),
            "mounted_flags": {n: t.mounted for n, t in self.tools._tools.items()},
            "commands": dict(self.commands),
            "command_owner": dict(self._command_owner),
            "skills": self._skills_snapshot(),
            "persona": list(self.persona_suffixes),
            "before": list(self.before_tool),
            "after": list(self.after_tool),
        }

    def restore(self, snap: dict[str, Any]) -> None:
        """Put the context back exactly as it was before the failed register()."""
        self.tools._tools.clear()
        self.tools._tools.update(snap["tools"])
        for name, flag in snap.get("mounted_flags", {}).items():
            if name in self.tools._tools:
                self.tools._tools[name].mounted = flag
        self.commands.clear()
        self.commands.update(snap["commands"])
        self._command_owner.clear()
        self._command_owner.update(snap.get("command_owner", {}))
        self._skills_restore(snap["skills"])
        self.persona_suffixes[:] = snap["persona"]
        self.before_tool[:] = snap["before"]
        self.after_tool[:] = snap["after"]

    def _skills_snapshot(self) -> Any:
        skills = getattr(self.skills, "_skills", None)
        if isinstance(skills, dict):
            return dict(skills)
        if isinstance(skills, list):
            return list(skills)
        return None

    def _skills_restore(self, snap: Any) -> None:
        if snap is None:
            return
        skills = getattr(self.skills, "_skills", None)
        if isinstance(skills, dict) and isinstance(snap, dict):
            skills.clear()
            skills.update(snap)
        elif isinstance(skills, list) and isinstance(snap, list):
            skills[:] = snap

    def _record_hook(self, bucket: str, fn: Callable[..., Any], priority: int) -> None:
        """Attach ordering metadata to the callable itself.

        The hook lists can be SHARED between PluginContext instances (the web
        shell reuses one list across sessions), so per-context side tables go
        out of sync. Attributes travel with the function.
        """
        if not callable(fn):
            raise ValueError(f"add_{bucket}_tool: needs a callable")
        try:
            fn.__ppcat_plugin__ = self.current_plugin or "~"      # type: ignore[attr-defined]
            fn.__ppcat_priority__ = int(priority)                  # type: ignore[attr-defined]
        except (AttributeError, TypeError):
            pass
        getattr(self, bucket).append(fn)

    def drop_hooks_of(self, plugin: str) -> None:
        """Remove every hook belonging to `plugin`, in place."""
        for bucket in ("before_tool", "after_tool"):
            hooks = getattr(self, bucket)
            hooks[:] = [h for h in hooks if getattr(h, "__ppcat_plugin__", None) != plugin]

    def sort_hooks(self) -> None:
        """Order both hook chains deterministically, in place.

        Key is (priority asc, plugin name asc). Python's sort is stable, so
        hooks that tie on both keep their registration order. In place, because
        `ctx.before_tool` IS `tools.before_hooks` -- rebinding would detach them.
        """
        for bucket in ("before_tool", "after_tool"):
            hooks = getattr(self, bucket)
            hooks.sort(key=lambda h: (
                getattr(h, "__ppcat_priority__", 100),
                getattr(h, "__ppcat_plugin__", "~"),
            ))

    def add_before_tool(self, fn: Callable[..., Any], priority: int = 100) -> None:
        """Inspect a call before it runs. Return None to pass, a string or a
        Verdict to refuse.

        Lower `priority` runs first; ties break by plugin name, then by
        registration order. Without this the chain followed `--plugin` order,
        so `--plugin a --plugin b` and `--plugin b --plugin a` could produce
        different results from the same two plugins.
        """
        self._record_hook("before_tool", fn, priority)

    def add_after_tool(self, fn: Callable[..., Any], priority: int = 100) -> None:
        """Rewrite a result after it ran. Return the (possibly new) result, or
        None to leave it alone. Same ordering rules as add_before_tool."""
        self._record_hook("after_tool", fn, priority)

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


def _plugin_dir_name(path: Path) -> str:
    """Stable plugin identity for hook ordering.

    The directory name, not the file name: every plugin entry is called
    `plugin.py`, so a stem-based fallback would name them all "plugin" and the
    tie-break would collapse back to load order.
    """
    parent = Path(path).parent
    manifest = parent / "plugin.toml"
    if manifest.is_file():
        try:
            text = manifest.read_text(encoding="utf-8")
        except OSError:
            text = ""
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("name") and "=" in stripped:
                value = stripped.split("=", 1)[1].strip().strip('\'"')
                if value:
                    return value
    return parent.name or Path(path).stem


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
            # Compile from the bytes on disk instead of going through
            # importlib. importlib prefers `__pycache__/plugin.*.pyc` when its
            # header matches the source's mtime and size, so a tampered .pyc
            # plus a touched mtime executed code that the install-time hashes
            # never saw. compile()+exec() reads no cache and writes none.
            source_bytes = path.read_bytes()
            import types as _types

            module = _types.ModuleType(module_name)
            module.__file__ = str(path)
            sys.modules[module_name] = module
            exec(compile(source_bytes, str(path), "exec"), module.__dict__)  # noqa: S102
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
        # Everything this plugin registers lands in ctx, which can be shared
        # across sessions (the web shell rebuilds a session's plugins while
        # reusing one hook list). Drop this plugin's previous hooks first, or
        # every new session adds another copy and one tool call ends up running
        # the same hook N times.
        identity = _plugin_dir_name(path)
        ctx.drop_hooks_of(identity)
        snapshot = ctx.snapshot()
        ctx.current_plugin = identity
        try:
            register(ctx)
        except (Exception, SystemExit) as exc:  # noqa: BLE001
            ctx.restore(snapshot)
            loaded.append(
                LoadedPlugin(
                    str(path), False,
                    f"register() raised: {type(exc).__name__}: {exc}"
                    f" (rolled back; nothing from this plugin is active)",
                )
            )
            continue
        ctx.current_plugin = ""
        loaded.append(LoadedPlugin(str(path), True))
    ctx.sort_hooks()
    return loaded


def describe(loaded: list[LoadedPlugin]) -> str:
    lines = []
    for item in loaded:
        name = Path(item.path).name
        lines.append(f"  {name:<28}{'ok' if item.ok else 'FAILED: ' + item.error}")
    return "\n".join(lines)
