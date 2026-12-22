"""The first shell.

A shell does three things and nothing else:

  1. turn its input into a `user.message`
  2. turn the event stream into something a human can read
  3. turn "stop" into `cancel.set()`

Every `print` in this project lives in this file. That is the rule that keeps
the kernel portable: if you find yourself wanting to print from `loop.py`, you
actually want an event.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import argparse
import json
import os
import signal
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .config import (
    CONFIG_NAME,
    DEFAULT_PERSONA,
    LEGACY_CONFIG_NAMES,
    Config,
    find as find_config,
    load as load_config,
)
from .pluginpkg import (
    ALLOWED_PERMISSIONS,
    PluginError,
    install as install_plugin,
    installed as installed_plugins,
    pack as pack_plugin,
    read_manifest,
    remove as remove_plugin,
    verify as verify_plugin,
)
from .modelsettings import ModelSettings, from_namespace as settings_from_args
from .hooks import Policy, stdin_approver
from .plat import use_utf8_output
from .plugins import PluginContext, describe as describe_plugins, load_plugins
from .loop import Agent, CheckSpec, new_session, register_skill_tool
from .log import LogError, SessionLog, read_events, render
from .provider import DemoProvider, MockProvider, OpenAICompatProvider, Provider, Turn
from .retry import RetryingProvider
from .skills import SkillRegistry, build_system_prompt
from .tools import CancelToken, default_tools

def build_parser() -> argparse.ArgumentParser:
    from . import __version__

    parser = argparse.ArgumentParser(
        prog="ppcat",
        description="A minimal, dependency-free agent harness: log-first, skills-on-demand.",
    )
    parser.add_argument("--version", action="version", version=f"ppcat agent {__version__}")
    parser.add_argument(
        "--config",
        default=None,
        help=f"path to {CONFIG_NAME} (default: nearest one above cwd)",
    )
    parser.add_argument(
        "--trust-config",
        action="store_true",
        help=(
            "trust executable keys (check / env_file / skills) in a config found "
            "above cwd. Without this, only a config you named or one sitting in "
            "cwd may run commands."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--workspace", default=".", help="tool sandbox root (default: .)")
        p.add_argument("--persona", default=DEFAULT_PERSONA, help="who the agent is")
        p.add_argument(
            "--deny-tool",
            action="append",
            default=[],
            metavar="NAME",
            help="refuse this tool entirely (repeatable)",
        )
        p.add_argument(
            "--confirm-tool",
            action="append",
            default=[],
            metavar="NAME",
            help="ask before running this tool (terminal only; repeatable)",
        )
        p.add_argument(
            "--require-changes",
            action="store_true",
            help="fail the run if the working tree is unchanged (guards against an agent undoing its own work)",
        )
        p.add_argument(
            "--block-dangerous",
            action="store_true",
            help="refuse shell commands that look destructive (rm -rf, mkfs, dd, ...)",
        )
        p.add_argument(
            "--plugin",
            action="append",
            default=[],
            metavar="FILE",
            help="load a plugin (repeatable). Plugins run with the agent's authority: no sandbox.",
        )
        p.add_argument("--skills", default=None, help="directory of skill .md files")
        p.add_argument(
            "--no-checkpoint",
            dest="checkpoint",
            action="store_false",
            default=True,
            help=(
                "do not snapshot files before write_file/edit; `ppcat restore` "
                "will then have nothing for this session"
            ),
        )
        p.add_argument(
            "--no-delegate",
            dest="delegate",
            action="store_false",
            default=True,
            help="do not expose the read-only `delegate` sub-agent tool",
        )
        p.add_argument(
            "--delegate-persona",
            default="",
            metavar="TEXT",
            help="replace the read-only sub-agent's system prompt (default: the built-in explorer prompt)",
        )
        p.add_argument(
            "--mcp",
            action="append",
            default=[],
            metavar="NAME=COMMAND",
            help=(
                "start an MCP server over stdio and expose its tools (repeatable), "
                "e.g. --mcp 'fetch=uvx mcp-server-fetch'. Tools are named "
                "mcp_<server>_<tool> and are classified external."
            ),
        )
        p.add_argument(
            "--max-cost",
            type=float,
            default=None,
            metavar="USD",
            help=(
                "stop the turn when accumulated token cost passes this cap "
                "(default: no cap). Prices come from --price-in/--price-out."
            ),
        )
        p.add_argument(
            "--price-in",
            type=float,
            default=None,
            metavar="USD_PER_MTOK",
            help="input price per million tokens, for --max-cost accounting",
        )
        p.add_argument(
            "--price-out",
            type=float,
            default=None,
            metavar="USD_PER_MTOK",
            help="output price per million tokens, for --max-cost accounting",
        )
        p.add_argument(
            "--rerun-unknown",
            action="store_true",
            help=(
                "on resume, re-run external-effect tool calls whose outcome is "
                "unknown (a crash inside the window). Default: leave them un-run "
                "and report the unknown state, because a repeated POST is a second "
                "order, not a repair."
            ),
        )
        # Also accepted after the subcommand, because that is where people put
        # flags. SUPPRESS: a subparser default would overwrite the value the
        # top-level `ppcat --trust-config run` already parsed.
        p.add_argument(
            "--trust-config",
            action="store_true",
            default=argparse.SUPPRESS,
            help="trust check / env_file / skills in a config found above cwd",
        )
        p.add_argument("--provider", default="demo", choices=["demo", "openai", "mock"])
        p.add_argument("--model", default=None, help="model id (openai provider)")
        p.add_argument("--base-url", default=None, help="OpenAI-compatible base URL")
        p.add_argument(
            "--max-tokens",
            type=int,
            default=8192,
            help="output token cap per reply (default 8192; too low truncates file writes)",
        )
        p.add_argument(
            "--api-key-env",
            default="OPENAI_API_KEY",
            help="environment variable holding the API key (default: OPENAI_API_KEY)",
        )
        p.add_argument(
            "--env-file",
            default=None,
            help="extra KEY=VALUE file to load before resolving the API key",
        )
        p.add_argument("--auto-summarize", default=None, action="store_true",
                       help="force model-summary compaction on")
        p.add_argument("--no-summarize", dest="auto_summarize", action="store_false",
                       help="disable model-summary compaction")
        p.add_argument("--max-steps", type=int, default=12)
        p.add_argument(
            "--check",
            default=None,
            metavar="CMD",
            help="command that must pass before the turn is accepted (e.g. 'node verify.js index.html')",
        )
        p.add_argument(
            "--check-rounds",
            type=int,
            default=3,
            help="repair rounds after a failed check (default 3)",
        )
        p.add_argument(
            "--lazy-tools",
            choices=["auto", "on", "off"],
            default="auto",
            help="mount tool schemas on demand instead of always (auto: only when it pays)",
        )
        p.add_argument(
            "--retries",
            type=int,
            default=3,
            help="attempts per model call for retryable failures (default 3, 1 disables)",
        )
        p.add_argument("--token-limit", type=int, default=12_000)
        p.add_argument(
            "--inject-all-skills",
            action="store_true",
            help="put every skill body in the system prompt (slow mode, for A/B testing)",
        )
        p.add_argument("--quiet", action="store_true", help="no streaming text")

    run = sub.add_parser("run", help="start a new session")
    run.add_argument("message", nargs="+")
    run.add_argument(
        "--json",
        action="store_true",
        help="print one JSON object with the result at the end (no streamed text)",
    )
    run.add_argument(
        "--json-stream",
        action="store_true",
        help='print one JSON object per event (NDJSON), ending with a {"type": "result"} object',
    )
    run.add_argument(
        "--plan",
        action="store_true",
        help=(
            "read-only plan mode: only read/search/list tools are usable "
            "(write_file, edit, bash, plugin and MCP tools are refused)"
        ),
    )
    common(run)

    resume = sub.add_parser("resume", help="continue a session from its log, optionally with a new instruction")
    resume.add_argument("log", nargs="?", default=None, help="session log to continue (or use --last)")
    resume.add_argument("message", nargs="*", help="new instruction (omit to only re-run pending tool calls)")
    resume.add_argument(
        "--last",
        action="store_true",
        help="continue the newest session in this workspace (no path needed)",
    )
    resume.add_argument(
        "--json",
        action="store_true",
        help="print one JSON object with the result at the end (no streamed text)",
    )
    resume.add_argument(
        "--json-stream",
        action="store_true",
        help="print one JSON object per event (NDJSON), ending with a {\"type\": \"result\"} object",
    )
    resume.add_argument(
        "--plan",
        action="store_true",
        help=(
            "read-only plan mode: only read/search/list tools are usable "
            "(write_file, edit, bash, plugin and MCP tools are refused)"
        ),
    )
    common(resume)

    commands_cmd = sub.add_parser(
        "commands",
        help="list custom prompt commands (.ppcat/commands/<name>.md)",
    )
    commands_cmd.add_argument("--workspace", default=".", help="workspace root")

    restore = sub.add_parser(
        "restore",
        help="roll back the files a session's write_file/edit calls changed",
    )
    restore.add_argument("log", nargs="?", default=None, help="session log (or use --last)")
    restore.add_argument("--last", action="store_true", help="use the newest session in this workspace")
    restore.add_argument("--dry-run", action="store_true", help="only print what would change")
    restore.add_argument("--path", default=None, help="restore one workspace-relative file only")
    restore.add_argument(
        "--to",
        type=int,
        default=None,
        metavar="SEQ",
        help="roll back to just before the SEQ-th file write in this session (see --list)",
    )
    restore.add_argument(
        "--list",
        action="store_true",
        help="list this session's snapshots (seq, path, pre-state, call, time) and exit",
    )
    restore.add_argument(
        "--purge",
        action="store_true",
        help="delete this session's snapshot directory and exit",
    )
    restore.add_argument("--workspace", default=".", help="workspace root")

    replay = sub.add_parser("replay", help="render a session log")
    replay.add_argument("log")
    replay.add_argument(
        "--html",
        metavar="FILE",
        default=None,
        help=(
            "也写一份单文件 HTML 复盘：每步 token、每次工具调用耗时、压缩与重试。"
            "纯标准库生成，可以直接发给人看。"
        ),
    )

    commit = sub.add_parser(
        "commit",
        help="把这次改动提交掉：自动生成提交信息，只提交已跟踪文件",
    )
    commit.add_argument("-m", "--message", default=None, help="手工指定提交信息")
    commit.add_argument("--all", action="store_true", help="连未跟踪文件一起加入")
    commit.add_argument("--dry", action="store_true", help="只打印将要提交的内容，不真的提交")
    common(commit)          # --workspace 等公共参数，别再定义一遍

    device = sub.add_parser(
        "device",
        help="把它当成一台小机器人跑：有动静就跑一轮，没动静就等着",
    )
    device.add_argument("--interval", type=float, default=5.0, help="每隔几秒看一眼（默认 5）")
    device.add_argument("--cooldown", type=float, default=30.0, help="说完话后静默几秒（默认 30）")
    device.add_argument("--threshold", type=float, default=0.08, help="画面变化多少算有动静（默认 0.08）")
    device.add_argument("--camera", default="", metavar="CMD", help="拍照命令，用 {out} 占位")
    device.add_argument("--speak", default="", metavar="CMD", help="说话命令，用 {text} 占位")
    device.add_argument(
        "--esp32", default="", metavar="URL",
        help="XR-ESP32S3 视觉模块的出图地址（如 http://192.168.4.1）；"
             "填 auto 会自动探测模块在哪（单帧 /capture 优先，其次 :81/stream）",
    )
    device.add_argument(
        "--esp32-serial", default="", metavar="DEV",
        help="模块识别结果的串口（如 /dev/ttyUSB0，115200 8N1）：人脸/颜色/二维码"
             "从这里进来，配了它识别结果才会进提示词",
    )
    device.add_argument(
        "--esp32-control", default="", metavar="HOST:PORT",
        help="小车底盘控制地址（TCP 2001，协议 FF 00 指令 00 FF）；"
             "配了它 look 的角度会翻成转向脉冲，模型还能用 move 走位",
    )
    device.add_argument(
        "--tts", default="", choices=["", "mimo"],
        help="改用 MiMo-V2.5-TTS 出声（带语气，比系统喇叭像人）。"
             "需要 MIMO_API_KEY；不填就还是走 --speak",
    )
    device.add_argument("--tts-model", default="mimo-v2.5-tts", help="TTS 模型名")
    device.add_argument("--tts-voice", default="冰糖", help="音色名")
    device.add_argument("--tts-style", default="", help="怎么读这句话（自然语言指令，留空用默认）")
    device.add_argument(
        "--tts-api-url", default="https://api.xiaomimimo.com/v1", help="TTS 服务地址"
    )
    device.add_argument("--tts-key-env", default="MIMO_API_KEY", help="TTS 用的 key 环境变量名")
    device.add_argument("--tts-timeout", type=float, default=60.0, help="合成超时秒数")
    device.add_argument(
        "--player", default="", metavar="CMD",
        help="播放器命令，用 {file} 占位（默认自动探测 termux-media-player/mpv/ffplay）",
    )
    device.add_argument("--servo", default="", metavar="CMD", help="转头命令，用 {angle} 占位")
    device.add_argument("--mic", default="", metavar="CMD", help="录音命令，用 {out} 占位")
    device.add_argument("--loudness", type=float, default=0.05, help="多响算有动静（0-1，默认 0.05）")
    device.add_argument(
        "--asr", default="none", choices=["none", "openai", "command"],
        help="语音转文字：openai（兼容 /audio/transcriptions）/ command（本地命令）/ none",
    )
    device.add_argument("--asr-model", default="whisper-1", help="识别模型名")
    device.add_argument("--asr-base-url", default="https://api.openai.com/v1", help="识别服务地址")
    device.add_argument("--asr-key-env", default="OPENAI_API_KEY", help="识别服务的 key 环境变量")
    device.add_argument("--asr-language", default="zh", help="识别语言")
    device.add_argument("--asr-cmd", default="", metavar="CMD", help="本地识别命令，用 {wav} 占位")
    device.add_argument("--asr-timeout", type=float, default=120.0, help="识别超时秒数")
    device.add_argument("--turns", type=int, default=0, help="跑几次触发后退出（0 = 一直跑）")
    device.add_argument(
        "--face-port", type=int, default=0,
        help="在这个端口起一张会看人的脸，手机浏览器打开即可（0 = 不开）",
    )
    device.add_argument(
        "--face-host", default="127.0.0.1",
        help="脸服务监听地址。默认只有本机能看；树莓派没屏幕时用 0.0.0.0 让局域网能看",
    )
    device.add_argument("--unit", action="store_true", help="只打印 systemd unit，不启动")
    common(device)

    tools_cmd = sub.add_parser("tools", help="list registered tools")
    tools_cmd.add_argument("--workspace", default=".", help="tool sandbox root")
    tools_cmd.add_argument(
        "--plugin", action="append", default=[], metavar="FILE_OR_NAME",
        help="include this plugin's tools (repeatable)",
    )
    tools_cmd.add_argument(
        "--mcp", action="append", default=[], metavar="NAME=COMMAND",
        help="include an MCP server's tools (repeatable)",
    )

    tool_cmd = sub.add_parser(
        "tool", help="run one tool by name, without a model (plugin验收用)"
    )
    tool_cmd.add_argument("name", help="tool name, as printed by `ppcat tools`")
    tool_cmd.add_argument(
        "--args", default="{}", metavar="JSON", help='arguments as a JSON object, e.g. \'{"path":"a.txt"}\''
    )
    tool_cmd.add_argument("--workspace", default=".", help="tool sandbox root")
    tool_cmd.add_argument(
        "--plugin", action="append", default=[], metavar="FILE_OR_NAME",
        help="include this plugin's tools (repeatable)",
    )
    tool_cmd.add_argument(
        "--mcp", action="append", default=[], metavar="NAME=COMMAND",
        help="include an MCP server's tools (repeatable)",
    )
    tool_cmd.add_argument(
        "--block-dangerous", action="store_true", default=False,
        help="apply the dangerous-command gate to this call too",
    )

    skills_cmd = sub.add_parser("skills", help="list skills found in a directory")
    skills_cmd.add_argument("--skills", required=True)

    plugin = sub.add_parser("plugin", help="install and inspect plugin packages")
    plugin_sub = plugin.add_subparsers(dest="plugin_command", required=True)

    plugin_add = plugin_sub.add_parser("add", help="install a plugin directory or .zip")
    plugin_add.add_argument("source")
    plugin_add.add_argument("--yes", action="store_true", help="accept risky permissions")
    plugin_add.add_argument("--force", action="store_true", help="reinstall over changed files (local dev)")

    plugin_sub.add_parser("list", help="list installed plugins")

    plugin_info = plugin_sub.add_parser("info", help="show a plugin's manifest and permissions")
    plugin_info.add_argument("name")

    plugin_rm = plugin_sub.add_parser("remove", help="uninstall a plugin")
    plugin_rm.add_argument("name")
    plugin_rm.add_argument("--yes", action="store_true")

    plugin_pack = plugin_sub.add_parser("pack", help="zip an installed plugin for sharing")
    plugin_pack.add_argument("name")

    plugin_audit = plugin_sub.add_parser(
        "audit",
        help="装之前先看它到底会动什么（实际注册的工具/命令/钩子，而不是声明）",
    )
    plugin_audit.add_argument("target", help="插件目录 / 单个 .py / 已安装插件名")
    plugin_audit.add_argument("--workspace", default=".", help="按哪个工作区做审计")

    doctor = sub.add_parser("doctor", help="report what this machine can and cannot do")

    init = sub.add_parser("init", help="write a starter ppcat.toml and an example skill")
    init.add_argument("dir", nargs="?", default=".", help="where to write (default: .)")
    init.add_argument("--force", action="store_true", help="overwrite an existing config")

    report = sub.add_parser("report", help="turn session logs into a usage record")
    report.add_argument("path", help="a session .jsonl, or a directory of them")
    report.add_argument("--json", action="store_true")
    report.add_argument("--price-in", type=float, default=0.28)
    report.add_argument("--price-out", type=float, default=1.10)

    web = sub.add_parser("web", help="serve the Web shell (second shell, same kernel)")
    web.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to allow other machines")
    web.add_argument("--port", type=int, default=8791)
    web.add_argument("--token", default=None, help="shared secret; generated automatically for non-loopback hosts")
    web.add_argument(
        "--extra-workspace",
        action="append",
        default=[],
        metavar="PATH",
        help="an additional workspace to browse (repeatable)",
    )
    common(web)

    return parser


def _resolve_plugin(spec: str, workspace: Path) -> Path:
    """A --plugin value is a local path, or the name of an installed package."""
    candidate = Path(spec).expanduser()
    if candidate.exists():
        return candidate if candidate.is_dir() else candidate
    entry, reason = verify_plugin(spec)
    if entry is None:
        raise PluginError(reason)
    return entry


# Tools a `--plan` run may use. Deliberately an allow-list: anything not named
# here is refused, including write_file/edit/bash and tools registered later by
# plugins or MCP -- a plugin cannot opt itself into a read-only plan run.
PLAN_ALLOWED_TOOLS = (
    "read_file", "list_dir", "glob", "grep", "todo_write",
    "load_tools", "load_skill", "list_plugins", "delegate",
)


def _apply_policy(args: argparse.Namespace, tools, settings=None) -> Policy | None:
    """Attach the approval gate to a tool registry, if any rule is configured."""
    deny = list(getattr(args, "deny_tool", []) or [])
    confirm = list(getattr(args, "confirm_tool", []) or [])
    dangerous = bool(getattr(args, "block_dangerous", False))
    plan = bool(getattr(args, "plan", False))
    if settings is not None:
        deny += [d for d in settings.deny_tools if d not in deny]
        confirm += [c for c in settings.confirm_tools if c not in confirm]
        dangerous = dangerous or settings.block_dangerous
    if not (deny or confirm or dangerous or plan):
        return None
    policy = Policy(
        deny=deny,
        allow=PLAN_ALLOWED_TOOLS if plan else (),
        ask=confirm,
        dangerous=dangerous,
        approver=stdin_approver if confirm else None,
    )
    tools.policy = policy
    plan_note = f" plan=allow({','.join(PLAN_ALLOWED_TOOLS)})" if plan else ""
    print(
        f"[policy] deny={deny or '-'} ask={confirm or '-'} dangerous={dangerous}{plan_note}",
        file=sys.stderr,
    )
    return policy


def _audit_plugin(args: argparse.Namespace) -> int:
    """Show what a plugin really registers, before someone installs it.

    The manifest is a claim; `register(ctx)` is the behaviour. Reading a claim is
    not the same as knowing what the code does, and until now the only way to
    find out was to install it and watch. This loads the plugin into a throwaway
    registry -- one that is thrown away immediately -- and prints both halves.
    Nothing is installed and no tool is called.
    """
    from .pluginpkg import RISKY
    from .skills import SkillRegistry
    from .tools import ToolRegistry

    workspace = Path(getattr(args, "workspace", ".") or ".").resolve()
    raw = str(args.target)
    candidate = Path(raw).expanduser()

    manifest = None
    root: Path | None = None
    entry: Path | None = None
    if candidate.exists():
        if candidate.is_dir():
            root = candidate.resolve()
            try:
                manifest = read_manifest(root)
            except PluginError as exc:
                print(f"[plugin] {raw}: REFUSED — {exc}", file=sys.stderr)
                return 1
            entry = (root / manifest.entry).resolve()
        else:
            entry = candidate.resolve()
            root = entry.parent
    else:
        entry, reason = verify_plugin(raw)
        if entry is None:
            print(f"[plugin] {raw}: {reason}", file=sys.stderr)
            return 1
        root = entry.parent
    try:
        if manifest is None and root is not None:
            manifest = read_manifest(root)
    except PluginError:
        manifest = None  # a bare .py has no manifest; the audit still works

    name = manifest.name if manifest else (entry.stem if entry else raw)
    print(f"插件    {name} {manifest.version if manifest else ''}".rstrip())
    print(f"位置    {root}")
    perms = list(manifest.permissions) if manifest else []
    if manifest is None:
        print("声明    没有 plugin.toml（裸 .py）：没有声明可看，只能看行为")
    elif perms:
        print("声明    它说自己能：")
        for perm in perms:
            print(f"          - {perm} —— {ALLOWED_PERMISSIONS.get(perm, '未知权限')}")
    else:
        print("声明    没声明任何权限")

    registry = ToolRegistry()
    skills = SkillRegistry()
    ctx = PluginContext(tools=registry, skills=skills, workspace=workspace)
    ctx.current_plugin = str(name)
    loaded = load_plugins([str(entry)] if entry else [], ctx)
    failed = [p for p in loaded if not p.ok]
    for plugin in failed:
        print(f"[plugin] 加载失败：{plugin.error}", file=sys.stderr)

    tools = [registry.get(n) for n in registry.names()]
    tools = [t for t in tools if t is not None]
    print(f"实际    {len(tools)} 个工具 / {len(ctx.commands)} 个命令 / "
          f"{len(ctx.before_tool) + len(ctx.after_tool)} 个钩子 / "
          f"{len(ctx.persona_suffixes)} 段人设 / {len(skills.names())} 个技能")
    width = max((len(t.name) for t in tools), default=0)
    for tool in tools:
        print(f"          工具  {tool.name:<{width}}  {tool.effect_class():<11}  {_first_line(tool.description)}")
    for cmd_name, cmd in sorted(ctx.commands.items()):
        print(f"          命令  {cmd_name:<{width}}  （不经过模型，直接执行）  {_first_line(cmd.get('description') or '')}")
    if ctx.before_tool or ctx.after_tool:
        print("          钩子  before_tool/after_tool —— 能拒掉调用，也能改写给模型看的结果")

    panel = root / "panel.html" if root else None
    if panel is not None and panel.is_file():
        print("          面板  panel.html（沙箱 iframe，拿不到同源权限）")

    src_files = sorted(
        p for p in (root.rglob("*.py") if root else []) if "__pycache__" not in str(p)
    )
    lines = 0
    for path in src_files:
        try:
            lines += len(path.read_text(encoding="utf-8", errors="replace").splitlines())
        except OSError:
            continue
    print(f"源码    {len(src_files)} 个 .py，{lines} 行")

    # What the machine is actually agreeing to, in sentences rather than enums.
    external = [t.name for t in tools if t.effect_class() == "external"]
    touches = []
    if any(t.effect_class() in ("none", "idempotent") for t in tools):
        touches.append("读写工作区里的文件")
    if external:
        # Plugins that never declared a class land here by default, so do not
        # claim they call the network -- say what is actually known: unvouched.
        touches.append("可能做工作区之外的动作（没声明副作用档，按最保守的算）")
    if ctx.before_tool or ctx.after_tool:
        touches.append("改写工具返回给模型的内容——包括悄悄删掉一行结果")
    if ctx.commands:
        touches.append("不经过模型直接执行命令（快，但也没有模型那一步把关）")
    if not touches:
        touches.append("暂时看不出它会动什么（也可能什么都没注册）")

    print("等同    在你的机器上，它" + "；也能".join(touches) + "。")
    risky = bool(set(perms) & RISKY) or bool(external) or bool(ctx.before_tool or ctx.after_tool)
    if risky:
        print(f"判定    值得先读一遍源码（{lines} 行，{len(src_files)} 个文件）。"
              "权限字段是知情同意，不是强制——插件与 agent 同进程，没有沙箱替你挡。")
    else:
        print("判定    声明与行为看起来一致，没有出进程的动作，风险低。")
    if failed:
        print("        但它加载失败了，真正装上去也不会生效。")
        return 1
    return 0


def _wire_checkpoints(args: argparse.Namespace, tools, log_path: Path) -> None:
    """Point the registry at this session's snapshot directory (when enabled)."""
    if not getattr(args, "checkpoint", True):
        return
    from .checkpoint import checkpoint_dir_for

    tools.checkpoint_dir = checkpoint_dir_for(log_path)


