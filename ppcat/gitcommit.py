"""`ppcat commit`: close the loop between "the agent edited files" and "it's recorded".

The gap this fills is small and shows up every single session: the agent
finishes, the working tree is dirty, and a human has to read the diff, write a
message, and commit. Doing it by hand means the commit message is written after
the context is gone, so it degrades into "update files".

What this command deliberately does NOT do:

* it does not push. Pushing is irreversible and stays a human decision.
* it does not touch files it was not told to include. `--all` is opt-in,
  because a session often leaves scratch files the user does not want in.
* if the message cannot be generated it still commits, with a message derived
  from the file list. A failed model call must not strand a dirty tree.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .audit import audit_changes

# A diff big enough to overflow the model's context is also big enough that a
# one-line message cannot describe it. Send the shape, not the whole patch.
DIFF_CHARS = 6000
MESSAGE_PROMPT = """你在为一个 git 提交写信息。

下面这个 diff 是一次改动。请写一条提交信息：

- 第一行是标题，不超过 50 个汉字，写清楚"改了什么"，不要写"update files"。
- 如果改动不止一件事，标题写最主要的那件，然后空一行，用 2-4 条短句列出其余。
- 只输出提交信息本身，不要解释，不要加引号，不要加 markdown 标记。

diff 概要：
{stat}

