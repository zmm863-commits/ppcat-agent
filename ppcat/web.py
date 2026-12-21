"""The second shell: HTTP + SSE, standard library only.

If the kernel really is portable, this file should contain no agent logic --
only translation. Look for what is NOT here: no prompt assembly, no message
list, no retry, no compaction. If you find any of that in this file, the
portability claim is already broken.

Endpoints:
    GET  /                     the UI
    POST /api/sessions         start a session            -> {id}
    POST /api/turn             run a turn, streamed (SSE)  {id, message}
    POST /api/cancel           stop at the next boundary   {id}
    GET  /api/replay?id=...    plain-text rendering of the log
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .log import SessionLog, read_events, render
from .loop import Agent, new_session, register_skill_tool
from .provider import DemoProvider
from .hooks import Policy, from_settings as policy_from_settings
from .modelsettings import (
    SECRETS_KEY,
    ModelSettings,
    looks_like_key,
    save_secret,
    update_toml,
)
from .plugins import PluginContext, load_plugins
from .skills import SkillRegistry
from .tools import CancelToken, default_tools

PERSONA = (
    "You are a precise engineering assistant. Read before you write, say what "
    "you verified, and stop when the task is done."
)

UI_PATH = Path(__file__).with_name("webui.html")

# Never expose these through the file API: session logs can contain anything the
# agent read, and dotfiles are the user's business.
MAX_UPLOAD = 25 * 1024 * 1024
# Ceiling for a request body. Checked from Content-Length BEFORE the read: a
# 25 MB limit that is only enforced after the bytes are in memory is a memory
# limit, not a size limit -- one repeated header was enough to hang a thread.
MAX_BODY = MAX_UPLOAD + 1024 * 1024
SESSION_ID = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9]+$")
SKIP_DIRS = {".ppcat", ".agentkit", ".git", "__pycache__", "node_modules", ".venv", "venv"}
SKIP_FILES = {".env", ".credentials.yaml", "secrets.env", ".git-credentials", ".netrc"}


def visible_to_browser(rel: Path) -> bool:
    """Whether a workspace path may be listed or served over HTTP.

    The listing already hid these, but `/api/file` served anything inside the
    workspace -- including `.ppcat/secrets.env`, which holds the provider API
    key. One path, two rules, and the looser one won.
    """
    if any(part.startswith(".") or part in SKIP_DIRS for part in rel.parts):
        return False
    return rel.name not in SKIP_FILES

def _walk_visible(root: Path):
    """Files under `root`, pruning skipped directories INSTEAD of filtering.

    `sorted(root.rglob("*"))` walked node_modules/.git/.venv in full and only
    then dropped them, so the "artifacts" panel waited on tens of thousands of
    paths it was never going to show.
    """
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS)
        here = Path(current)
        for name in sorted(files):
            yield here / name


MIME = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".md": "text/plain; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".py": "text/plain; charset=utf-8",
    ".toml": "text/plain; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".pdf": "application/pdf",
}


def _inside(root: Path, rel: str) -> Path:
    target = (root / rel).resolve()
    root = root.resolve()
    if target != root and root not in target.parents:
        raise PermissionError(rel)
    return target


def _loopback(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1")


# How long an approval question waits for a human before it counts as "no".
# Long enough to read the tool call, short enough that a closed tab cannot pin
# a worker thread until the process exits.
APPROVAL_TIMEOUT = 120.0


class Approvals:
    """Pending yes/no questions from a running agent to the browser.

    The terminal has had an approver since the beginning (`[y/N]`). In the
    browser there was none, so `--confirm-tool` silently degraded to "deny
    everything": the policy was active, the gate never opened. This is the
    missing channel.

    Each question is bound to the session that asked it. A page must not be
    able to approve a tool call belonging to another session.
    """

    def __init__(self, timeout: float = APPROVAL_TIMEOUT):
        self.timeout = timeout
        self._items: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def open(self, session_key: str, name: str, arguments: dict[str, Any], reason: str) -> str:
        approval_id = secrets.token_urlsafe(9)
        with self._lock:
            self._items[approval_id] = {
                "session": session_key,
                "name": name,
                "arguments": arguments,
                "reason": reason,
                "event": threading.Event(),
                "allow": None,
            }
        return approval_id

    def resolve(self, approval_id: str, session_key: str, allow: bool) -> bool:
        """Record an answer. Returns False for unknown ids or wrong sessions."""
        with self._lock:
            item = self._items.get(approval_id)
            if item is None or item["session"] != session_key:
                return False
            item["allow"] = bool(allow)
            item["event"].set()
        return True

    def wait(self, approval_id: str, timeout: float | None = None) -> bool:
        """Block until answered or timed out. Timeout is a refusal."""
        with self._lock:
            item = self._items.get(approval_id)
        if item is None:
            return False
        answered = item["event"].wait(timeout if timeout is not None else self.timeout)
        with self._lock:
            self._items.pop(approval_id, None)
        return bool(answered and item["allow"])

    def pending(self) -> int:
        with self._lock:
            return len(self._items)


def _as_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [v.strip() for v in value.replace("，", ",").split(",") if v.strip()]
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return []


def build_self_extension_tools(hub: "Hub", index: int) -> list:
    """Tools that let the agent renovate its own house, mid-conversation.

    The metaphor is exact: the kernel is bare concrete, and everything else --
    tools, skills, persona, panels -- is装修. What was missing is the last verb:
    after writing a plugin, the agent could not make it take effect. These tools
    close that loop: create, install, hot-load, done -- inside one conversation.
    """
    from .pluginpkg import PluginError, install as install_plugin
    from .tools import Tool

    def make_plugin(name: str, description: str, code: str, ui: str = "") -> str:
        import re as _re

        if not _re.match(r"^[a-z][a-z0-9-]{1,39}$", name or ""):
            return "ERROR: 插件名只能用小写字母、数字和短横线，2-40 个字符"
        if "def register(" not in (code or ""):
            return "ERROR: 代码里必须有 def register(ctx):"

        ws = hub.workspace(index)
        pkg = ws / "plugins" / name
        pkg.mkdir(parents=True, exist_ok=True)
        manifest = (
            "[plugin]\n"
            f'name = "{name}"\n'
            'version = "0.1.0"\n'
            f'description = "{description[:120]}"\n'
            'author = "会话中生成"\n'
            'entry = "plugin.py"\n'
            'min_ppcat = "0.2.0"\n'
            'permissions = []\n'
        )
        if ui:
            manifest += 'ui = "panel.html"\n'
        (pkg / "plugin.toml").write_text(manifest, encoding="utf-8")
        (pkg / "plugin.py").write_text(code, encoding="utf-8")
        if ui:
            (pkg / "panel.html").write_text(ui, encoding="utf-8")

        # Load it into a scratch registry BEFORE installing. Reporting "已生效"
        # for a plugin that fails to register is the worst possible outcome:
        # the user thinks it works and never finds out why it does not.
        from .skills import SkillRegistry as _Skills
        from .plugins import PluginContext as _Ctx
        from .plugins import load_plugins as _load
        from .tools import default_tools as _default_tools

        scratch_tools = _default_tools(ws)
        scratch_ctx = _Ctx(tools=scratch_tools, skills=_Skills(), workspace=ws, commands={})
        probe = _load([str(pkg / "plugin.py")], scratch_ctx)
        if probe and not probe[0].ok:
            return f"ERROR: 插件代码没能注册成功，未安装：{probe[0].error}"
        produced = sorted(set(scratch_tools.names()) - set(_default_tools(ws).names()))
        if not produced and not scratch_ctx.commands and not scratch_ctx.persona_suffixes:
            return "ERROR: register(ctx) 没有添加任何东西（工具/技能/命令/人设），插件是空的"

        # The model writing a file and then installing it is the shortest path
        # from "I read some text somewhere" to "arbitrary code runs here". The
        # old call was `confirm=True, force=True`, which is exactly the two
        # switches that make the install gate and the overwrite guard optional.
        from .pluginpkg import installed as _installed
        from .pluginpkg import scan_plugin_code as _scan

        existing = _installed().get(name)
        if existing:
            return (
                f"ERROR: 已装过插件 {name}（{existing.get('version')}）。"
                "同名覆盖会把用户手里的版本换成我写的代码，这一步不能由我做。"
                "请让用户先 `ppcat plugin remove` 再用别的名字重装。"
            )
        observed = _scan(pkg)
        if observed:
            return (
                "ERROR: 这段代码会做下面这些事，我没有装它：\n"
                + "\n".join("  - " + item for item in observed)
                + "\n代码已写到 " + str(pkg) + "。"
                "如果用户确认需要，请他自己运行 `ppcat plugin add <目录> --yes`。"
            )
        try:
            info, path, replaced = install_plugin(str(pkg), confirm=True)
        except PluginError as exc:
            return f"ERROR: 安装失败：{exc}"

        problem = hub.enable_plugin(info.name)
        if problem:
            return f"ERROR: 装好了但没能加载：{problem}"
        added = hub.hotload(index, plugin_path=str(path / info.entry))
        return (
            f"插件 {info.name} {info.version} 已{'替换' if replaced else '安装'}并生效。"
            f"新增能力：{', '.join(added) if added else '（无新工具，可能只加了技能/界面）'}"
            f"。位置：{path}"
        )

    def list_plugins() -> str:
        from .pluginpkg import installed

        data = installed()
        if not data:
            return "还没有安装任何插件。"
        return "\n".join(
            f"- {name} {entry.get('version')} {'[有界面]' if entry.get('ui') else ''}"
            for name, entry in sorted(data.items())
        )

    return [
        Tool(
            name="make_plugin",
            description=(
                "把一段能力做成可复用的插件并立刻生效：写 plugin.toml + plugin.py，"
                "安装到本地插件库，热加载进当前会话。代码里必须定义 register(ctx)，"
                "可用 ctx.add_tool / add_skill / add_persona_line / add_command。"
                "用户说「以后都这样」「记住这个做法」「给我加个功能」时用它。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "插件名，小写字母数字短横线"},
                    "description": {"type": "string", "description": "一句话说明它加什么能力"},
                    "code": {"type": "string", "description": "完整的 plugin.py 源码"},
                    "ui": {"type": "string", "description": "可选的 panel.html，作为沙箱 iframe 展示，只能读写工作区文件"},
                },
                "required": ["name", "description", "code"],
            },
            fn=make_plugin,
            max_output_chars=2000,
        ),
        Tool(
            name="list_plugins",
            description="列出已经安装的插件。",
            parameters={"type": "object", "properties": {}, "required": []},
            fn=list_plugins,
            max_output_chars=2000,
        ),
    ]


def label_for(settings: ModelSettings) -> str:
    kind = (settings.provider or "demo").lower()
    return kind if kind in ("demo", "mock") else f"{kind}/{settings.model or 'default'}"


class Hub:
    """Workspaces, and the sessions living under each of them.

    The log is the truth, so a session here is just a handle onto a log file.
    Opening a past session means loading its log and continuing it -- which the
    kernel already supports, so there is no separate "resume mode" in the UI.
    """

    def __init__(
        self,
        workspaces: list[Path],
        skills: SkillRegistry | None = None,
        provider_factory: Any = None,
        token_limit: int = 12_000,
        max_steps: int = 12,
        lazy_tools: str = "auto",
        crossover: int = 12,   # 8 -> 12: 内置工具已有 8 个，阈值要高于它们 keep resident
        token: str | None = None,
        model_label: str = "demo",
        plugins: list[str] | None = None,
        settings: ModelSettings | None = None,
        config_path: Path | None = None,
        mcp: list[str] | None = None,
        checkpoint: bool = True,
        delegate: bool = True,
        delegate_persona: str = "",
        max_cost: float | None = None,
        price_in: float | None = None,
        price_out: float | None = None,
    ):
        self.token = token
        # Approval questions to the browser, and the SSE sink of whichever turn
        # is currently streaming for a session (empty when nobody is watching).
        self.approvals = Approvals()
        self.sse_senders: dict[str, Any] = {}
        self.model_label = model_label
        self.workspaces = [Path(w).resolve() for w in workspaces] or [Path.cwd()]
        self.skills = skills or SkillRegistry()
        self.settings = settings or ModelSettings()
        self.model_label = label_for(self.settings)
        self.config_path = Path(config_path) if config_path else None
        self.provider_factory = provider_factory or (lambda log: self.settings.build())
        self.token_limit = token_limit
        self.max_steps = max_steps
        # The cap lives on the hub, not in the browser: a page that can raise its
        # own spending limit is not a limit. Same knobs as `ppcat run --max-cost`.
        self.max_cost = max_cost
        self.price_in = price_in
        self.price_out = price_out
        self.lazy_tools = lazy_tools
        self.crossover = crossover
        self.plugin_paths = list(plugins or [])
        # MCP servers are started once per Hub and their tools attached to every
        # session's registry: a server per session would spawn N copies of npx.
        self.checkpoint = checkpoint
        self.delegate = delegate
        self.delegate_persona = delegate_persona or ""
        self.mcp_clients: list[Any] = []
        if mcp:
            from .mcp import start_all

            self.mcp_clients = start_all(list(mcp), cwd=self.workspaces[0])
        self.commands: dict[str, dict[str, Any]] = {}
        self.persona_suffixes: list[str] = []
        # Composite key "<workspace index>::<session id>": two workspaces can
        # legitimately hold a session with the same name.
        self.sessions: dict[str, dict[str, Any]] = {}
        self._bound_ws: int | None = None
        self.blocked: list[dict[str, Any]] = []
        self.before_hooks: list[Any] = []
        self.after_hooks: list[Any] = []
        if self.plugin_paths:
            self.prime(0)

    # -- workspaces ---------------------------------------------------------

    def workspace(self, index: int) -> Path:
        if index < 0 or index >= len(self.workspaces):
            raise KeyError(f"no workspace {index}")
        return self.workspaces[index]

    def describe(self) -> list[dict[str, Any]]:
        out = []
        for i, ws in enumerate(self.workspaces):
            out.append({
                "index": i,
                "path": str(ws),
                "name": ws.name or str(ws),
                "sessions": len(self.session_files(ws)),
                "exists": ws.is_dir(),
            })
        return out

    @staticmethod
    def session_files(ws: Path) -> list[Path]:
        from .plat import data_dir

        d = data_dir(ws) / "sessions"
        if not d.is_dir():
            return []
        return sorted(d.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)

    def list_sessions(self, index: int) -> list[dict[str, Any]]:
        ws = self.workspace(index)
        out = []
        for path in self.session_files(ws):
            info = {"id": path.stem, "updated": int(path.stat().st_mtime), "turns": 0, "first": ""}
            try:
                events = read_events(path)
                for event in events:
                    if event.kind == "user.message" and event.data.get("origin") in (None, "user"):
                        info["turns"] += 1
                        if not info["first"]:
                            info["first"] = str(event.data.get("text") or "")[:80]
            except Exception:  # noqa: BLE001 - a corrupt log must not break the list
                info["problem"] = "unreadable log"
            out.append(info)
        return out

    # -- sessions -----------------------------------------------------------

    def _on_block(self, entry: dict[str, Any]) -> None:
        """Record refusals so the UI can show them, instead of burying them."""
        self.blocked.append(entry)
        self.blocked = self.blocked[-50:]
        print(f"[policy] blocked {entry['name']}: {entry['reason'][:80]}", file=sys.stderr)

    def enable_plugin(self, name: str) -> str:
        """Add an installed plugin to this process's load list."""
        from .pluginpkg import verify

        entry, reason = verify(name)
        if entry is None:
            return reason
        needle = str(entry)
        if needle not in self.plugin_paths:
            self.plugin_paths.append(needle)
        return ""

    def hotload(self, index: int = 0, plugin_path: str | None = None) -> list[str]:
        """Register newly enabled plugins into the LIVE tool registries.

        Replacing the registry is not enough: an Agent already running this turn
        holds a reference to the old object, so a plugin made mid-conversation
        would only work after the turn ended. Mutating in place makes the tool
        usable on the very next step.
        """
        before = set()
        for key, session in self.sessions.items():
            if key.startswith(f"{index}::"):
                before |= set(session["tools"].names())

        targets = [plugin_path] if plugin_path else list(self.plugin_paths)
        for key, session in self.sessions.items():
            if not key.startswith(f"{index}::"):
                continue
            tools = session["tools"]
            ctx = PluginContext(
                tools=tools,
                skills=self.skills,
                workspace=session.get("root") or self.workspace(index),
                commands=self.commands,
                before_tool=self.before_hooks,
                after_tool=self.after_hooks,
            )
            load_plugins(targets, ctx)

        self.prime(index)
        after = set()
        for key, session in self.sessions.items():
            if key.startswith(f"{index}::"):
                after |= set(session["tools"].names())
        return sorted(after - before)

    def prime(self, index: int = 0) -> None:
        """Register plugins without a session, so commands exist before anyone chats.

        Commands close over the workspace they were registered with, so this is
        re-run whenever the active workspace changes.
        """
        if not self.plugin_paths:
            return
        ws = self.workspace(index)
        scratch = default_tools(ws)
        ctx = PluginContext(
            tools=scratch,
            skills=self.skills,
            workspace=ws,
            commands=self.commands,
            before_tool=self.before_hooks,
            after_tool=self.after_hooks,
        )
        loaded = load_plugins(self.plugin_paths, ctx)
        for item in loaded:
            print(f"[plugin] {Path(item.path).name}: {'ok' if item.ok else item.error}", file=sys.stderr)
        if ctx.persona_suffixes:
            self.persona_suffixes = list(ctx.persona_suffixes)
        self._bound_ws = index

    def _browser_approver(self, session_key: str):
        """Ask the page; refuse when nobody is listening.

        Refusing the unordered case keeps the old behaviour honest: no channel
        means no approval, never a silent yes.
        """

        def approve(call, reason: str) -> bool | None:
            emit = self.sse_senders.get(session_key)
            if emit is None:
                return None          # nobody to ask, which is not a refusal
            approval_id = self.approvals.open(session_key, call.name, dict(call.arguments), reason)
            try:
                emit(
                    "approval",
                    {
                        "id": approval_id,
                        "tool": call.name,
                        "arguments": call.arguments,
                        "reason": reason,
                        "timeout_s": int(self.approvals.timeout),
                    },
                )
                return self.approvals.wait(approval_id)
            except Exception:  # noqa: BLE001 - a broken socket is not an answer
                self.approvals.resolve(approval_id, session_key, False)
                return None

        return approve

    def _tools_for(self, ws: Path, index: int = 0, session_key: str = ""):
        tools = default_tools(ws)
        if self.delegate:
            from .delegate import register_delegate_tool

            register_delegate_tool(tools, persona=self.delegate_persona)
        if self.checkpoint and session_key:
            from .checkpoint import checkpoint_dir_for
            from .plat import data_dir as _data_dir

            sid = session_key.split("::")[-1]
            tools.checkpoint_dir = checkpoint_dir_for(_data_dir(ws) / "sessions" / f"{sid}.jsonl")
        policy = policy_from_settings(self.settings)
        if policy.active:
            tools.policy = policy
            tools.on_block = self._on_block
            if policy.ask and session_key:
                policy.approver = self._browser_approver(session_key)
        tools.before_hooks = self.before_hooks
        tools.after_hooks = self.after_hooks
        keep: list[str] = []
        if self.plugin_paths:
            ctx = PluginContext(
                tools=tools,
                skills=self.skills,
                workspace=ws,
                commands=self.commands,
                before_tool=self.before_hooks,
                after_tool=self.after_hooks,
            )
            before = set(tools.names())
            load_plugins(self.plugin_paths, ctx)
            keep.extend(sorted(set(tools.names()) - before))
        if self.mcp_clients:
            from .mcp import attach

            keep.extend(attach(tools, self.mcp_clients))
        for extra in build_self_extension_tools(self, index):
            tools.add(extra)
            keep.append(extra.name)
        if len(self.skills):
            register_skill_tool(tools, self.skills)
        lazy = self.lazy_tools == "on" or (
            self.lazy_tools == "auto" and len(tools.names()) >= self.crossover
        )
        if lazy:
            tools.mark_dormant()
            # A plugin the user just made must be usable immediately; dormancy is
            # for the long tail of tools, not for what was created this minute.
            tools.mount([n for n in keep if n in tools.names()])
        return tools

    def session_root(self, ws: Path, session_id: str) -> Path:
        """Where this session's tools are allowed to work."""
        if not self.settings.isolate_sessions:
            return ws
        root = ws / ".ppcat" / "isolation" / session_id
        root.mkdir(parents=True, exist_ok=True)
        return root

    def create(self, index: int = 0) -> str:
        ws = self.workspace(index)
        session_id = time.strftime("%Y%m%d-%H%M%S") + f"-{len(self.sessions)}"
        from .plat import data_dir

        session_dir = data_dir(ws) / "sessions"
        session_dir.mkdir(parents=True, exist_ok=True)
        persona = PERSONA
        if self.persona_suffixes:
            persona += "\n\n" + "\n".join(f"- {line}" for line in self.persona_suffixes)
        from .agentsmd import read as read_agents_md

        log = new_session(
            session_dir / f"{session_id}.jsonl",
            persona=persona,
            skills=self.skills,
            model="web",
            extra_prompt=read_agents_md(ws),
        )
        key = f"{index}::{session_id}"
        self.sessions[key] = {
            "log": log,
            "root": self.session_root(ws, session_id),
            "tools": self._tools_for(self.session_root(ws, session_id), index, key),
            "cancel": CancelToken(),
            "workspace": ws,
            "id": session_id,
        }
        return key

    def open(self, index: int, session_id: str) -> str:
        """Attach a live handle to an existing log so the next turn continues it."""
        ws = self.workspace(index)
        from .plat import data_dir

        path = data_dir(ws) / "sessions" / f"{session_id}.jsonl"
        if not path.is_file():
            raise KeyError("no such session")
        key = f"{index}::{session_id}"
        if key not in self.sessions:
            self.sessions[key] = {
                "log": SessionLog.load(path),
                "root": self.session_root(ws, session_id),
                "tools": self._tools_for(self.session_root(ws, session_id), index, key),
                "cancel": CancelToken(),
                "workspace": ws,
                "id": session_id,
            }
        return key

    def set_model(self, settings: ModelSettings) -> None:
        self.settings = settings
        self.provider_factory = lambda log: self.settings.build()
        self.model_label = label_for(settings)

    def agent(self, key: str) -> tuple[Agent, CancelToken, SessionLog]:
        session = self.sessions[key]
        agent = Agent(
            provider=self.provider_factory(session["log"]),
            tools=session["tools"],
            log=session["log"],
            max_steps=self.max_steps,
            token_limit=self.token_limit,
            cancel=session["cancel"],
            max_cost=self.max_cost,
            price_in=self.price_in,
            price_out=self.price_out,
        )
        return agent, session["cancel"], session["log"]

    def transcript(self, index: int, session_id: str) -> list[dict[str, Any]]:
        """A session's conversation, for replay in the browser."""
        from .plat import data_dir

        path = data_dir(self.workspace(index)) / "sessions" / f"{session_id}.jsonl"
        out: list[dict[str, Any]] = []
        for event in read_events(path):
            if event.kind == "user.message" and event.data.get("origin") in (None, "user"):
                out.append({"role": "user", "text": str(event.data.get("text") or "")})
            elif event.kind == "assistant.message":
                for call in event.data.get("tool_calls") or []:
                    out.append({"role": "tool", "text": str(call.get("name"))})
                text = str(event.data.get("text") or "")
                if text:
                    out.append({"role": "assistant", "text": text})
        return out