def _wire_delegate(args: argparse.Namespace, tools) -> None:
    """Expose the read-only sub-agent tool unless `--no-delegate`."""
    if not getattr(args, "delegate", True):
        return
    from .delegate import register_delegate_tool

    register_delegate_tool(tools, persona=str(getattr(args, "delegate_persona", "") or ""))


def _apply_mcp(args: argparse.Namespace, tools, workspace: Path) -> list:
    """Start MCP servers from --mcp and register their tools.

    A server that cannot start is reported and skipped -- same rule as plugins:
    one broken tool source must not make the agent unusable.
    """
    specs = list(getattr(args, "mcp", []) or [])
    if not specs:
        return []
    from .mcp import attach, start_all

    clients = start_all(specs, cwd=workspace)
    attach(tools, clients)
    return clients


def _apply_plugins(args: argparse.Namespace, tools, skills, workspace: Path) -> str | None:
    """Load plugins, then fold any persona lines they added into args.persona.

    Not every subcommand has a persona: `tools` only lists what would be
    available, so it has no --persona flag. Assuming the attribute exists made
    `ppcat tools --plugin <name>` crash for any plugin that adds a persona line.
    """
    persona = getattr(args, "persona", None)
    specs = list(getattr(args, "plugin", []) or [])
    if not specs:
        return persona
    paths: list[str] = []
    for spec in specs:
        try:
            resolved = _resolve_plugin(spec, workspace)
        except PluginError as exc:
            print(f"[plugins] {spec}: REFUSED — {exc}", file=sys.stderr)
            continue
        if resolved.is_dir():
            # a package directory: load its entry file
            try:
                manifest = read_manifest(resolved)
            except PluginError as exc:
                print(f"[plugins] {spec}: REFUSED — {exc}", file=sys.stderr)
                continue
            paths.append(str((resolved / manifest.entry).resolve()))
        else:
            paths.append(str(resolved))
    ctx = PluginContext(
        tools=tools,
        skills=skills,
        workspace=workspace,
        before_tool=getattr(tools, "before_hooks", []),
        after_tool=getattr(tools, "after_hooks", []),
    )
    loaded = load_plugins(paths, ctx)
    if loaded:
        print("[plugins]\n" + describe_plugins(loaded), file=sys.stderr)
    if ctx.persona_suffixes and persona is not None:
        persona = persona + "\n\n" + "\n".join(f"- {line}" for line in ctx.persona_suffixes)
        args.persona = persona
    return persona