改动内容（可能被截断）：
{diff}"""


@dataclass
class ChangeSet:
    """What git says changed, before anything is committed."""

    root: Path
    staged: list[str] = field(default_factory=list)     # already in the index
    modified: list[str] = field(default_factory=list)   # tracked, not added
    untracked: list[str] = field(default_factory=list)
    stat: str = ""
    diff: str = ""
    problem: str = ""

    @property
    def everything(self) -> list[str]:
        seen: list[str] = []
        for group in (self.staged, self.modified, self.untracked):
            for name in group:
                if name not in seen:
                    seen.append(name)
        return seen

    def pending(self, include_untracked: bool = False) -> list[str]:
        """The files that would actually go into the commit.

        Untracked files are excluded by default, so a message that mentions
        them would describe a commit that never happened.
        """
        names = list(self.staged) + list(self.modified)
        if include_untracked:
            names += [name for name in self.untracked if name not in names]
        return names

    def describe(self) -> str:
        lines = []
        if self.modified:
            lines.append(f"已跟踪修改 {len(self.modified)} 个")
        if self.staged:
            lines.append(f"暂存区 {len(self.staged)} 个")
        if self.untracked:
            lines.append(f"未跟踪 {len(self.untracked)} 个")
        return "、".join(lines) or "没有改动"


def _git(root: Path, *args: str, timeout: float = 30.0) -> tuple[int, str, str]:
    try:
        done = subprocess.run(
            ["git", *args], cwd=str(root), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)
    return done.returncode, done.stdout, done.stderr


def inspect(root: Path | str) -> ChangeSet:
    """Read the working tree state. Never raises; a non-repo is a `problem`."""
    root = Path(root).expanduser().resolve()
    changes = ChangeSet(root=root)
    code, _, err = _git(root, "rev-parse", "--is-inside-work-tree")
    if code != 0:
        changes.problem = f"不是 git 仓库：{root}"
        return changes

    code, out, err = _git(root, "status", "--porcelain=v1")
    if code != 0:
        changes.problem = err.strip() or "git status 失败"
        return changes
    for line in out.splitlines():
        if len(line) < 4:
            continue
        code_xy, name = line[:2], line[3:].strip()
        if " -> " in name:          # renames: report the destination
            name = name.split(" -> ", 1)[1]
        if code_xy == "??":
            changes.untracked.append(name)
        elif code_xy[0] not in (" ", "?"):
            changes.staged.append(name)
        else:
            changes.modified.append(name)

    _, stat, _ = _git(root, "diff", "HEAD", "--stat")
    if not stat.strip():
        _, stat, _ = _git(root, "diff", "--stat")
    changes.stat = stat.strip()

    _, diff, _ = _git(root, "diff", "HEAD")
    changes.diff = diff[:DIFF_CHARS]
    return changes


def _mechanical_message(changes: ChangeSet, include_untracked: bool = False) -> str:
    """Fallback when no model is available. Honest, if blunt."""
    files = changes.pending(include_untracked)
    names = [Path(name).name for name in files[:3]]
    if not files:
        return "chore: 更新"
    if len(files) == 1:
        return f"chore: 更新 {names[0]}"
    return f"chore: 更新 {len(files)} 个文件（{'、'.join(names)} 等）"


def write_message(
    changes: ChangeSet, provider: Any = None, include_untracked: bool = False
) -> tuple[str, str]:
    """Return (message, source). source is 'model' / 'fallback' / 'skip'."""
    if provider is None:
        return _mechanical_message(changes, include_untracked), "fallback"
    extra = ""
    if include_untracked and changes.untracked:
        extra = "\n".join(f"新文件：{name}" for name in changes.untracked[:40]) + "\n\n"
    prompt = MESSAGE_PROMPT.format(
        stat=changes.stat or changes.describe(),
        diff=(extra + changes.diff) or "（没有可展示的 diff）",
    )
    try:
        from .provider import Done, TextDelta

        chunks: list[str] = []
        for piece in provider.stream([{"role": "user", "content": prompt}], []):
            if isinstance(piece, TextDelta):
                chunks.append(piece.text)
            elif isinstance(piece, Done):
                break
        text = "".join(chunks).strip()
    except Exception as exc:  # noqa: BLE001 - a broken model must not block the commit
        return (
            _mechanical_message(changes, include_untracked),
            f"fallback（模型不可用：{type(exc).__name__}）",
        )

    text = _clean(text)
    if not text:
        return _mechanical_message(changes, include_untracked), "fallback（模型没有返回可用文本）"
    return text, "model"


def _clean(text: str) -> str:
    """Strip the wrappers a model likes to add around a commit message."""
    body = text.strip()
    body = re.sub(r"^```[a-zA-Z]*\n?", "", body)
    body = re.sub(r"\n?```$", "", body)
    body = body.strip().strip('"').strip("“”").strip()
    # A model sometimes prefixes "提交信息：" or "Commit message:".
    body = re.sub(r"^(提交信息|commit message|message)\s*[:：]\s*", "", body, flags=re.I)
    lines = [line.rstrip() for line in body.splitlines()]
    while lines and not lines[0].strip():
        lines.pop(0)
    return "\n".join(lines[:12]).strip()


def commit(
    root: Path | str,
    message: str | None = None,
    include_untracked: bool = False,
    dry: bool = False,
    provider: Any = None,
) -> tuple[int, str, ChangeSet]:
    """Stage, commit, return (exit_code, message_used, changes)."""
    changes = inspect(root)
    if changes.problem:
        return 2, changes.problem, changes
    if not changes.everything:
        return 0, "", changes

    source = "manual"
    if not message:
        message, source = write_message(changes, provider, include_untracked)
    if not message.strip():
        message, source = _mechanical_message(changes, include_untracked), "fallback"

    if dry:
        return 0, message, changes

    # Stage. `add -A` only when the user asked for it: scratch files from a
    # session are the most common thing people do not want committed.
    add_args = ["add", "-A"] if include_untracked else ["add", "-u"]
    code, _, err = _git(changes.root, *add_args)
    if code != 0:
        return 3, f"git add 失败：{err.strip()}", changes

    code, out, err = _git(changes.root, "commit", "-m", message)
    if code != 0:
        return 3, (err.strip() or out.strip() or "git commit 失败"), changes
    return 0, message, changes


def head_sha(root: Path | str) -> str:
    code, out, _ = _git(Path(root).expanduser().resolve(), "rev-parse", "--short", "HEAD")
    return out.strip() if code == 0 else ""
