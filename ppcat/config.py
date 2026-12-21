"""Configuration: an `ppcat.toml` file, so a new user starts in one command.

Precedence is deliberately boring: command line beats config file beats the
built-in default. The CLI implements that by loading the config first and using
its values as argparse defaults, so an explicit flag always wins without any
"was it set?" bookkeeping.

Why TOML and not JSON/YAML: `tomllib` is in the standard library from Python
3.11, and the kernel has a zero-dependency rule it takes seriously. Older
interpreters (3.9/3.10, which is what a Raspberry Pi image or an old Termux
ships) go through `tomlfx`, a deliberate subset parser.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import tomlfx

CONFIG_NAME = "ppcat.toml"
# Renamed from agentkit. Existing projects keep working: the old name is still
# looked for, just ranked after the new one.
LEGACY_CONFIG_NAMES = ("agentkit.toml",)

DEFAULT_PERSONA = (
    "You are a precise engineering assistant. You read before you write, you "
    "say what you verified and what you assumed, and you stop when the task is "
    "done instead of inventing more work."
)

# config key -> (argparse dest, type). Anything not listed here is ignored, so a
# typo in the config file is a no-op rather than a crash at startup.
_KEYS: dict[str, tuple[str, type]] = {
    "workspaces": ("extra_workspace", list),
    "provider": ("provider", str),
    "model": ("model", str),
    "base_url": ("base_url", str),
    "api_key_env": ("api_key_env", str),
    "env_file": ("env_file", str),
    "persona": ("persona", str),
    "token_limit": ("token_limit", int),
    "max_steps": ("max_steps", int),
    "max_tokens": ("max_tokens", int),
    # Money, in the same units the loop uses: a cap in USD and the per-million
    # prices the cap is measured against. `float` because a cap of "0.05" is
    # the whole point -- an int would round a startup to free.
    "max_cost": ("max_cost", float),
    "price_in": ("price_in", float),
    "price_out": ("price_out", float),
    "retries": ("retries", int),
    "isolate_sessions": ("isolate_sessions", bool),
    # The argparse dests are singular (`--deny-tool` -> deny_tool); the config
    # file keeps the plural spelling because it reads as a list. Mapping the
    # plural key onto a plural dest meant the value landed on an attribute
    # nothing ever read, so `deny_tools = ["bash"]` was silently dead config.
    "mcp": ("mcp", list),
    "checkpoint": ("checkpoint", bool),
    "delegate": ("delegate", bool),
    "delegate_persona": ("delegate_persona", str),
    "deny_tools": ("deny_tool", list),
    "confirm_tools": ("confirm_tool", list),
    "block_dangerous": ("block_dangerous", bool),
    "lazy_tools": ("lazy_tools", str),
    "check": ("check", str),
    "check_rounds": ("check_rounds", int),
    "quiet": ("quiet", bool),
    "workspace": ("workspace", str),
    "skills": ("skills", str),
}


@dataclass
class Config:
    path: Path | None = None
    values: dict[str, Any] = field(default_factory=dict)

    def as_defaults(self) -> dict[str, Any]:
        """Values to feed `parser.set_defaults`, skipping empties."""
        out: dict[str, Any] = {}
        for dest, value in self.values.items():
            if value is None:
                continue
            if isinstance(value, str) and value == "":
                continue
            out[dest] = value
        return out


def find(explicit: str | None = None, start: Path | None = None) -> Path | None:
    """Look for the config: explicit path, then cwd upwards, then user config."""
    if explicit:
        candidate = Path(explicit).expanduser()
        return candidate if candidate.is_file() else None

    here = (start or Path.cwd()).resolve()
    for directory in [here, *here.parents]:
        for name in (CONFIG_NAME, *LEGACY_CONFIG_NAMES):
            candidate = directory / name
            if candidate.is_file():
                return candidate

    xdg = os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))
    candidate = Path(xdg) / "ppcat" / CONFIG_NAME
    return candidate if candidate.is_file() else None


def load(path: str | Path | None) -> Config:
    if not path:
        return Config()
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"config not found: {path}")
    raw = tomlfx.load_file(path)

    # Accept both a flat file and the documented [agent]/[paths] sections.
    flat: dict[str, Any] = {}
    for section in raw.values():
        if isinstance(section, dict):
            flat.update(section)
    flat.update({k: v for k, v in raw.items() if not isinstance(v, dict)})

    values: dict[str, Any] = {}
    for key, value in flat.items():
        spec = _KEYS.get(key)
        if spec is None:
            continue
        dest, kind = spec
        try:
            if kind is list:
                values[dest] = [str(v) for v in (value or [])] if isinstance(value, list) else []
            elif kind is bool:
                # TOML has real booleans; a quoted "false" is a STRING, and
                # bool("false") is True. Coerce the obvious spellings instead of
                # silently flipping a behaviour switch on.
                if isinstance(value, str):
                    lowered = value.strip().lower()
                    if lowered in ("true", "yes", "on", "1"):
                        values[dest] = True
                    elif lowered in ("false", "no", "off", "0", ""):
                        values[dest] = False
                    else:
                        continue
                else:
                    values[dest] = bool(value)
            else:
                values[dest] = kind(value)
        except (TypeError, ValueError):
            continue
    return Config(path=path, values=values)


STARTER_SKILL = """---
name: hello
description: 一个示例技能：说明技能该怎么写，以及它什么时候会被加载。
---