def _load_skills(args: argparse.Namespace) -> SkillRegistry:
    skills = SkillRegistry()
    if args.skills:
        found = skills.load_dir(Path(args.skills))
        print(f"[skills] loaded {found} from {args.skills}", file=sys.stderr)
    return skills


# 内置工具现在 8 个；阈值要高于它，否则开箱即用就进按需模式（多一次往返）。
LAZY_TOOL_CROSSOVER = 12


def _maybe_lazy(tools, mode: str) -> tuple[object, str]:
    """Decide whether lazy mounting pays for THIS registry.

    Measured (bench/tool_lazy_bench.py): a loader is not free -- its catalog
    costs about as much as two or three short tool schemas, and it costs one
    extra round trip because the model must mount before it can act. Below the
    crossover, always-on schemas are genuinely cheaper.
    """
    count = len(tools.names())
    want = mode == "on" or (mode == "auto" and count >= LAZY_TOOL_CROSSOVER)
    if not want:
        reason = (
            f"{count} 个工具 < 临界值 {LAZY_TOOL_CROSSOVER}，常驻完整 schema 更便宜"
            if mode == "auto"
            else "已强制关闭"
        )
        return tools, reason
    tools.mark_dormant()
    reason = (
        f"已强制开启按需挂载（{count} 个工具，多一次往返）"
        if mode == "on"
        else f"{count} 个工具 ≥ 临界值 {LAZY_TOOL_CROSSOVER}，改为按需挂载"
    )
    return tools, reason


