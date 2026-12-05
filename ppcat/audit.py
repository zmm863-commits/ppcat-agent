"""Change audit: did this run actually change anything?

The completion gate proves the tests pass. It cannot prove the work still
exists: an agent can write a fix, run `git checkout -- .`, and leave a green
tree. That happened once during development, and the gate reported success.

This module answers the missing question with git, and does nothing at all when
git is unavailable or the directory is not a repository -- the kernel must keep
working on machines that have never seen a .git directory.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


# The agent writes its own session log into the workspace. Counting that as a
# "change" would make the audit always report work that nobody did.
IGNORED_PREFIXES = (".ppcat", ".agentkit", "__pycache__")
IGNORED_SUFFIXES = (".pyc", ".pyo")


def _ignore(path: str) -> bool:
    cleaned = path.strip().strip("/")
    for prefix in IGNORED_PREFIXES:
        # git reports an untracked directory as "dir/", so compare both ways:
        # stripping the slash first would make the prefix never match.
        if cleaned == prefix or cleaned.startswith(prefix + "/"):
            return True
    if any(cleaned.endswith(suffix) for suffix in IGNORED_SUFFIXES):
        return True
    return any(f"{prefix}/" in cleaned for prefix in IGNORED_PREFIXES)


@dataclass
class ChangeAudit:
    is_repo: bool = False
    changed: list[str] = field(default_factory=list)
    insertions: int = 0
    deletions: int = 0
    note: str = ""

    @property
    def touched(self) -> int:
        return len(self.changed)

    def summary(self) -> str:
        if not self.is_repo:
            return self.note or "不是 git 仓库，无法审计变更"
        if not self.changed:
            return "本轮没有任何文件变更"
        return f"{self.touched} 个文件变更，+{self.insertions} −{self.deletions}"


def audit_changes(root: Path | str, timeout: float = 20.0) -> ChangeAudit:
    """Summarise working-tree changes under `root`. Never raises."""
    root = Path(root)
    git = shutil.which("git")
    if git is None:
        return ChangeAudit(note="没有 git，跳过变更审计")
    if not (root / ".git").exists() and not _in_repo(root, git):
        return ChangeAudit(note="不是 git 仓库，跳过变更审计")

    try:
        status = subprocess.run(
            [git, "-C", str(root), "status", "--porcelain"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
        shortstat = subprocess.run(
            [git, "-C", str(root), "diff", "--shortstat", "HEAD"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return ChangeAudit(note=f"git 调用失败：{exc}")

    if status.returncode != 0:
        return ChangeAudit(note=f"git status 失败：{status.stderr.strip()[:120]}")

    changed = [
        line[3:]
        for line in status.stdout.splitlines()
        if line.strip() and not _ignore(line[3:])
    ]
    audit = ChangeAudit(is_repo=True, changed=changed)
    text = shortstat.stdout.strip()
    if text and changed:
        audit.insertions = _number(text, "insertion")
        audit.deletions = _number(text, "deletion")
    return audit


def _in_repo(root: Path, git: str) -> bool:
    try:
        proc = subprocess.run(
            [git, "-C", str(root), "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def _number(text: str, word: str) -> int:
    import re

    match = re.search(rf"(\d+) {word}", text)
    return int(match.group(1)) if match else 0