# 示例技能

技能是「按需加载的说明书」：目录里只有名字和一句话摘要，正文在你调用
`load_skill("hello")` 时才会进入上下文。所以技能可以写长，不会拖慢每一次请求。

## 什么时候该用技能

当一件事有固定的步骤、或者有容易漏的边界（比如某个格式的解析规则），就写成技能。
模型会在动手前加载它，而不是凭一句话摘要去猜。

## 怎么改

1. 改这个文件的内容。
2. 改上面的 `description`，因为它决定了模型什么时候会想起它。
3. 文件名就是技能名，改文件名等于改名。
"""

STARTER_CONFIG = """# ppcat 配置。命令行参数优先于这里，这里优先于内置默认值。
#
# 起手式：
#   ppcat init              # 生成这个文件和一个示例技能
#   ppcat run "你好"        # 用默认的脚本模型跑一轮（不需要任何 key）
#   ppcat run "看下工作区" --provider openai --model ... --base-url ...

[agent]
# 模型：mock | demo | openai
# demo 是内置的脚本模型，不需要网络和 key，用来先跑通链路。
provider = "demo"

# 接真模型时填这些：
# provider = "openai"
# model = "agnes-2.5-flash"
# base_url = "https://api.agnes-ai.cn/v1"
# api_key_env = "AGNES_API_KEY"     # 从哪个环境变量读 key
# env_file = "~/.env"               # 也可以从一个 KEY=VALUE 文件读

# 它是什么、怎么说话。改这里比改代码快。
persona = "You are a precise engineering assistant. You read before you write."

# 一轮的最贵上限（美元，估算）。超了就停在步边界，reason="cost"。
# 价格按每百万 token 计；不填就用包里的参考价。
# max_cost = 0.05
# price_in = 0.28
# price_out = 1.10

token_limit = 12000        # 单次请求的上下文预算（token，估算值）
max_steps = 12             # 一轮最多多少步
max_tokens = 8192          # 单次回复的输出上限；太小会把大文件写截断
retries = 3                # 可重试失败的最大尝试次数
lazy_tools = "auto"        # auto | on | off —— 工具 schema 是否按需挂载

# MCP 服务器（stdio）：每条 "名字=命令"，工具会以 mcp_<名字>_<工具> 出现。
# 社区的工具生态（搜索、数据库、浏览器、GitHub…）多数以 MCP server 提供。
# mcp = ["fetch=uvx mcp-server-fetch", "github=npx -y @modelcontextprotocol/server-github"]

# 完成门：模型说完相当于没说，这条命令退出 0 才算完成。
# check = "python3 -m unittest discover"
# check_rounds = 3

[paths]
workspace = "."
skills = "skills"
"""