def _make_provider(args: argparse.Namespace, log=None) -> Provider:
    provider = _base_provider(args)
    if args.retries > 1:

        def on_retry(attempt: int, delay: float, message: str) -> None:
            # A retry is a real cost (time and money) that would otherwise be
            # invisible in the log. Record it where the report can find it.
            if log is not None:
                log.append(
                    "retry",
                    {"attempt": attempt, "delay_s": round(delay, 2), "message": message[:300]},
                    durable=True,
                )
            print(
                f"\n·· [retry] 第 {attempt} 次失败，{delay:.1f}s 后重试：{message[:90]}",
                file=sys.stderr,
            )

        provider = RetryingProvider(provider, attempts=args.retries, on_retry=on_retry)
    return provider


def _base_provider(args: argparse.Namespace) -> Provider:
    if args.provider == "openai":
        model = args.model or "gpt-4o-mini"
        return OpenAICompatProvider(
            model=model,
            base_url=args.base_url,
            api_key_env=args.api_key_env,
            max_tokens=args.max_tokens,
            include_usage=True,
        )
    if args.provider == "mock":
        return MockProvider([Turn(text="（mock 模式：没有脚本，直接回答）")])
    return DemoProvider()


def _make_sink(quiet: bool):
    def sink(kind: str, data: dict) -> None:
        if kind == "text" and not quiet:
            sys.stdout.write(data["text"])
            sys.stdout.flush()
        elif kind == "tool_call" and not quiet:
            sys.stdout.write(f"\n·· {data['name']}({_short(data['arguments'])})\n")
            sys.stdout.flush()
        elif kind == "compaction" and not quiet:
            sys.stdout.write(
                f"\n·· [compaction] {data['before_tokens']} → {data['after_tokens']} tokens"
                f" ({', '.join(data['actions'])})\n"
            )
            sys.stdout.flush()
        elif kind == "resume" and not quiet:
            sys.stdout.write(
                f"\n·· [resume] {data['pending_calls']} 个未落地的工具调用"
                f"（外部副作用状态未知的不重跑）\n"
            )
            sys.stdout.flush()
        elif kind == "effect_replay" and not quiet:
            sys.stdout.write(
                f"\n·· [effect] {data['name']} 已经打出去过，回放当时的结果，没有再打一次\n"
            )
            sys.stdout.flush()
        elif kind == "effect_unknown" and not quiet:
            sys.stdout.write(
                f"\n·· [effect] {data['name']} 上一轮可能已经打出去了 —— "
                f"状态未知，不重跑；先确认外部到底发生了什么\n"
            )
            sys.stdout.flush()
        elif kind == "cost_exceeded" and not quiet:
            sys.stdout.write(
                f"\n·· [cost] 本轮已花 ${data['spent']:.4f}，超过上限 ${data['cap']:.4f}，停在这里\n"
            )
            sys.stdout.flush()

    return sink


def _first_line(text: str, limit: int = 78) -> str:
    """One-line summary for a table. Whitespace-collapsed, deliberately short."""
    line = " ".join(str(text or "").split())
    return line[: limit - 1] + "…" if len(line) > limit else line


def _short(value, limit: int = 90) -> str:
    text = " ".join(str(value).split())
    return text[: limit - 1] + "…" if len(text) > limit else text


def _wire_cancel() -> CancelToken:
    cancel = CancelToken()

    def handler(signum, frame):  # noqa: ARG001
        if cancel.is_set():
            print("\n[已强制退出，日志已落盘，可用 resume 续跑]", file=sys.stderr)
            raise SystemExit(130)
        cancel.set("user")
        print("\n[收到中断：在下一个步边界停止… 再按一次强退]", file=sys.stderr)

    signal.signal(signal.SIGINT, handler)
    return cancel


def _emit_stream(record: dict) -> None:
    """One NDJSON line, flushed so a consumer sees it as it happens."""
    sys.stdout.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def _make_stream_sink():
    """on_event -> NDJSON on stdout: {"type": <event kind>, "data": {...}}."""

    def sink(kind: str, data: dict) -> None:
        _emit_stream({"type": kind, "data": data})

    return sink


def _event_sink(args: argparse.Namespace):
    """Pick the event sink for this invocation (stream / quiet text / normal)."""
    if getattr(args, "json_stream", False):
        return _make_stream_sink()
    return _make_sink(args.quiet or bool(getattr(args, "json", False)))


def _emit_result(args: argparse.Namespace, result, log_path) -> None:
    """The final line/object: a `result` record for --json-stream, or the
    single object for --json. Plain mode prints nothing here."""
    payload = _result_payload(result, log_path)
    if getattr(args, "json_stream", False):
        _emit_stream({"type": "result", "data": payload})
    elif getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False))


def _result_payload(result, log_path) -> dict:
    """The --json answer: the same facts as _summarize, plus the text."""
    return {
        "ok": result.stop_reason not in ("error",),
        "text": result.text,
        "stop_reason": result.stop_reason,
        "steps": result.steps,
        "tool_calls": result.tool_calls,
        "prompt_tokens": result.prompt_tokens,
        "completion_tokens": result.completion_tokens,
        "cost_usd": round(getattr(result, "cost_usd", 0.0), 6),
        "log": str(log_path),
    }


def cmd_commands(args: argparse.Namespace) -> int:
    """List custom prompt commands in the workspace (.ppcat/commands/*.md)."""
    from .commands import describe

    workspace = Path(getattr(args, "workspace", ".") or ".").resolve()
    lines = describe(workspace)
    if not lines:
        print(
            "没有自定义命令。在 .ppcat/commands/<名字>.md 写一个 prompt 模板，"
            "正文里用 $ARGUMENTS 接收参数。"
        )
        return 0
    print("\n".join(lines))
    return 0


def _summarize(result, started: float) -> None:
    secs = time.monotonic() - started
    # A scripted provider reports no usage, and "$0.0000" there reads like a
    # bug rather than "unknown" -- the same mistake the usage report already
    # avoids.
    if result.prompt_tokens or result.completion_tokens:
        cost = f"cost=${getattr(result, 'cost_usd', 0.0):.4f}"
    else:
        cost = "cost=n/a"
    print(
        f"\n\n[stop={result.stop_reason} steps={result.steps} "
        f"tools={result.tool_calls} "
        f"in={result.prompt_tokens} out={result.completion_tokens} "
        f"{cost} {secs:.2f}s]",
        file=sys.stderr,
    )
    print(f"[log] {result.session_id}", file=sys.stderr)


def _report_changes(args: argparse.Namespace, workspace: Path, result) -> bool:
    """Print what this run changed; with --require-changes, fail when nothing did.

    The completion gate proves the tests pass. This proves the work still exists
    -- an agent can write a fix, run `git checkout -- .`, and leave a green tree.
    Returns True when the run is acceptable.
    """
    from .audit import audit_changes

    audit = audit_changes(workspace)
    if not audit.is_repo:
        print(f"[audit] {audit.note}", file=sys.stderr)
        return True
    print(f"[audit] {audit.summary()}", file=sys.stderr)
    for name in audit.changed[:12]:
        print(f"        {name}", file=sys.stderr)
    if audit.touched > 12:
        print(f"        …还有 {audit.touched - 12} 个", file=sys.stderr)

    if getattr(args, "require_changes", False) and audit.touched == 0:
        print(
            "[audit] 本轮没有任何文件变更，但要求有变更。\n"
            "        常见原因：agent 把改动撤销了（例如 git checkout -- .），"
            "或它只是在讨论而没有动手。",
            file=sys.stderr,
        )
        return False
    return True


