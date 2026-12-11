"""Model settings: one place that knows how to describe and build a provider.

The settings page needs three things the CLI already does implicitly:

1. a serialisable form of the model configuration (so the browser can show it),
2. a builder (so a change takes effect without restarting),
3. a writer that updates `ppcat.toml` **without destroying its comments**.

The last one is why this module exists at all: the starter config is heavily
commented, and a naive rewrite would silently throw all of that away.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
import re
import sys
import stat
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .provider import DemoProvider, MockProvider, OpenAICompatProvider, Provider

SECRETS_FILE = "secrets.env"
SECRETS_KEY = "PPCAT_API_KEY"

# Written by the settings page, in this order, so the file stays readable.
MANAGED_KEYS = [
    "provider",
    "model",
    "base_url",
    "api_key_env",
    "env_file",
    "persona",
    "token_limit",
    "max_steps",
    "max_tokens",
    "retries",
    "isolate_sessions",
]


@dataclass
class ModelSettings:
    provider: str = "demo"
    model: str = ""
    base_url: str = ""
    api_key_env: str = ""
    env_file: str = ""
    persona: str = ""
    token_limit: int = 12000
    max_steps: int = 12
    max_tokens: int = 8192
    retries: int = 3
    # When true, each session's tools are rooted in its own directory, so a new
    # conversation cannot see files an earlier one left in the workspace.
    isolate_sessions: bool = False
    # Governance: the tool-level approval gate.
    deny_tools: list[str] = field(default_factory=list)
    confirm_tools: list[str] = field(default_factory=list)
    block_dangerous: bool = False
    # Transient: set by the settings form when the user types a key. Never sent
    # back to the browser, never logged.
    api_key: str = field(default="", repr=False)

    def public(self) -> dict[str, Any]:
        """What the browser is allowed to see."""
        data = asdict(self)
        data.pop("api_key", None)
        data["has_key"] = bool(self.api_key) or bool(self._key_from_env())
        data["key_source"] = self.key_source()
        return data

    def key_source(self) -> str:
        if self.api_key:
            return "刚刚填写（未保存）"
        if self.api_key_env and os.environ.get(self.api_key_env):
            return f"环境变量 {self.api_key_env}"
        path = Path(self.env_file).expanduser() if self.env_file else None
        if path and path.is_file() and SECRETS_KEY in path.read_text(encoding="utf-8", errors="replace"):
            return f"密钥文件 {path.name}"
        if self.api_key_env:
            return f"环境变量 {self.api_key_env}（未设置）"
        return "没有配置 key"

    def _key_from_env(self) -> str:
        if self.api_key_env:
            value = os.environ.get(self.api_key_env)
            if value:
                return value
        if self.env_file:
            path = Path(self.env_file).expanduser()
            if path.is_file():
                for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                    name, _, value = line.partition("=")
                    if name.strip() == (self.api_key_env or SECRETS_KEY) and value.strip():
                        return value.strip()
                for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                    name, _, value = line.partition("=")
                    if name.strip() == SECRETS_KEY and value.strip():
                        return value.strip()
        return ""

    def resolve_key(self) -> str:
        return self.api_key or self._key_from_env()

    def build(self) -> Provider:
        kind = (self.provider or "demo").strip().lower()
        if kind in ("demo", "mock"):
            return MockProvider([]) if kind == "mock" else DemoProvider()
        return OpenAICompatProvider(
            model=self.model or "gpt-4o-mini",
            base_url=self.base_url or None,
            api_key=self.resolve_key() or None,
            api_key_env=self.api_key_env or "OPENAI_API_KEY",
            max_tokens=self.max_tokens,
            include_usage=True,
        )

    def validate(self) -> str:
        """Return an error message, or "" when the settings look usable."""
        kind = (self.provider or "").strip().lower()
        if kind not in ("demo", "mock", "openai"):
            return f"provider 只能是 demo / mock / openai，收到 {self.provider!r}"
        if kind == "openai":
            if not self.model.strip():
                return "接真模型需要填 model"
            if not self.base_url.strip():
                return "接真模型需要填 base_url"
            if not self.resolve_key():
                return f"没有找到 API key：填一个，或者设置环境变量 {self.api_key_env or '（未命名）'}"
            if not (self.base_url.startswith("http://") or self.base_url.startswith("https://")):
                return "base_url 要以 http:// 或 https:// 开头"
        if self.token_limit < 2000:
            return "token_limit 太小（至少 2000）"
        if self.max_steps < 1:
            return "max_steps 至少 1"
        return ""


def secrets_path() -> Path:
    home = Path((os.environ.get("PPCAT_HOME") or os.environ.get("AGENTKIT_HOME")
             or (Path.home() / ".ppcat" if (Path.home() / ".ppcat").exists() or not (Path.home() / ".agentkit").exists()
                 else Path.home() / ".agentkit")))
    return home / SECRETS_FILE


def save_secret(key: str) -> Path:
    """Store a pasted key with 0600 and point the config at this file."""
    path = secrets_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, f"# written by the ppcat settings page\n{SECRETS_KEY}={key}\n")
    from .plat import set_private_perms

    enforced, note = set_private_perms(path)
    if not enforced:
        # Never pretend a secret is private when the OS would not make it so.
        print(f"[warn] {path}: {note}", file=sys.stderr)
    return path


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Write a file atomically: unique temp file, fsync, then os.replace.

    A crash mid-write used to truncate the config. The temp name is unique
    (mkstemp) rather than `<name>.tmp`: a fixed name means one leftover file
    from a previous crash blocks every future save with FileExistsError, which
    is worse than the bug being fixed.
    """
    import tempfile

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _split_comment(line: str) -> tuple[str, str]:
    """Split a TOML line into code and trailing comment, respecting strings."""
    quote = ""
    escaped = False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and quote:
            escaped = True
            continue
        if quote:
            if ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
            continue
        if ch == "#":
            return line[:i].rstrip(), line[i:]
    return line, ""


