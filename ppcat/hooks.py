"""Hooks: the place where behaviour gets intercepted, not just extended.

Plugins could already ADD tools. They could not STOP one from running, which
means the agent had no way to be governed: no audit, no redaction, no "ask me
before you delete anything". This module is that seam.

Two hook kinds, deliberately small:

* `before(call) -> Verdict`   allow / deny, optionally rewriting arguments
* `after(result) -> result`   redact, truncate, annotate

The approval gate is built on `before`, which is the point: adding a rule later
should not require touching the loop.

What this is NOT: a sandbox. A Python process cannot be sandboxed from itself.
A deny list stops accidents and careless prompts; it does not stop a determined
model, and the docs say so.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

# Commands that are almost never what the user meant. Not a sandbox: a speed
# bump for the three ways an agent most often destroys a working machine.
DANGEROUS_PATTERNS: list[tuple[str, str]] = [
    # `rm` with recursion AND force, in any spelling: -rf, -Rf, -fr, -r -f,
    # --recursive --force. Requiring the literal string "rm -rf" was trivially
    # bypassed by `rm --recursive --force /`, which is the same command.
    (r"\brm\b(?=[^\n]*(?:-[a-zA-Z]*[rR]|--recursive\b))"
     r"(?=[^\n]*(?:-[a-zA-Z]*[fF]|--force\b))",
     "rm 递归强制删除"),
    (r"\brm\b[^\n]*--no-preserve-root", "rm 针对根目录"),
    (r"\bmkfs(\.\w+)?\b", "格式化文件系统"),
    (r"\bdd\s+[^\n]*\bof=/dev/", "直接写块设备"),
    (r">\s*/dev/[sh]d[a-z]", "重定向到磁盘设备"),
    (r":\(\)\s*\{\s*:\|:&\s*\};:", "fork 炸弹"),
    (r"\bchmod\s+-R\s+777\s+/(\s|$)", "把根目录改成 777"),
    (r"\b(shutdown|reboot|halt|poweroff)\b", "关机/重启"),
    # Downloading and piping straight into a shell, from either tool.
    (r"\b(curl|wget|fetch)\b[^\n]*\|\s*(ba|z|k)?sh\b", "把网上下载的脚本直接执行"),
    (r"\bgit\s+push\s+[^\n]*--force\b", "强推覆盖远端"),
    # find / -delete removes files with no confirmation and no output.
    (r"\bfind\b[^\n]*\s-delete\b", "find -delete 批量删除"),
    # Destructive to WORK IN PROGRESS, not to the machine. An agent that has
    # just written code can silently throw it away with one of these.
    (r"\bgit\s+checkout\s+--", "git checkout -- 丢弃工作区改动"),
    (r"\bgit\s+checkout\s+(-[a-zA-Z]+\s+)?(\.|\*)(\s|$)", "git checkout . 丢弃工作区改动"),
    (r"\bgit\s+reset\s+[^\n]*--hard", "git reset --hard 丢弃提交"),
    (r"\bgit\s+clean\s+-[a-zA-Z]*[fd]", "git clean 删除未跟踪文件"),
    (r"\bgit\s+restore\b(?!\s+--staged)", "git restore 丢弃工作区改动"),
    (r"\bgit\s+stash\s+(drop|clear)\b", "git stash drop/clear 删除暂存"),
    # Windows equivalents. The kernel runs there too, and "it is a Unix filter"
    # is not an answer when `bash` dispatches to cmd.exe.
    (r"\bformat\s+[a-zA-Z]:", "format 格式化磁盘"),
    (r"\bdel\s+/[a-zA-Z]*[fsq]", "del 静默递归删除"),
    (r"\brmdir\s+/[a-zA-Z]*s", "rmdir 递归删除"),
    (r"\bRemove-Item\b[^\n]*-[a-zA-Z]*Recurse", "Remove-Item -Recurse"),
    (r"\bcipher\s+/w", "cipher /w 擦除磁盘"),
]


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class Verdict:
    allowed: bool = True
    reason: str = ""
    rewrite: dict[str, Any] | None = None
    needs_approval: bool = False

    @classmethod
    def allow(cls) -> "Verdict":
        return cls(allowed=True)

    @classmethod
    def deny(cls, reason: str) -> "Verdict":
        return cls(allowed=False, reason=reason)

    @classmethod
    def ask(cls, reason: str) -> "Verdict":
        return cls(allowed=False, reason=reason, needs_approval=True)


class Policy:
    """Rules for what a tool call may do.

    Order matters and is boring on purpose: deny list, then allow list, then
    dangerous-command patterns, then the approver. First objection wins.
    """

    def __init__(
        self,
        deny: Sequence[str] = (),
        allow: Sequence[str] = (),
        ask: Sequence[str] = (),
        dangerous: bool = False,
        approver: Callable[[ToolCall, str], bool] | None = None,
    ):
        self.deny = {_norm(n) for n in deny}
        self.allow = {_norm(n) for n in allow}
        self.ask = {_norm(n) for n in ask}
        self.dangerous = dangerous
        self.approver = approver
        self.blocked: list[dict[str, Any]] = []

    @property
    def active(self) -> bool:
        return bool(self.deny or self.allow or self.ask or self.dangerous)

    def describe(self) -> dict[str, Any]:
        return {
            "deny": sorted(self.deny),
            "allow": sorted(self.allow),
            "ask": sorted(self.ask),
            "dangerous": self.dangerous,
            "has_approver": self.approver is not None,
            "blocked": len(self.blocked),
        }

    def check(self, call: ToolCall) -> Verdict:
        name = _norm(call.name)

        if name in self.deny:
            return self._record(call, f"工具 {name} 被策略禁止（deny 列表）")

        if self.allow and name not in self.allow:
            return self._record(
                call, f"工具 {name} 不在允许列表里（当前只允许：{', '.join(sorted(self.allow))}）"
            )

        if self.dangerous:
            # Inspect any argument that looks like a shell command, not just the
            # tools we happen to know: a plugin can register `my_shell` and the
            # name-based check let `rm -rf /` straight through.
            command = str(
                call.arguments.get("command")
                or call.arguments.get("cmd")
                or call.arguments.get("script")
                or ""
            )
            if not command:
                command = " ".join(str(v) for v in call.arguments.values() if isinstance(v, str))
            for pattern, label in DANGEROUS_PATTERNS:
                if re.search(pattern, command):
                    return self._record(call, f"命令命中危险模式（{label}），已拦截。如果确实要执行，请用户明确要求。")

        if name in self.ask:
            if self.approver is None:
                return self._record(
                    call,
                    f"工具 {name} 需要用户批准，但当前没有可交互的批准通道（非终端环境）。"
                    f"请先把要执行的内容告诉用户，让用户确认后再调用。",
                    needs_approval=True,
                )
            if not self.approver(call, f"调用 {name}"):
                return self._record(call, f"用户拒绝了 {name} 的调用。", needs_approval=True)

        return Verdict.allow()

    def _record(self, call: ToolCall, reason: str, needs_approval: bool = False) -> Verdict:
        entry = {
            "tool": call.name,
            "arguments": _short_args(call.arguments),
            "reason": reason,
        }
        self.blocked.append(entry)
        return Verdict(allowed=False, reason=reason, needs_approval=needs_approval)


class HookChain:
    """Policy plus plugin hooks, evaluated in a fixed order.

    Policy first: a plugin may refuse what policy allowed, but it cannot undo a
    refusal. That direction matters -- a plugin should not be able to weaken the
    operator's rules by registering a hook that waves things through.
    """

    def __init__(self, policy: Policy | None = None):
        self.policy = policy
        self.before: list[Callable[[ToolCall], Any]] = []
        self.after: list[Callable[[Any], Any]] = []

    @property
    def active(self) -> bool:
        return bool(self.before or self.after or (self.policy is not None and self.policy.active))

    def check(self, call: ToolCall) -> Verdict:
        if self.policy is not None and self.policy.active:
            verdict = self.policy.check(call)
            if not verdict.allowed:
                return verdict
        for hook in self.before:
            try:
                outcome = hook(call)
            except Exception as exc:  # noqa: BLE001 - a bad plugin hook is not a veto
                continue
            if outcome is None:
                continue
            if isinstance(outcome, Verdict):
                if not outcome.allowed:
                    return outcome
            elif isinstance(outcome, str) and outcome:
                return Verdict.deny(outcome)
        return Verdict.allow()

    def transform(self, result: Any) -> Any:
        for hook in self.after:
            try:
                updated = hook(result)
            except Exception:  # noqa: BLE001
                continue
            if updated is not None:
                result = updated
        return result


def from_settings(settings: Any) -> Policy:
    """Build a policy from the config object the CLI and web share."""
    deny = list(getattr(settings, "deny_tools", []) or [])
    confirm = list(getattr(settings, "confirm_tools", []) or [])
    dangerous = bool(getattr(settings, "block_dangerous", False))
    return Policy(deny=deny, ask=confirm, dangerous=dangerous)


def stdin_approver(call: ToolCall, reason: str) -> bool:
    """Interactive approval for a real terminal. Never used in the web shell."""
    import sys

    if not sys.stdin.isatty():
        return False
    detail = _short_args(call.arguments, limit=300)
    print(f"\n[需要批准] {reason}\n  参数: {detail}", file=sys.stderr)
    try:
        answer = input("  允许执行吗？[y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return answer in ("y", "yes", "是")


def _norm(name: str) -> str:
    return "-".join(str(name).strip().lower().split())


def _short_args(arguments: dict[str, Any], limit: int = 160) -> str:
    text = ", ".join(f"{k}={str(v)[:60]}" for k, v in (arguments or {}).items())
    return text[:limit]
