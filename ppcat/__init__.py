"""ppcat: a minimal, dependency-free agent harness.

The kernel is `events`, `log`, `provider`, `tools`, `budget`, `skills`, `loop`.
It imports nothing but the Python standard library, so the same engine runs on
a laptop, an offline server, and a container with no pip.

`cli` is the first shell, not part of the kernel.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

from .budget import Compactor, estimate_tokens
from .events import (
    ASSISTANT_MESSAGE,
    COMPACTION,
    LOOP_END,
    SESSION_START,
    TOOL_RESULT,
    USER_MESSAGE,
    Event,
)
from .config import Config, load as load_config
from .log import SessionLog, read_events, render
from .loop import Agent, LoopResult, new_session, register_skill_tool
from .provider import (
    DemoProvider,
    Done,
    MockProvider,
    OpenAICompatProvider,
    Provider,
    ProviderError,
    TextDelta,
    ToolCallComplete,
    Turn,
    Usage,
)
from .skills import Skill, SkillRegistry, build_system_prompt
from .tools import CancelToken, Tool, ToolRegistry, ToolResult, default_tools, truncate

__version__ = "0.15.0"

__all__ = [
    "ASSISTANT_MESSAGE",
    "Agent",
    "COMPACTION",
    "CancelToken",
    "Compactor",
    "Config",
    "DemoProvider",
    "Done",
    "Event",
    "LOOP_END",
    "LoopResult",
    "MockProvider",
    "OpenAICompatProvider",
    "Provider",
    "ProviderError",
    "SESSION_START",
    "SessionLog",
    "Skill",
    "SkillRegistry",
    "TOOL_RESULT",
    "TextDelta",
    "Tool",
    "ToolCallComplete",
    "ToolRegistry",
    "ToolResult",
    "Turn",
    "USER_MESSAGE",
    "Usage",
    "build_system_prompt",
    "default_tools",
    "estimate_tokens",
    "load_config",
    "new_session",
    "read_events",
    "register_skill_tool",
    "render",
    "truncate",
]