def update_toml(path: Path, values: dict[str, Any], section: str = "agent") -> None:
    """Update keys in place, keeping comments and every other section.

    Rewriting the file with a TOML writer would drop the commented starter
    template, which is the only documentation a new user has.
    """
    path = Path(path)
    if not path.is_file():
        atomic_write_text(path, f"[{section}]\n")
    lines = path.read_text(encoding="utf-8").splitlines()

    def fmt(value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, (list, tuple)):
            # Without this branch a list became the STRING "['bash']": valid
            # TOML, wrong type, and `config.py` drops a non-list on the next
            # start -- so deny_tools/confirm_tools saved from the settings page
            # worked until the process restarted and then silently vanished.
            return "[" + ", ".join(fmt(item) for item in value) + "]"
        # Newlines must become escapes. A literal newline inside a basic string
        # produces a file that cannot be parsed, and the settings page is
        # exactly where a multi-line persona comes from.
        escaped = (
            str(value)
            .replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
            .replace("\t", "\\t")
        )
        return f'"{escaped}"'

    header = f"[{section}]"
    try:
        start = lines.index(header)
    except ValueError:
        lines.append("")
        lines.append(header)
        start = len(lines) - 1
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].strip().startswith("[") and not lines[i].strip().startswith("[["):
            end = i
            break

    remaining = dict(values)
    for i in range(start + 1, end):
        stripped = lines[i].strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in remaining:
            _, comment = _split_comment(lines[i])
            new_line = f"{key} = {fmt(remaining.pop(key))}"
            lines[i] = f"{new_line}  {comment}" if comment else new_line
    insert_at = end
    for key, value in remaining.items():
        lines.insert(insert_at, f"{key} = {fmt(value)}")
        insert_at += 1
    atomic_write_text(path, "\n".join(lines) + "\n")


def mask(text: str, keep: int = 4) -> str:
    text = (text or "").strip()
    if len(text) <= keep * 2:
        return "***"
    return f"{text[:keep]}…{text[-keep:]}"


def from_namespace(ns: Any) -> ModelSettings:
    """Build settings from parsed CLI args, so the page starts from reality."""
    return ModelSettings(
        provider=getattr(ns, "provider", "demo") or "demo",
        model=getattr(ns, "model", "") or "",
        base_url=getattr(ns, "base_url", "") or "",
        api_key_env=getattr(ns, "api_key_env", "") or "",
        env_file=getattr(ns, "env_file", "") or "",
        persona=getattr(ns, "persona", "") or "",
        token_limit=int(getattr(ns, "token_limit", 12000) or 12000),
        max_steps=int(getattr(ns, "max_steps", 12) or 12),
        max_tokens=int(getattr(ns, "max_tokens", 8192) or 8192),
        retries=int(getattr(ns, "retries", 3) or 3),
        isolate_sessions=bool(getattr(ns, "isolate_sessions", False)),
        # Governance travels with the settings, not beside them. Before this,
        # `ppcat web --deny-tool bash --block-dangerous` parsed the flags,
        # reported them in --help, and then dropped them on the floor: the web
        # policy is built from these settings, so the gates never turned on.
        # Both spellings are read because the CLI uses the singular dest and a
        # config file uses the plural one.
        deny_tools=_merge(getattr(ns, "deny_tools", None), getattr(ns, "deny_tool", None)),
        confirm_tools=_merge(
            getattr(ns, "confirm_tools", None), getattr(ns, "confirm_tool", None)
        ),
        block_dangerous=bool(getattr(ns, "block_dangerous", False)),
    )


def _merge(*values: Any) -> list[str]:
    """Union of the singular/plural spellings, order preserved, no duplicates."""
    out: list[str] = []
    for value in values:
        for item in value or []:
            name = str(item).strip()
            if name and name not in out:
                out.append(name)
    return out


def looks_like_key(text: str) -> bool:
    return bool(re.match(r"^(sk-|[A-Za-z0-9_-]{16,})", (text or "").strip()))