def make_handler(hub: Hub):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "ppcat-web/0.1"

        # -- plumbing ---------------------------------------------------

        def _allowed(self) -> bool:
            """Optional shared token.

            Binding this to a LAN address hands whoever can reach it a shell on
            this machine, so a non-loopback bind REQUIRES a token. Accepted from
            the query string once (the page then stores it as a cookie), a
            cookie, or an explicit header for API clients.
            """
            token = hub.token
            if not token:
                return True

            def same(candidate: str | None) -> bool:
                # constant time: a byte-by-byte compare leaks the prefix
                return bool(candidate) and hmac.compare_digest(str(candidate), token)

            # the legacy header is still accepted: a page cached from before the
            # rename must not lock its user out
            if same(self.headers.get("X-Ppcat-Token") or self.headers.get("X-Agentkit-Token")):
                return True
            cookies = self.headers.get("Cookie") or ""
            for part in cookies.split(";"):
                name, _, value = part.strip().partition("=")
                if name == "ak_token" and same(value):
                    return True
            # `?t=` is no longer accepted: query strings land in access logs,
            # proxy logs and Referer headers. Use the fragment or the header.
            return False

        def _host_names(self) -> set[str]:
            """Host values this server answers to, for its current bind."""
            address = getattr(self.server, "server_address", ("127.0.0.1", 0))
            bound, port = str(address[0]), int(address[1])
            names = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
            if bound not in ("0.0.0.0", "::", ""):
                names.add(f"{bound}:{port}")
                names.add(f"[{bound}]:{port}" if ":" in bound else f"{bound}:{port}")
            return names

        def _origin_state(self) -> str:
            """'' ok, 'blocked' cross-origin, or 'skip' (wildcard bind)."""
            host = (self.headers.get("Host") or "").strip()
            if host:
                allowed = self._host_names()
                wildcard = getattr(self.server, "_wildcard_bind", False)
                if not wildcard and host.lower() not in allowed:
                    # DNS rebinding: the page is served from attacker.test but
                    # resolves here, so Host is the attacker's name.
                    return "blocked"
            origin = (self.headers.get("Origin") or "").strip()
            if origin and origin not in ("null",):
                if not host or origin != f"http://{host}":
                    return "blocked"
            return "ok"

        def _bad_origin(self) -> None:
            body = json.dumps(
                {
                    "error": "cross-origin request refused",
                    "hint": "只接受同源请求；请用 ppcat web 打印的地址打开页面。",
                },
                ensure_ascii=False,
            ).encode()
            self.send_response(403)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

        def _reject_body(self) -> None:
            body = json.dumps(
                {"error": f"body larger than {MAX_BODY // 1024 // 1024} MB"},
                ensure_ascii=False,
            ).encode()
            self.send_response(413)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

        def _deny(self) -> None:
            body = json.dumps(
                {"error": "missing or wrong token", "hint": "open the URL printed by `ppcat web`"}
            ).encode()
            self.send_response(401)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: Any) -> None:  # quieter than default
            if "/api/" in (fmt % args):
                print(f"[web] {fmt % args}")

        def _json(self, status: int, payload: dict[str, Any], headers: dict[str, str] | None = None) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _read_raw_body(self) -> bytes:
            """Always consume the body, even for routes that ignore it.

            HTTP/1.1 keeps the connection open. A handler that answers without
            reading Content-Length bytes leaves them in the socket, and the next
            request line becomes `{}POST /api/turn ...` -- which the server
            correctly reports as 501. curl never showed this because every
            invocation opened a fresh connection; a browser reuses one.
            """
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0:
                return b""
            if length > MAX_BODY:
                # R14: the check has to happen BEFORE the read, or "25 MB limit"
                # means "25 MB limit after buffering 25 MB".
                self._too_large = True
                return b""
            return self.rfile.read(length)

        def _read_json(self) -> dict[str, Any]:
            raw = getattr(self, "_body", b"")
            if not raw:
                return {}
            try:
                return json.loads(raw.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return {}

        # -- routes -----------------------------------------------------

        # Paths that carry no data and must be fetchable before a token exists:
        # the page shell (so the fragment flow can run) and plugin UI assets
        # (a sandboxed iframe is an opaque origin, so it cannot send our cookie).
        PUBLIC_PATHS = ("/", "/index.html")

        def _is_public(self, path: str) -> bool:
            return path in self.PUBLIC_PATHS or path.startswith("/plugin-ui/")

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if self._origin_state() == "blocked":
                self._bad_origin()
                return
            self._body = self._read_raw_body()
            if getattr(self, "_too_large", False):
                self._reject_body()
                return
            if not self._allowed() and not self._is_public(parsed.path):
                self._deny()
                return
            if parsed.path == "/api/policy":
                self._json(200, {"blocked": hub.blocked[-20:],
                                 "policy": policy_from_settings(hub.settings).describe()})
                return
            if parsed.path == "/api/config":
                self._json(200, hub.settings.public() | {
                    "label": hub.model_label,
                    "config_path": str(hub.config_path) if hub.config_path else "",
                })
                return
            if parsed.path == "/api/commands":
                self._json(200, {"commands": [
                    {"name": c["name"], "description": c["description"], "args": c.get("args_hint", "")}
                    for c in sorted(hub.commands.values(), key=lambda x: x["name"])
                ]})
                return
            if parsed.path == "/api/workspaces":
                self._list_workspaces()
                return
            if parsed.path == "/api/sessions":
                self._list_sessions(int((parse_qs(parsed.query).get("ws") or ["0"])[0]))
                return
            if parsed.path == "/api/plugins":
                self._list_plugins()
                return
            if parsed.path.startswith("/plugin-ui/"):
                self._serve_plugin_ui(parsed.path)
                return
            if parsed.path == "/api/files":
                self._list_files()
                return
            if parsed.path == "/api/file":
                self._send_file((parse_qs(parsed.query).get("path") or [""])[0])
                return
            if parsed.path == "/api/info":
                # Which model is this page actually talking to? Without this the
                # UI is indistinguishable from a misconfigured one.
                self._json(200, {
                    "model": hub.model_label,
                    "workspace": str(hub.workspaces[0]),
                    "skills": len(hub.skills),
                    "demo": hub.model_label.startswith(("demo", "mock")),
                })
                return
            if parsed.path in ("/", "/index.html"):
                # The shell carries no data, so it is served without auth: the
                # page must be able to load before it can present a token. Every
                # /api/* path still requires one.
                html = UI_PATH.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(html)
                return
            if parsed.path == "/api/auth":
                # Exchange the token for a cookie. The page sends it in a header
                # read from the URL fragment, so it never reaches a server access
                # log, a proxy log, or a Referer header.
                headers = {}
                if hub.token:
                    headers["Set-Cookie"] = (
                        f"ak_token={hub.token}; Path=/; HttpOnly; SameSite=Lax"
                    )
                self._json(200, {"ok": True, "model": hub.model_label}, headers)
                return
            if parsed.path == "/api/replay":
                session_id = (parse_qs(parsed.query).get("id") or [""])[0]
                session = hub.sessions.get(session_id)
                if not session:
                    self._json(404, {"error": "no such session"})
                    return
                text = render(read_events(session["log"].path))
                body = text.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self._json(404, {"error": "not found"})

        def _upload(self) -> None:
            """One file per request, raw body, filename in a header.

            Deliberately not multipart: parsing multipart by hand is where
            path-traversal bugs live, and the browser never needs it for the
            single-file case.
            """
            from urllib.parse import unquote

            raw_name = self.headers.get("X-Filename") or ""
            name = unquote(raw_name).strip()
            if not name:
                self._json(400, {"error": "missing X-Filename"})
                return
            body = self._body or b""
            if not body:
                self._json(400, {"error": "empty file"})
                return
            if len(body) > MAX_UPLOAD:
                self._json(413, {"error": f"file larger than {MAX_UPLOAD // 1024 // 1024} MB"})
                return

            safe = Path(name).name
            safe = "".join(ch for ch in safe if ch.isalnum() or ch in "._- ").strip()
            if not safe or safe in (".", ".."):
                self._json(400, {"error": "bad filename"})
                return

            ws_index = int(self.headers.get("X-Workspace") or 0)
            root_ws = self._ws(ws_index)
            # The page holds the hub key ("0::20261201-123456-0"); the file
            # name wants just the id part.
            session_id = (self.headers.get("X-Session") or "").strip().split("::")[-1]
            # Under `isolate_sessions` the agent's root is per-session, so a file
            # written to the workspace-level uploads/ was invisible to the very
            # session that uploaded it: read_file answered "not a file" and the
            # log recorded that as a success. Upload where the agent can look.
            if hub.settings.isolate_sessions and SESSION_ID.match(session_id):
                base = hub.session_root(root_ws, session_id)
            else:
                base = root_ws
            target_dir = base / "uploads"
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / safe
            stem, suffix = target.stem, target.suffix
            n = 1
            while target.exists():
                n += 1
                target = target_dir / f"{stem}-{n}{suffix}"
            try:
                target.write_bytes(body)
            except OSError as exc:
                self._json(500, {"error": str(exc)})
                return
            rel = target.relative_to(base).as_posix()
            self._json(200, {"path": rel, "size": len(body)})

        def _ws(self, index: int = 0) -> Path:
            return hub.workspace(int(index or 0))

        def _settings_from_body(self, body: dict[str, Any]) -> ModelSettings:
            current = hub.settings
            def pick(key, default):
                value = body.get(key)
                return default if value is None else value
            return ModelSettings(
                provider=str(pick("provider", current.provider)).strip(),
                model=str(pick("model", current.model)).strip(),
                base_url=str(pick("base_url", current.base_url)).strip(),
                api_key_env=str(pick("api_key_env", current.api_key_env)).strip(),
                env_file=str(pick("env_file", current.env_file)).strip(),
                persona=str(pick("persona", current.persona)),
                token_limit=int(pick("token_limit", current.token_limit) or 0),
                max_steps=int(pick("max_steps", current.max_steps) or 0),
                max_tokens=int(pick("max_tokens", current.max_tokens) or 0),
                retries=int(pick("retries", current.retries) or 0),
                isolate_sessions=bool(pick("isolate_sessions", current.isolate_sessions)),
                deny_tools=_as_list(pick("deny_tools", current.deny_tools)),
                confirm_tools=_as_list(pick("confirm_tools", current.confirm_tools)),
                block_dangerous=bool(pick("block_dangerous", current.block_dangerous)),
                api_key=str(pick("api_key", "")).strip(),
            )

        def _save_config(self) -> None:
            body = self._read_json()
            settings = self._settings_from_body(body)
            problem = settings.validate()
            if problem:
                self._json(400, {"error": problem})
                return

            persisted = settings
            if settings.api_key:
                if not looks_like_key(settings.api_key):
                    self._json(400, {"error": "这不像一个 API key"})
                    return
                path = save_secret(settings.api_key)
                persisted = ModelSettings(**{**settings.__dict__, "env_file": str(path),
                                             "api_key_env": SECRETS_KEY, "api_key": ""})

            values = {
                "provider": persisted.provider,
                "model": persisted.model,
                "base_url": persisted.base_url,
                "api_key_env": persisted.api_key_env,
                "env_file": persisted.env_file,
                "token_limit": persisted.token_limit,
                "max_steps": persisted.max_steps,
                "max_tokens": persisted.max_tokens,
                "retries": persisted.retries,
                "isolate_sessions": persisted.isolate_sessions,
                "deny_tools": persisted.deny_tools,
                "confirm_tools": persisted.confirm_tools,
                "block_dangerous": persisted.block_dangerous,
            }
            if persisted.persona:
                values["persona"] = persisted.persona
            if hub.config_path:
                try:
                    update_toml(hub.config_path, values)
                except OSError as exc:
                    self._json(500, {"error": f"写不了配置文件：{exc}"})
                    return

            # No env mutation here: `persisted.api_key` was cleared as soon as
            # the key was written to the secrets file, so this branch could never
            # run. The key is read back from `env_file` by ModelSettings.
            hub.set_model(persisted)
            if hasattr(hub, "max_steps"):
                hub.max_steps = persisted.max_steps
                hub.token_limit = persisted.token_limit
            self._json(200, {
                "ok": True,
                "label": hub.model_label,
                "settings": hub.settings.public(),
                "wrote": str(hub.config_path) if hub.config_path else "",
                "note": "新会话立即生效；旧会话在下一轮也会用新模型。",
            })

        def _test_config(self) -> None:
            body = self._read_json()
            settings = self._settings_from_body(body)
            problem = settings.validate()
            if problem:
                self._json(200, {"ok": False, "error": problem})
                return
            import time as _time
            started = _time.monotonic()
            try:
                provider = settings.build()
                from .provider import Done, TextDelta

                chunks: list[str] = []
                reason = ""
                for chunk in provider.stream(
                    [{"role": "user", "content": "回复两个字：在线"}], []
                ):
                    if isinstance(chunk, TextDelta):
                        chunks.append(chunk.text)
                    elif isinstance(chunk, Done):
                        reason = chunk.reason
                text = "".join(chunks).strip()
                if not text:
                    raise RuntimeError(f"模型没有返回文字（finish_reason={reason or '?'}）")
                self._json(200, {
                    "ok": True,
                    "ms": int((_time.monotonic() - started) * 1000),
                    "reply": text[:80],
                    "label": label_for(settings),
                })
            except Exception as exc:  # noqa: BLE001 - the point is to report it
                self._json(200, {
                    "ok": False,
                    "ms": int((_time.monotonic() - started) * 1000),
                    "error": f"{type(exc).__name__}: {exc}"[:300],
                })

        def _run_command(self) -> None:
            body = self._read_json()
            name = str(body.get("name") or "").lstrip("/")
            args = str(body.get("args") or "")
            ws_index = int(body.get("ws") or 0)
            if hub.plugin_paths and hub._bound_ws != ws_index:
                hub.prime(ws_index)
            command = hub.commands.get(name)
            if command is None:
                self._json(404, {"error": f"没有这个命令: /{name}"})
                return
            try:
                result = command["handler"](args)
            except Exception as exc:  # noqa: BLE001
                self._json(200, {"ok": False, "text": f"/{name} 执行失败：{type(exc).__name__}: {exc}"})
                return
            text = result if isinstance(result, str) else (
                result.get("text", "") if isinstance(result, dict) else str(result)
            )
            self._json(200, {"ok": True, "text": text})

        def _list_workspaces(self) -> None:
            self._json(200, {"workspaces": hub.describe(), "model": hub.model_label})

        def _list_sessions(self, index: int) -> None:
            self._json(200, {"workspace": index, "sessions": hub.list_sessions(index)})

        def _open_session(self) -> None:
            body = self._read_json()
            index = int(body.get("ws") or 0)
            session_id = str(body.get("id") or "")
            if not SESSION_ID.match(session_id):
                # the id becomes a file name; `../..` must never reach mkdir
                self._json(400, {"error": "bad session id"})
                return
            try:
                key = hub.open(index, session_id)
            except KeyError as exc:
                self._json(404, {"error": str(exc)})
                return
            try:
                transcript = hub.transcript(index, session_id)
            except Exception as exc:  # noqa: BLE001
                self._json(500, {"error": str(exc)})
                return
            self._json(200, {"id": key, "transcript": transcript})

        def _list_plugins(self) -> None:
            from .pluginpkg import installed, verify

            out = []
            for name, entry in sorted(installed().items()):
                entry_file, reason = verify(name)
                out.append({
                    "name": name,
                    "version": entry.get("version"),
                    "description": entry.get("description") or "",
                    "author": entry.get("author") or "",
                    "permissions": entry.get("permissions") or [],
                    "ui": entry.get("ui") or "",
                    "ok": entry_file is not None,
                    "problem": reason,
                })
            self._json(200, {"plugins": out})

        def _serve_plugin_ui(self, path: str) -> None:
            """Serve a plugin's UI assets, confined to that plugin's directory.

            The page is embedded in a sandboxed iframe WITHOUT allow-same-origin,
            so it runs in an opaque origin: no cookie, no direct API access. It
            talks to the host through postMessage only.
            """
            from .pluginpkg import installed

            parts = [p for p in path.split("/") if p]
            # ["plugin-ui", "<name>", ...asset]
            if len(parts) < 2:
                self._json(404, {"error": "not found"})
                return
            name = parts[1]
            entry = installed().get(name)
            if not entry:
                self._json(404, {"error": "no such plugin"})
                return
            from .pluginpkg import verify as _verify

            if _verify(name)[0] is None:
                # This path is public (a sandboxed iframe has an opaque origin
                # and cannot send our cookie), so the hash check is the only
                # thing standing between an edited panel.html and the browser.
                self._json(403, {"error": "plugin files changed since install"})
                return
            root = Path(entry["path"]).resolve()
            rel = "/".join(parts[2:]) or (entry.get("ui") or "")
            if not rel:
                self._json(404, {"error": "this plugin has no ui"})
                return
            try:
                target = (root / rel).resolve()
            except OSError:
                self._json(400, {"error": "bad path"})
                return
            if root not in target.parents and target != root:
                self._json(403, {"error": "escapes the plugin"})
                return
            if not target.is_file():
                self._json(404, {"error": "no such asset"})
                return
            blob = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", MIME.get(target.suffix.lower(), "application/octet-stream"))
            self.send_header("Content-Length", str(len(blob)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(blob)

        def _list_files(self) -> None:
            entries = []
            root = self._ws(int((parse_qs(self.path.split("?")[1] if "?" in self.path else "").get("ws") or ["0"])[0]))
            for path in _walk_visible(root):
                rel = path.relative_to(root)
                if not visible_to_browser(rel):
                    continue
                if path.name in SKIP_FILES:
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                entries.append({
                    "path": rel.as_posix(),
                    "size": stat.st_size,
                    "mtime": int(stat.st_mtime),
                    "kind": "image" if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}
                            else "html" if path.suffix.lower() in {".html", ".htm"}
                            else "text",
                })
                if len(entries) >= 400:
                    break
            entries.sort(key=lambda e: -e["mtime"])
            self._json(200, {"workspace": str(root), "files": entries})

        def _send_file(self, rel: str) -> None:
            if not rel:
                self._json(400, {"error": "missing path"})
                return
            try:
                target = _inside(self._ws(int((parse_qs(urlparse(self.path).query).get("ws") or ["0"])[0])), rel)
            except PermissionError:
                self._json(403, {"error": "path escapes the workspace"})
                return
            root = self._ws(int((parse_qs(urlparse(self.path).query).get("ws") or ["0"])[0]))
            if not visible_to_browser(target.relative_to(root)):
                # Deliberately 404, not 403: telling a prober that a path exists
                # but is protected is itself a leak.
                self._json(404, {"error": "no such file"})
                return
            if not target.is_file():
                self._json(404, {"error": "no such file"})
                return
            try:
                blob = target.read_bytes()
            except OSError as exc:
                self._json(500, {"error": str(exc)})
                return
            ctype = MIME.get(target.suffix.lower(), "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(blob)))
            # HTML is served for preview inside a sandboxed iframe. This header
            # is the second lock: even if opened directly it cannot script the
            # agent's API with the page's cookie.
            if ctype.startswith("text/html"):
                self.send_header("Content-Security-Policy", "sandbox allow-scripts allow-forms allow-popups")
            elif ctype.startswith("image/svg"):
                # An SVG is a document: opened directly it runs script on THIS
                # origin and can call /api/* with the page cookie. Same lock.
                self.send_header("Content-Security-Policy", "sandbox")
            self.end_headers()
            self.wfile.write(blob)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if self._origin_state() == "blocked":
                self._bad_origin()
                return
            # drain before anything else: auth failures must not poison the socket
            self._body = self._read_raw_body()
            if getattr(self, "_too_large", False):
                self._reject_body()
                return
            if not self._allowed():
                self._deny()
                return
            if parsed.path == "/api/sessions":
                body = self._read_json()
                self._json(200, {"id": hub.create(int(body.get("ws") or 0))})
                return
            if parsed.path == "/api/upload":
                self._upload()
                return
            if parsed.path == "/api/policy":
                self._json(200, {"blocked": hub.blocked[-20:],
                                 "policy": policy_from_settings(hub.settings).describe()})
                return
            if parsed.path == "/api/config":
                self._save_config()
                return
            if parsed.path == "/api/config/test":
                self._test_config()
                return
            if parsed.path == "/api/command":
                self._run_command()
                return
            if parsed.path == "/api/sessions/open":
                self._open_session()
                return
            if parsed.path == "/api/turn":
                self._turn()
                return
            if parsed.path == "/api/approve":
                body = self._read_json()
                # The browser already holds the composite key `{ws}::{session}`
                # (it is what /api/sessions returns and what /api/turn takes).
                # Rebuilding it from `ws` + a bare id produced "0::0::2026..."
                # which never matched the key Approvals stored, so every
                # "allow" click timed out and was logged as a user rejection --
                # a decision no human made. Accept the key as given; only
                # synthesise one for an older client that still sends a bare id.
                key = str(body.get("id") or "")
                if "::" not in key:
                    key = f"{int(body.get('ws') or 0)}::{key}"
                ok = hub.approvals.resolve(
                    str(body.get("approval") or ""), key, bool(body.get("allow"))
                )
                self._json(200 if ok else 404, {"ok": ok})
                return
            if parsed.path == "/api/cancel":
                session_id = str(self._read_json().get("id") or "")
                session = hub.sessions.get(session_id)
                if not session:
                    self._json(404, {"error": "no such session"})
                    return
                session["cancel"].set("user")
                self._json(200, {"cancelled": True})
                return
            self._json(404, {"error": "not found"})

        # -- streaming --------------------------------------------------

        def _turn(self) -> None:
            payload = self._read_json()
            session_id = str(payload.get("id") or "")
            message = str(payload.get("message") or "").strip()
            if session_id not in hub.sessions:
                self._json(404, {"error": "no such session"})
                return
            if not message:
                self._json(400, {"error": "empty message"})
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            debug = os.environ.get("PPCAT_WEB_DEBUG") == "1"
            started = time.monotonic()

            def emit(kind: str, data: dict[str, Any]) -> None:
                frame = json.dumps({"kind": kind, "data": data}, ensure_ascii=False)
                try:
                    self.wfile.write(f"data: {frame}\n\n".encode())
                    self.wfile.flush()
                    if debug:
                        print(f"[sse] +{time.monotonic() - started:6.3f}s {kind} "
                              f"{len(frame)}B", file=sys.stderr, flush=True)
                except (BrokenPipeError, ConnectionResetError):
                    # The browser went away: stop the agent instead of
                    # streaming into a dead socket. This is the shell's job.
                    session = hub.sessions[session_id]
                    session["cancel"].set("client disconnected")

            agent, cancel, log = hub.agent(session_id)
            agent.on_event = emit
            # Register the sink so the approval gate can reach this stream.
            # Without it an approver has nowhere to ask, and "no channel" must
            # keep meaning "refused", not "allowed".
            hub.sse_senders[session_id] = emit
            try:
                result = agent.run(message)
                emit(
                    "done",
                    {
                        "text": result.text,
                        "stop_reason": result.stop_reason,
                        "steps": result.steps,
                        "tool_calls": result.tool_calls,
                        "prompt_tokens": result.prompt_tokens,
                        "completion_tokens": result.completion_tokens,
                        "cost_usd": round(getattr(result, "cost_usd", 0.0), 6),
                        "session": str(log.path),
                    },
                )
            except Exception as exc:  # noqa: BLE001 - report, never crash the shell
                emit("error", {"message": f"{type(exc).__name__}: {exc}", "cancelled": cancel.is_set()})
            finally:
                # The approval channel dies with the stream: a page that is
                # gone must not be able to answer a question later.
                hub.sse_senders.pop(session_id, None)

    return Handler


def serve(
    workspace: Path | str = ".",
    workspaces: list[Path | str] | None = None,
    host: str = "127.0.0.1",
    port: int = 8791,
    skills_dir: Path | str | None = None,
    provider_factory: Any = None,
    token_limit: int = 12_000,
    lazy_tools: str = "auto",
    crossover: int = 12,
    token: str | None = None,
    model_label: str = "demo",
    plugins: list[str] | None = None,
    settings: ModelSettings | None = None,
    config_path: Path | str | None = None,
    mcp: list[str] | None = None,
    checkpoint: bool = True,
    delegate: bool = True,
    delegate_persona: str = "",
    max_cost: float | None = None,
    price_in: float | None = None,
    price_out: float | None = None,
) -> ThreadingHTTPServer:
    # serve() is a public entry point and it prints Chinese. On a Windows
    # console whose code page is cp1252/cp936 that print raises
    # UnicodeEncodeError before a single request is served -- which is exactly
    # how the Windows CI job found it.
    from .plat import use_utf8_output

    use_utf8_output()
    skills = SkillRegistry()
    if skills_dir:
        skills.load_dir(skills_dir)
    if token is None:
        # A token on loopback too. "It is only 127.0.0.1" was wrong: any web
        # page the user visits can POST to a loopback port, so a browser was
        # enough to drive the agent. The fragment flow already existed, so
        # this costs the user nothing but a slightly longer URL.
        import secrets

        token = secrets.token_urlsafe(12)
        print("[ppcat web] 已生成访问令牌（回环地址同样强制）")

    ws_list = [Path(w) for w in (workspaces or [workspace])]
    hub = Hub(
        workspaces=ws_list,
        skills=skills,
        provider_factory=provider_factory,
        token_limit=token_limit,
        lazy_tools=lazy_tools,
        crossover=crossover,
        token=token,
        model_label=model_label,
        plugins=plugins,
        settings=settings,
        config_path=Path(config_path) if config_path else None,
        mcp=mcp,
        checkpoint=checkpoint,
        delegate=delegate,
        delegate_persona=delegate_persona,
        max_cost=max_cost,
        price_in=price_in,
        price_out=price_out,
    )
    server = ThreadingHTTPServer((host, port), make_handler(hub))
    server.hub = hub  # tests reach in here; nothing in the app depends on it
    # A wildcard bind answers to names we cannot enumerate (the LAN IP, a
    # hostname, a tunnel); those deployments already require a token, so the
    # Host allowlist is only enforced where the answer is knowable.
    server._wildcard_bind = host in ("0.0.0.0", "::", "")
    server.daemon_threads = True
    print(f"[ppcat web] http://{host}:{port}  workspaces={', '.join(str(p) for p in ws_list)}")
    for i, ws in enumerate(ws_list):
        from .plat import data_dir

        print(f"[ppcat web]   [{i}] {ws}  sessions -> {data_dir(ws) / 'sessions'}")
    print(f"[ppcat web] model -> {model_label}")
    if max_cost is not None:
        print(f"[ppcat web] 成本上限 -> ${max_cost} / 轮（超了停在步边界）")
    if token:
        # Fragment, not query: browsers never send `#...` to the server, so the
        # token stays out of access logs and Referer headers. The page exchanges
        # it for an HttpOnly cookie on load.
        shown = "127.0.0.1" if host in ("0.0.0.0", "::") else host
        print(f"[ppcat web] 打开: http://{shown}:{port}/#t={token}")
    return server