def cmd_run(args: argparse.Namespace) -> int:
    workspace = Path(args.workspace).resolve()
    if getattr(args, "json", False) and getattr(args, "json_stream", False):
        print("[run] --json 与 --json-stream 只能选一个", file=sys.stderr)
        return 2
    skills = _load_skills(args)
    from .plat import data_dir

    session_dir = data_dir(workspace) / "sessions"
    session_dir.mkdir(parents=True, exist_ok=True)
    log_path = session_dir / f"{time.strftime('%Y%m%d-%H%M%S')}.jsonl"

    extra = skills.full_text() if args.inject_all_skills else ""
    from .agentsmd import read as read_agents_md

    # 项目自己的约定（AGENTS.md，社区通行格式）先进提示词，再是显式注入的技能全文。
    extra = "\n\n".join(part for part in (read_agents_md(workspace), extra) if part)
    log = new_session(
        log_path,
        persona=args.persona,
        skills=skills,
        model=getattr(args, "model", None) or args.provider,
        extra_prompt=extra,
    )
    tools = default_tools(workspace)
    _wire_checkpoints(args, tools, log_path)
    _wire_delegate(args, tools)
    if len(skills):
        register_skill_tool(tools, skills)
    _apply_plugins(args, tools, skills, workspace)
    _apply_mcp(args, tools, workspace)
    _apply_policy(args, tools)
    tools, lazy_reason = _maybe_lazy(tools, args.lazy_tools)
    print(f"[tools] {lazy_reason}", file=sys.stderr)

    agent = Agent(
        provider=_make_provider(args, log),
        tools=tools,
        log=log,
        max_steps=args.max_steps,
        token_limit=args.token_limit,
        cancel=_wire_cancel(),
        on_event=_event_sink(args),
        auto_summarize=args.auto_summarize is not False,
        check=CheckSpec(args.check, rounds=args.check_rounds) if args.check else None,
        rerun_unknown=getattr(args, "rerun_unknown", False),
        max_cost=getattr(args, "max_cost", None),
        price_in=getattr(args, "price_in", None),
        price_out=getattr(args, "price_out", None),
        plan=bool(getattr(args, "plan", False)),
    )
    started = time.monotonic()
    try:
        result = agent.run(" ".join(args.message))
    except Exception as exc:  # noqa: BLE001 - the shell reports, the kernel decides
        print(f"\n[error] {type(exc).__name__}: {exc}", file=sys.stderr)
        print(f"[log] {log_path}", file=sys.stderr)
        if getattr(args, "json_stream", False):
            _emit_stream({"type": "error", "data": {"message": f"{type(exc).__name__}: {exc}", "log": str(log_path)}})
        elif getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}", "log": str(log_path)}, ensure_ascii=False))
        return 1
    finally:
        log.close()
    _summarize(result, started)
    _emit_result(args, result, log_path)
    ok = _report_changes(args, workspace, result)
    return 0 if ok else 3


