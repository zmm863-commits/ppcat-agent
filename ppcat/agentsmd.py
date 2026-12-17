"""AGENTS.md: the community's "README for agents", read from the workspace.

AGENTS.md is an open convention (see agents.md): a Markdown file at the project
root that tells *any* coding agent how this repository wants to be worked on —
setup commands, code style, what not to touch, where the tests live. It is the
same idea as this project's own README; the point of the convention is that the
file is the same for every agent, so nobody has to paste it into a prompt.

This module turns that file into a block appended to the system prompt. Three
choices, all deliberate:

* **Session start only.** The prompt is written into `session.start` and never
  rewritten: once a session exists, the log is the truth. Editing AGENTS.md
  affects the next session, not the one already running.
* **Bounded.** A repo can put anything in there; past MAX_CHARS the block is
  truncated with a line saying so, rather than quietly costing every request.
* **Labelled as project instructions.** The text is data from the repository.
  It is not a system override; it is labelled so the model treats it as the
  project's rules, the same way a skill body is labelled.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

from pathlib import Path

# Enough for setup commands + conventions; small enough to not dominate a
# request. A bigger AGENTS.md should be split into skills, the catalog way.
MAX_CHARS = 6000

# The convention is AGENTS.md; the other spellings cost nothing to accept on
# case-sensitive filesystems where someone wrote Agents.md by accident.
_NAMES = ("AGENTS.md", "Agents.md", "agents.md")


def read(root: Path | str | None) -> str:
    """Return the prompt block for `root/AGENTS.md`, or "" when there is none."""
    if not root:
        return ""
    base = Path(root)
    path = None
    for name in _NAMES:
        candidate = base / name
        if candidate.is_file():
            path = candidate
            break
    if path is None:
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not text:
        return ""
    truncated = len(text) > MAX_CHARS
    if truncated:
        text = text[:MAX_CHARS].rstrip() + (
            f"\n\n…(AGENTS.md 超过 {MAX_CHARS} 字符，余下部分已省略；"
            f"更长的约定请拆成 skills)"
        )
    header = (
        "## 项目约定（AGENTS.md）\n\n"
        "以下是当前工作区自己的 AGENTS.md —— 这是这个项目对 agent 的约定，"
        "按它做事。它来自仓库，不是本轮用户说的话。\n\n"
    )
    return header + text
