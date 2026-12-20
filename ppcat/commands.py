"""Custom prompt commands: `.ppcat/commands/<name>.md` -> `/name ...`.

The pattern every mature coding agent converged on: a Markdown file with a
one-line header and a prompt template, invoked by typing `/name` plus
arguments. It is the cheapest way to package a repeated instruction ("review
this diff for X", "write a commit message in our style") without a plugin, and
it is data, not code -- a command cannot run anything on its own.

Shape:

    ---
    description: 审查一段改动
    argument-hint: <path or diff>
    ---
    Review the following for correctness first, style second. Report only
    findings, no summary. Target: $ARGUMENTS

Rules, all deliberate:

* A file command is a **prompt** command: it expands into the user message.
  Code-executing commands stay in plugins (`ctx.add_command`) or the web's
  `/api/commands`, so "typing /foo" never silently executes a command that a
  cloned repository put in .ppcat/commands.
* `$ARGUMENTS` is the rest of the line (and any following lines). `$1`..`$9`
  are whitespace-separated words. No shell quoting, no substitution into the
  name itself.
* Unknown `/something` is left untouched (it may be a path or a web plugin
  command), so this cannot break anything that already works.
* Project-level only (`.ppcat/commands/` under the workspace root). No home
  directory lookup: what runs should be what the workspace says.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .skills import parse_frontmatter

COMMANDS_SUBDIR = (".ppcat", "commands")
LEGACY_SUBDIRS = ((".agentkit", "commands"),)


@dataclass
class PromptCommand:
    name: str
    description: str
    args_hint: str
    body: str
    path: Path


def _parse(path: Path) -> PromptCommand | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    meta, body = parse_frontmatter(text)
    name = str(meta.get("name") or path.stem).strip().lstrip("/")
    if not name:
        return None
    return PromptCommand(
        name=name,
        description=" ".join(str(meta.get("description") or "").split()),
        args_hint=" ".join(str(meta.get("argument-hint") or meta.get("arguments") or "").split()),
        body=body.strip(),
        path=path,
    )


def load(workspace: Path | str | None) -> dict[str, PromptCommand]:
    """Every project prompt command, sorted by name. Missing dir = no commands."""
    if not workspace:
        return {}
    root = Path(workspace)
    found: dict[str, PromptCommand] = {}
    for subdir in (COMMANDS_SUBDIR,) + LEGACY_SUBDIRS:
        base = root.joinpath(*subdir)
        if not base.is_dir():
            continue
        for path in sorted(base.glob("*.md")):
            if path.name.startswith("."):
                continue
            command = _parse(path)
            if command is not None and command.name not in found:
                found[command.name] = command
    return found


def expand(workspace: Path | str | None, message: str) -> tuple[str, str | None]:
    """Expand `/name args` into the template body.

    Returns (text, command_name). When the message is not a known command the
    text is returned unchanged with None, so callers can always call this.
    """
    text = str(message or "")
    if not text.startswith("/") or text.startswith("//"):
        return text, None
    rest = text[1:]
    lines = rest.split("\n", 1)
    head_line = lines[0]
    name, _, inline_args = head_line.partition(" ")
    name = name.strip()
    if not name:
        return text, None
    commands = load(workspace)
    command = commands.get(name)
    if command is None:
        return text, None
    arguments = (inline_args + ("\n" + lines[1] if len(lines) > 1 else "")).strip()
    body = command.body
    if not body:
        # A file with no body is still a command: it just forwards the args.
        body = "$ARGUMENTS"
    body = body.replace("$ARGUMENTS", arguments)
    if re.search(r"\$[1-9]", body):
        words = arguments.split()
        body = re.sub(
            r"\$([1-9])",
            lambda m: words[int(m.group(1)) - 1] if int(m.group(1)) <= len(words) else "",
            body,
        )
    if not body.strip():
        return text, None
    return body, command.name


def describe(workspace: Path | str | None) -> list[str]:
    """One display line per command, for `ppcat commands`."""
    lines: list[str] = []
    for name, command in sorted(load(workspace).items()):
        hint = f" {command.args_hint}" if command.args_hint else ""
        description = command.description or command.body.splitlines()[0][:80] if command.body else ""
        lines.append(f"/{name}{hint:<18} {description}".rstrip())
    return lines