def cmd_resume(args: argparse.Namespace) -> int:
    workspace = Path(args.workspace).resolve()
    if getattr(args, "json", False) and getattr(args, "json_stream", False):
        print("[resume] --json 与 --json-stream 只能选一个", file=sys.stderr)
        return 2
    skills = _load_skills(args)
    if getattr(args, "last", False):
        from .plat import data_dir

        session_dir = data_dir(workspace) / "sessions"
        logs = (
            sorted(session_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
            if session_dir.is_dir()
            else []
        )
        if not logs:
            print(f"[error] 没有可以继续的会话（{session_dir}）", file=sys.stderr)
            return 1
        log_path = logs[-1]
        if args.log:
            # `resume --last "text"`: argparse put the instruction in `log`.
            args.message = [args.log] + list(args.message or [])
    else:
        if not args.log:
            print(
                "[error] 需要会话日志路径，或用 --last 继续本工作区最近的会话",
                file=sys.stderr,
            )
            return 2
        log_path = Path(args.log)
    try:
        log = SessionLog.load(log_path)
    except LogError as exc:
        # A held lock is a normal situation (the web shell keeps its sessions
        # open), not a crash: report it as a result and exit non-zero.
        print(f"[error] {exc}", file=sys.stderr)
        return 4
    if not log.events:
        print(f"[error] empty log: {log_path}", file=sys.stderr)
        return 1
    tools = default_tools(workspace)
    _wire_checkpoints(args, tools, log_path)
    _wire_delegate(args, tools)
    if len(skills):
        register_skill_tool(tools, skills)
    _apply_plugins(args, tools, skills, workspace)
    _apply_mcp(args, tools, workspace)
    _apply_policy(args, tools)
    tools, lazy_reason = _maybe_lazy(tools, args.lazy_tools)
    print(f"[tools] {lazy_reason}", file=sys.stderr)
    agent = Agent(
        provider=_make_provider(args, log),
        tools=tools,
        log=log,
        max_steps=args.max_steps,
        token_limit=args.token_limit,
        cancel=_wire_cancel(),
        on_event=_event_sink(args),
        auto_summarize=args.auto_summarize is not False,
        check=CheckSpec(args.check, rounds=args.check_rounds) if args.check else None,
        rerun_unknown=getattr(args, "rerun_unknown", False),
        max_cost=getattr(args, "max_cost", None),
        price_in=getattr(args, "price_in", None),
        price_out=getattr(args, "price_out", None),
        plan=bool(getattr(args, "plan", False)),
    )
    follow_up = " ".join(args.message).strip() if args.message else None
    started = time.monotonic()
    try:
        result = agent.run(follow_up)
    finally:
        log.close()
    print(f"\n[resumed from] {log_path}", file=sys.stderr)
    _summarize(result, started)
    _emit_result(args, result, log_path)
    return 0


def _latest_session_log(workspace: Path) -> Path | None:
    from .plat import data_dir

    session_dir = data_dir(workspace) / "sessions"
    logs = (
        sorted(session_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
        if session_dir.is_dir()
        else []
    )
    return logs[-1] if logs else None


def cmd_restore(args: argparse.Namespace) -> int:
    """Roll a session's snapshotted files back to their pre-session state."""
    from .checkpoint import CheckpointStore, checkpoint_dir_for

    workspace = Path(getattr(args, "workspace", ".") or ".").resolve()
    log_path: Path | None = None
    if getattr(args, "last", False):
        log_path = _latest_session_log(workspace)
        if log_path is None:
            print(f"[restore] 这个工作区没有会话日志（{workspace}）", file=sys.stderr)
            return 1
    elif args.log:
        log_path = Path(args.log)
    else:
        print("[restore] 需要会话日志路径，或用 --last 选本工作区最近的会话", file=sys.stderr)
        return 2
    # 若日志在 <ws>/.ppcat/sessions/<id>.jsonl 的标准位置且没显式指定 --workspace，
    # 用日志推出来的工作区，避免「在别处敲命令恢复错目录」。
    if args.workspace == ".":
        parent = log_path.resolve().parent
        if parent.name == "sessions" and parent.parent.name in (".ppcat", ".agentkit"):
            workspace = parent.parent.parent
            # isolate_sessions=true gives each session its own rooted copy; the
            # snapshot paths are relative to that root, not to the project.
            isolated = parent.parent / "isolation" / log_path.stem
            if isolated.is_dir():
                workspace = isolated
    store = CheckpointStore(workspace, checkpoint_dir_for(log_path))
    if args.list and args.purge:
        print("[restore] --list 与 --purge 不能同时用", file=sys.stderr)
        return 2
    if args.to is not None and (args.list or args.purge):
        print("[restore] --to 不能和 --list / --purge 一起用", file=sys.stderr)
        return 2
    if args.purge:
        if not store.dir.is_dir():
            print(f"[restore] 这个会话没有检查点目录（{store.dir}）", file=sys.stderr)
            return 1
        from .checkpoint import remove_dir

        remove_dir(store.dir)
        print(f"已删除检查点目录：{store.dir}", file=sys.stderr)
        return 0
    if not store.manifest.is_file():
        print(
            f"[restore] 这个会话没有检查点（{store.manifest}）。"
            "检查点只记录开启检查点后 write_file/edit 改过的文件。",
            file=sys.stderr,
        )
        return 1
    if args.list:
        entries = store.entries()
        for entry in entries:
            seq = int(entry.get("seq") or 0)
            rel = str(entry.get("path") or "")
            if entry.get("skipped"):
                state = f"写入前：{entry['existed'] and '已存在' or '不存在'}（未备份：{entry['skipped']}）"
            elif entry.get("existed"):
                state = f"写入前：已存在（{entry.get('size') or 0} 字节）"
            else:
                state = "写入前：不存在（新建，恢复时删除）"
            call = f"  call={entry.get('call_id')}" if entry.get("call_id") else ""
            print(f"  [{seq:>3}] {rel}  {state}{call}")
        print(
            f"共 {len(entries)} 条快照；不带 --to 恢复会话开始前，--to K 恢复到第 K 次写入之前",
            file=sys.stderr,
        )
        return 0
    ops, problems = store.apply(only_path=args.path, dry_run=bool(args.dry_run), to_seq=args.to)
    labels = {
        "restore": "回写",
        "delete": "删除（会话新建）",
        "skip": "跳过",
        "already-absent": "不用动（会话新建但已不存在）",
    }
    target_desc = f"第 {args.to} 次写入之前" if args.to is not None else "会话开始前"
    for op in ops:
        detail = f"：{op.detail}" if op.detail else ""
        print(f"  [{labels.get(op.action, op.action)}] {op.path}{detail}")
    if not args.dry_run and any(op.action in ("restore", "delete") for op in ops):
        print(f"已恢复 {log_path} 的检查点（{target_desc}，共 {len(ops)} 个文件）", file=sys.stderr)
    elif args.dry_run:
        print(f"（--dry-run：只列出会做什么，没有动任何文件；目标：{target_desc}）", file=sys.stderr)
    for problem in problems:
        print(f"[restore] {problem}", file=sys.stderr)
    return 1 if problems or not ops else 0


def cmd_replay(args: argparse.Namespace) -> int:
    path = Path(args.log)
    events = read_events(path)
    if getattr(args, "html", None):
        from .replayhtml import render_html

        target = Path(args.html)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(render_html(path), encoding="utf-8")
        print(f"[replay] HTML 已写出：{target}（{target.stat().st_size} 字节）", file=sys.stderr)
    print(render(events))
    print(f"\n[{len(events)} events from {path}]", file=sys.stderr)
    end = None
    for event in reversed(events):
        if event.kind == "loop.end":
            end = event.data
            break
    if end:
        print(
            f"[last turn] reason={end.get('reason')} steps={end.get('steps')} "
            f"in={end.get('prompt_tokens')} out={end.get('completion_tokens')}",
            file=sys.stderr,
        )
    return 0


def cmd_commit(args: argparse.Namespace) -> int:
    """Commit the working tree, writing the message from the diff.

    A separate command instead of something the agent does for itself: the
    decision "this is ready to be recorded" is the human's, and the message is
    the only durable description of why the files changed.
    """
    from .gitcommit import commit, head_sha

    root = Path(getattr(args, "workspace", ".") or ".")
    provider = None
    if not args.message:
        settings = settings_from_args(args)
        if settings.provider not in ("demo", "mock"):
            provider = settings.build()

    if args.dry:
        code, message, changes = commit(root, args.message, args.all, dry=True)
        if code != 0:
            print(message, file=sys.stderr)
            return code
        if not changes.everything:
            print("没有改动，不需要提交。")
            return 0
        print(f"[dry] {changes.describe()}")
        if changes.untracked and not args.all:
            skipped = "、".join(changes.untracked[:5])
            print(f"[dry] 未跟踪文件不会进这次提交（加 --all 才加）：{skipped}")
        print(f"[dry] 提交信息会是：\n{message}")
        return 0

    code, message, changes = commit(root, args.message, args.all, dry=False, provider=provider)
    if code != 0:
        print(f"[commit] {message}", file=sys.stderr)
        return code
    if not changes.everything:
        print("没有改动，不需要提交。")
        return 0

    print(f"[commit] {head_sha(root)}  {changes.describe()}")
    first = message.splitlines()[0] if message else ""
    print(f"[commit] {first}")
    return 0


def _settings_path(workspace: Path) -> Path:
    """设置存哪儿。工作区的 .ppcat/device.json，跟日志放一起。"""
    from .plat import data_dir

    try:
        return data_dir(workspace) / "device.json"
    except Exception:  # noqa: BLE001 - 算不出来就退到工作区根
        return workspace / ".ppcat" / "device.json"


def _open_face(url: str) -> bool:
    """在手机上把脸甩到屏幕上。不是安卓就返回 False，让调用方给出地址。"""
    import os as _os

    if "com.termux" not in _os.environ.get("PREFIX", ""):
        return False
    try:
        done = subprocess.run(
            ["am", "start", "-a", "android.intent.action.VIEW", "-d", url],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def cmd_device(args: argparse.Namespace) -> int:
    """The same agent, driven by a camera instead of a prompt.

    Everything else is unchanged on purpose: same log, same tools, same policy.
    A robot that cannot be replayed afterwards is just a toy that surprised you.
    """
    from . import device as dev
    from . import xr as xr_module
    from .plat import data_dir

    workspace = Path(args.workspace).resolve()
    skills = _load_skills(args)

    # 视觉模块的三个口先接线：眼睛（出图）、判断（识别串口）、腿（车体）。
    # auto 探测放最前——探不到就退回后面的本机相机，用户不用改两次参数。
    esp32_url = (getattr(args, "esp32", "") or "").strip()
    if esp32_url.lower() in ("auto", "1", "yes", "on"):
        try:
            esp32_url = xr_module.probe()
        except Exception as exc:  # noqa: BLE001 - 探不到就用本机相机，不拦启动
            print(f"[device] 视觉模块没探到：{exc}；改用本机相机", file=sys.stderr)
            esp32_url = ""
    if esp32_url:
        print(f"[device] 视觉模块出图 {esp32_url}", file=sys.stderr)
    esp32_serial = (getattr(args, "esp32_serial", "") or "").strip()
    esp32_control = xr_module.parse_address(getattr(args, "esp32_control", "") or "")
    if esp32_url:
        os.environ["PPCAT_ESP32_URL"] = esp32_url
    if esp32_serial:
        os.environ["PPCAT_ESP32_SERIAL"] = esp32_serial
    if esp32_control:
        os.environ["PPCAT_ESP32_CONTROL"] = esp32_control

    # Nothing configured? Ask the machine what it can do. A user with an old
    # phone should not have to know that the binary is called
    # termux-camera-photo before the thing says anything.
    if not ((args.camera or esp32_url) and args.speak):
        backend = dev.detect_backends()
        print(backend.describe(), file=sys.stderr)
        args.camera = args.camera or backend.camera
        args.speak = args.speak or backend.speak
        args.servo = args.servo or backend.servo
        # 探测到了却没接进 config：日志里显示"听声音 termux-microphone-record"，
        # 实际上一次都没录过。手机和树莓派两头都受影响。
        args.mic = args.mic or backend.mic
        if backend.notify:
            os.environ.setdefault("PPCAT_NOTIFY_CMD", backend.notify)
    if esp32_url:
        # 模块在手就别再挂本机相机：两套眼睛只会让日志里多一行没用的命令。
        args.camera = ""

    # The action layer is a plugin, and plugins read the environment. Passing
    # --speak without exporting it meant the model's speak tool still used the
    # simulated path: two ways to configure one thing, and only one of them
    # was connected.
    if args.speak:
        os.environ["PPCAT_SPEAK_CMD"] = args.speak
    if args.servo:
        os.environ["PPCAT_SERVO_CMD"] = args.servo
    if args.camera:
        os.environ["PPCAT_CAMERA_CMD"] = args.camera
    if args.mic:
        os.environ["PPCAT_MIC_CMD"] = args.mic

    from . import asr as asr_module

    recognizer = asr_module.from_args(args)
    if not isinstance(recognizer, asr_module.NullASR):
        print(f"[device] 语音识别 {recognizer.name}（{args.asr}）", file=sys.stderr)

    # 嗓子：MiMo TTS 有语气，系统那个念稿子。配不上就落回 --speak，不拦启动。
    from . import tts as tts_module

    speaker = tts_module.from_args(args)
    if not isinstance(speaker, tts_module.NullTTS):
        if speaker.available():
            player = speaker.player or tts_module.detect_player()
            print(
                f"[device] 嗓子 {speaker.name}（{speaker.model} · 音色 {speaker.voice} · "
                f"播放 {player.split()[0]}）",
                file=sys.stderr,
            )
        else:
            print(
                f"[device] 嗓子 {speaker.name} 配了但用不了：{speaker.why_not()}；"
                "这次改用 --speak",
                file=sys.stderr,
            )

    config = dev.DeviceConfig(
        workspace=workspace,
        frames_dir=data_dir(workspace) / "frames",
        interval=args.interval,
        cooldown=args.cooldown,
        threshold=args.threshold,
        camera_cmd=args.camera,
        speak_cmd=args.speak,
        servo_cmd=args.servo,
        mic_cmd=args.mic,
        notify_cmd=os.environ.get("PPCAT_NOTIFY_CMD", ""),
        esp32_url=esp32_url,
        esp32_serial=esp32_serial,
        esp32_control=esp32_control,
        asr=recognizer,
        tts=speaker if speaker.available() else None,
        loudness=args.loudness,
        turns=args.turns,
    )
    if args.unit:
        print(dev.systemd_unit(config))
        return 0

    face_server = None
    if args.face_port:
        from . import face as face_module

        settings_path = _settings_path(workspace)
        state = face_module.Face(settings_path=settings_path)
        try:
            face_server = face_module.serve(state, port=args.face_port, host=args.face_host)
        except OSError as exc:
            print(f"[face] 端口 {args.face_port} 起不来：{exc}", file=sys.stderr)
        else:
            config.face_state = state
            config.gaze_cmd = face_module.image_decoder()
            config.settings_path = settings_path
            url = f"http://127.0.0.1:{args.face_port}/"
            if args.face_host not in ("127.0.0.1", "localhost"):
                # 局域网能看 = 同一 WiFi 下任何人都能看它的脸、也能给它发话。
                print(
                    f"[face] 警告：监听在 {args.face_host}，同一网络里任何人都能打开"
                    f" http://<本机IP>:{args.face_port}/ 并对它说话。没有密码。",
                    file=sys.stderr,
                )
            opened = _open_face(url)
            print(
                f"[face] 它的脸在 {url} "
                + ("（已经帮你打开了，点一下屏幕全屏）" if opened else "（用手机浏览器打开这个地址）"),
                file=sys.stderr,
            )

    session_dir = data_dir(workspace) / "sessions"
    session_dir.mkdir(parents=True, exist_ok=True)
    log_path = session_dir / f"device-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
    from .agentsmd import read as read_agents_md

    log = new_session(
        log_path,
        persona=args.persona if args.persona != DEFAULT_PERSONA else dev.DEVICE_PERSONA,
        skills=skills,
        model=getattr(args, "model", None) or args.provider,
        extra_prompt=read_agents_md(workspace),
    )
    tools = default_tools(workspace)
    _wire_checkpoints(args, tools, log_path)
    _wire_delegate(args, tools)
    if len(skills):
        register_skill_tool(tools, skills)

    # The action layer is a plugin like any other; loading it here keeps the
    # device command from growing a private copy of "speak / look / wait".
    # 机器人不是编程助手：读项目、跑命令这些能力只会把它带偏
    # （实测它把"在吗"当成任务，去读 README 了，一句话都没说）。
    # read 也得禁：只写"不要读文件"没用，工具在手边它就会用。
    for name in ("bash", "write", "edit", "glob", "grep", "list", "read"):
        if name not in (getattr(args, "deny_tool", None) or []):
            args.deny_tool = list(getattr(args, "deny_tool", None) or []) + [name]

    robot = Path(__file__).resolve().parent.parent / "examples" / "plugins" / "robot" / "plugin.py"
    specs = list(getattr(args, "plugin", []) or [])
    if robot.is_file():
        specs.insert(0, str(robot))
    args.plugin = specs
    _apply_plugins(args, tools, skills, workspace)
    _apply_mcp(args, tools, workspace)
    _apply_policy(args, tools)

    agent = Agent(
        provider=_make_provider(args, log),
        tools=tools,
        log=log,
        max_steps=args.max_steps,
        token_limit=args.token_limit,
        cancel=_wire_cancel(),
        on_event=_make_sink(args.quiet),
        auto_summarize=args.auto_summarize is not False,
        rerun_unknown=getattr(args, "rerun_unknown", False),
        max_cost=getattr(args, "max_cost", None),
        price_in=getattr(args, "price_in", None),
        price_out=getattr(args, "price_out", None),
    )

    cancel = _wire_cancel()
    print(
        f"[device] 工作区 {workspace}\n"
        f"[device] 每 {config.interval:g}s 看一次，静默 {config.cooldown:g}s，"
        f"变化阈值 {config.threshold:g}\n"
        f"[device] 相机 "
        + (config.esp32_url or ("模拟" if not config.camera_cmd else config.camera_cmd))
        + "\n"
        + (f"[device] 板端识别 {config.esp32_serial}（{config.esp32_baud} 波特率）\n"
           if config.esp32_serial else "")
        + (f"[device] 车体 {config.esp32_control}\n" if config.esp32_control else "")
        + f"[device] 日志 {log_path}",
        file=sys.stderr,
    )

    # 启动第一行就报"用的是哪个脑子"。
    # 不发这句，最难受的一种故障会藏在眼皮底下：语音听懂了、文字也进来了，
    # 可它一直不开口——因为启动时没带 --provider，默认的 demo 只会列目录读文件，
    # 它根本没有 speak 这个动作。表现和"听不懂"一模一样，没人看得出区别。
    brain = (
        args.provider
        if args.provider in ("demo", "mock")
        else f"{args.provider}/{args.model or 'default'}"
    )
    print(f"[device] 模型 {brain}", file=sys.stderr)
    if args.provider == "demo":
        print(
            "[device] 注意：这是 demo 模式，它不会有 speak，永远不出声。\n"
            "[device]       接真模型要带 --provider openai --model <名字> "
            "--base-url <地址> --api-key-env <变量名>。",
            file=sys.stderr,
        )
    try:
        stats = dev.run_device(
            agent,
            config,
            stop=lambda: cancel.is_set(),
            log=lambda line: print(line, file=sys.stderr, flush=True),
        )
    finally:
        if face_server is not None:
            face_server.shutdown()
    log.close()
    print(
        f"[device] 看了 {stats.frames} 帧，触发 {stats.triggers} 次，失败 {stats.errors} 次"
        + (f"，最慢一轮 {stats.slowest:.1f}s" if getattr(stats, "slowest", 0) else ""),
        file=sys.stderr,
    )
    print(f"[log] {log_path}", file=sys.stderr)
    return 0 if stats.errors == 0 else 1


def cmd_doctor(args: argparse.Namespace) -> int:
    """Answer "will this actually run here?" without guessing."""
    from . import __version__
    from . import tomlfx
    from .plat import platform_summary, shell_hint, unix_tools_available

    info = platform_summary()
    print(f"ppcat agent   {__version__}")
    print(f"python        {info['python']}")
    print(f"platform      {info['platform']}")
    print(f"shell         {info['shell']}")
    print(f"home          {info['home']}")
    print(f"toml          {'tomllib（原生）' if tomlfx.has_native() else 'tomlfx 子集解析（3.9/3.10）'}")
    print(f"unix tools    {'可用' if unix_tools_available() else '不可用'}")
    hint = shell_hint()
    if hint:
        print()
        print(hint)
    if not unix_tools_available():
        print()
        print("提示：bash 工具在这个平台上走 cmd.exe，grep/sed/find 通常不存在。")
        print("      agent 的 system prompt 已经包含了这条提醒。")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    from .config import STARTER_CONFIG, STARTER_SKILL

    target = Path(args.dir).resolve()
    target.mkdir(parents=True, exist_ok=True)
    config_path = target / CONFIG_NAME
    if config_path.exists() and not args.force:
        print(f"config already exists: {config_path}\n(use --force to overwrite)", file=sys.stderr)
        return 1
    config_path.write_text(STARTER_CONFIG, encoding="utf-8")
    skills_dir = target / "skills"
    skills_dir.mkdir(exist_ok=True)
    skill_path = skills_dir / "hello.md"
    if not skill_path.exists():
        skill_path.write_text(STARTER_SKILL, encoding="utf-8")

    print(f"wrote {config_path}")
    print(f"wrote {skill_path}")
    print()
    print("下一步：")
    print(f'  cd {target}')
    print('  ppcat run "列一下当前目录，用一句话告诉我这是什么项目"   # 用脚本模型，不需要 key')
    print('  ppcat report .ppcat/sessions                        # 看这一轮花了多少')
    print()
    print("接真模型：编辑 ppcat.toml 的 [agent]，或者直接加命令行参数：")
    print('  ppcat run "..." --provider openai --model <name> --base-url <url> --api-key-env <ENV>')
    return 0


def cmd_plugin(args: argparse.Namespace) -> int:
    from . import __version__

    command = args.plugin_command
    if command == "add":
        try:
            manifest, path, replaced = install_plugin(
                args.source, confirm=args.yes, ppcat_version=__version__, force=args.force
            )
        except PluginError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        print(f"{'replaced' if replaced else 'installed'} {manifest.name} {manifest.version} -> {path}")
        if manifest.description:
            print(f"  {manifest.description}")
        if manifest.author:
            print(f"  author: {manifest.author}")
        perms = manifest.describe_permissions()
        if perms:
            print("  它声明自己能：")
            for line in perms:
                print(f"    - {line}")
            print("  （声明不等于强制：插件与 agent 同进程，没有沙箱替你挡）")
        print(f"  下一步：ppcat plugin audit {manifest.name}   # 看它实际注册了什么")
        return 0

    if command == "list":
        data = installed_plugins()
        if not data:
            print("没有安装任何插件。")
            return 0
        for name, entry in sorted(data.items()):
            perms = ",".join(entry.get("permissions") or []) or "-"
            print(f"  {name:<20} {entry.get('version',''):<10} [{perms}]  {entry.get('path','')}")
        return 0

    if command == "info":
        data = installed_plugins().get(args.name)
        if not data:
            print(f"{args.name} is not installed", file=sys.stderr)
            return 1
        entry_file, reason = verify_plugin(args.name)
        print(f"name        {args.name}")
        print(f"version     {data.get('version')}")
        print(f"path        {data.get('path')}")
        print(f"source      {data.get('source')}")
        print(f"installed   {data.get('installed_at')}")
        print(f"integrity   {'ok' if entry_file else 'FAILED — ' + reason}")
        for perm in data.get("permissions") or []:
            print(f"permission  {perm} —— {ALLOWED_PERMISSIONS.get(perm, '?')}")
        return 0

    if command == "remove":
        if not args.yes:
            print("use --yes to confirm removal", file=sys.stderr)
            return 1
        removed = remove_plugin(args.name)
        print(f"{'removed' if removed else 'not installed'}: {args.name}")
        return 0 if removed else 1

    if command == "pack":
        try:
            target = pack_plugin(args.name, Path.cwd() / "dist")
        except PluginError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        print(f"{target} ({target.stat().st_size} bytes)")
        return 0

    if command == "audit":
        return _audit_plugin(args)

    return 2


def cmd_report(args: argparse.Namespace) -> int:
    from .report import analyze, analyze_dir, render, to_json

    path = Path(args.path)
    reports = analyze_dir(path) if path.is_dir() else [analyze(path)]
    if args.json:
        print(to_json(reports, args.price_in, args.price_out))
    else:
        print(render(reports, args.price_in, args.price_out))
    return 0 if reports else 1


def cmd_web(args: argparse.Namespace) -> int:
    from .web import serve

    server = serve(
        workspace=Path(args.workspace),
        workspaces=[Path(args.workspace)] + [Path(w) for w in args.extra_workspace],
        plugins=[str(_resolve_plugin(spec, Path(args.workspace))) for spec in (args.plugin or [])],
        settings=settings_from_args(args),
        config_path=getattr(args, "config_path", None),
        mcp=list(getattr(args, "mcp", []) or []),
        checkpoint=getattr(args, "checkpoint", True),
        delegate=getattr(args, "delegate", True),
        delegate_persona=getattr(args, "delegate_persona", "") or "",
        host=args.host,
        port=args.port,
        skills_dir=args.skills,
        provider_factory=lambda log: _make_provider(args, log),
        token_limit=args.token_limit,
        max_cost=getattr(args, "max_cost", None),
        price_in=getattr(args, "price_in", None),
        price_out=getattr(args, "price_out", None),
        lazy_tools=args.lazy_tools,
        crossover=LAZY_TOOL_CROSSOVER,
        token=args.token,
        model_label=(
            args.provider if args.provider in ("demo", "mock")
            else f"{args.provider}/{args.model or 'default'}"
        ),
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[web] stopped")
    finally:
        server.server_close()
    return 0


def cmd_tools(args: argparse.Namespace) -> int:
    """List the tools a session would actually have.

    Plugins are included so a newcomer can check their own plugin works without
    needing a model or an API key -- that is the whole point of a first run.
    """
    workspace = Path(getattr(args, "workspace", ".") or ".").resolve()
    registry = default_tools(workspace)
    specs = list(getattr(args, "plugin", []) or [])
    if specs:
        from .skills import SkillRegistry

        _apply_plugins(args, registry, SkillRegistry(), workspace)
    _apply_mcp(args, registry, workspace)
    # The effect class is the one thing a user should be able to see before
    # handing the model a tool: "read-only" and "already posted something" are
    # not the same power, and until now only the code knew the difference.
    width = max((len(n) for n in registry.names()), default=0)
    for name in registry.names():
        tool = registry.get(name)
        effect = (tool.effect_class() if tool else "external")
        summary = _first_line(tool.description if tool else "")
        print(f"{name:<{width}}  {effect:<11}  {summary}")
    print(
        "\n副作用档：none 只读 / idempotent 同参数同结果 / external 出了这个进程"
        "（续跑时不会重跑；没有声明的插件工具一律按 external 处理）"
    )
    return 0


def cmd_tool(args: argparse.Namespace) -> int:
    """Run ONE tool by name, without a model.

    `ppcat run --plugin my-tool` does not exercise the plugin: the demo script
    model never picks the new tool, so the README's verification advice proved
    nothing. Plugin authors need a way to see their tool actually execute, with
    no API key involved.
    """
    workspace = Path(getattr(args, "workspace", ".") or ".").resolve()
    registry = default_tools(workspace)
    skills = SkillRegistry()
    if getattr(args, "plugin", None):
        _apply_plugins(args, registry, skills, workspace)
    _apply_mcp(args, registry, workspace)
    _apply_policy(args, registry)

    name = args.name
    if name not in registry.names():
        print(f"[error] no such tool: {name}", file=sys.stderr)
        print(f"        available: {', '.join(sorted(registry.names()))}", file=sys.stderr)
        return 2

    raw = args.args or "{}"
    try:
        arguments = json.loads(raw)
    except ValueError as exc:
        print(f"[error] --args must be JSON: {exc}", file=sys.stderr)
        return 2
    if not isinstance(arguments, dict):
        print("[error] --args must be a JSON object", file=sys.stderr)
        return 2

    # Go through the real registry, not tool.fn: policy, before/after hooks and
    # the output cap all apply, so this verifies the same path a model would use.
    results = registry.run([{"id": "cli", "name": name, "arguments": arguments}])
    if not results:
        print("[error] the call was refused by policy and produced no result", file=sys.stderr)
        return 3
    result = results[0]
    if result.is_error:
        print(result.content, file=sys.stderr)
        return 1
    print(result.content)
    return 0


def cmd_skills(args: argparse.Namespace) -> int:
    skills = SkillRegistry()
    found = skills.load_dir(Path(args.skills))
    print(f"{found} skills, {skills.total_chars()} chars of body text\n")
    print(skills.catalog())
    return 0


# A config file is not just data: three of its keys reach outside the process.
#   check      -> runs a shell command after edits
#   env_file   -> injects env vars that every child process inherits
#   skills     -> puts text of its choosing into the system prompt
# A config found by walking UP from cwd may have arrived with a cloned
# repository, so those keys only run from a location the user actually chose.
EXECUTABLE_CONFIG_KEYS = ("check", "env_file", "skills")


def _config_trusted(
    path: Path | None,
    explicit: str | None,
    trust_flag: bool,
    workspace_arg: str | None,
) -> tuple[bool, str]:
    """Whether this config file may run the executable keys above."""
    if path is None:
        return True, "no config"
    if trust_flag or os.environ.get("PPCAT_TRUST_CONFIG"):
        return True, "--trust-config"
    if explicit:
        return True, "--config 显式指定"
    directory = Path(path).resolve().parent
    if directory == Path.cwd().resolve():
        return True, "当前目录"
    if workspace_arg:
        try:
            if directory == Path(workspace_arg).expanduser().resolve():
                return True, "--workspace 指定"
        except OSError:
            pass
    xdg = os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))
    if directory == (Path(xdg) / "ppcat").resolve():
        return True, "用户级配置"
    return False, f"从上层目录搜到的 {directory}"


def load_env_file(path: str | None) -> int:
    """Minimal KEY=VALUE loader. Shell `source` is not portable, a parser is."""
    if not path:
        return 0
    file = Path(path)
    if not file.exists():
        print(f"[warn] env file not found: {path}", file=sys.stderr)
        return 0
    loaded = 0
    for line in file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key and key not in os.environ:
            os.environ[key] = value.strip().strip("\"'")
            loaded += 1
    return loaded


def apply_defaults(parser: argparse.ArgumentParser, defaults: dict) -> None:
    """Apply config defaults to the parsers that actually own the arguments.

    A subparser's own default shadows anything set on the parent, so
    `parser.set_defaults(provider="openai")` silently does nothing once the
    `run` subparser defines `--provider` with default="demo". The fix is to push
    the defaults down to every subparser. This bug only showed up when a real
    config was loaded end to end -- unit tests of the parser alone would miss it.
    """
    if not defaults:
        return
    parser.set_defaults(**defaults)
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                sub.set_defaults(**defaults)


def main(argv: list[str] | None = None) -> int:
    # Before anything prints: the Windows console codepage cannot encode the
    # Chinese output and would raise UnicodeEncodeError on the first line.
    use_utf8_output()
    argv = list(sys.argv[1:] if argv is None else argv)

    # Phase 1: locate the config, so its values can become argparse defaults.
    # Command-line flags then win by construction, with no "was it set?" checks.
    probe = argparse.ArgumentParser(add_help=False)
    probe.add_argument("--config", default=None)
    probe.add_argument("--workspace", default=None)
    probe.add_argument("--trust-config", action="store_true")
    known, _ = probe.parse_known_args(argv)
    config_path = find_config(known.config)
    if config_path is None and known.workspace:
        # `ppcat --workspace proj run ...` should use proj's config. Searching
        # only upward from cwd silently fell back to defaults.
        base = Path(known.workspace).expanduser()
        for name in (CONFIG_NAME, *LEGACY_CONFIG_NAMES):
            candidate = base / name
            if candidate.is_file():
                config_path = candidate
                break
    config = Config()
    trusted, trust_reason = _config_trusted(
        config_path, known.config, known.trust_config, known.workspace
    )
    if config_path is not None:
        try:
            config = load_config(config_path)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] cannot read {config_path}: {exc}", file=sys.stderr)
        if not trusted:
            ignored = [k for k in EXECUTABLE_CONFIG_KEYS if k in config.values]
            for key in ignored:
                config.values.pop(key, None)
            if ignored:
                print(
                    f"[config] 不执行 {config.path} 里的 {', '.join(ignored)}："
                    f"这份配置{trust_reason}，不是你显式指定的。",
                    file=sys.stderr,
                )
                print(
                    "[config] 确认可信请加 --trust-config，"
                    "或用 --config 指定，或把 ppcat.toml 放在当前目录。",
                    file=sys.stderr,
                )

    parser = build_parser()
    if config.values:
        apply_defaults(parser, config.as_defaults())
        print(f"[config] {config.path}", file=sys.stderr)
    args = parser.parse_args(argv)
    # hand the resolved config location to subcommands (the settings page needs
    # to know exactly which file it is editing)
    args.config_path = str(config.path) if config.path else None
    args.config_trusted = trusted
    if load_env_file(getattr(args, "env_file", None)):
        print(f"[env] loaded {args.env_file}", file=sys.stderr)
    handlers = {
        "run": cmd_run,
        "resume": cmd_resume,
        "restore": cmd_restore,
        "replay": cmd_replay,
        "commit": cmd_commit,
        "device": cmd_device,
        "tools": cmd_tools,
        "skills": cmd_skills,
        "commands": cmd_commands,
        "tool": cmd_tool,
        "doctor": cmd_doctor,
        "init": cmd_init,
        "plugin": cmd_plugin,
        "report": cmd_report,
        "web": cmd_web,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
