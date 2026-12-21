"""`@file` references in a user message.

A user can point the model at a file with `@path` (relative to the workspace,
or absolute inside it). Before the message is recorded, every regular file
named this way is read and appended to the message as a labelled block, and
its path is recorded in the log (`references`) so a replay can see what was
attached. The user's own words and the `@token` stay in place — the block is
appended, not substituted.

Rules, each deliberate:

* `@` counts only at the start of a line or after whitespace. `foo@bar.com`,
  `user@host` and `@cache` used mid-sentence are not path tokens.
* A token is expanded **only when it names an existing regular file inside the
  workspace**. Missing paths, directories, emails, URLs and anything that
  escapes the workspace (`../x`, an absolute outside path) are left exactly as
  typed — turning a typo or a mention into an error would make `@` unusable.
* A trailing punctuation character (`, . ; : ! ? ) ] } ， 。 ； ： ！ ？ ） 】 、` ` " '`)
  is not part of the path: `see @notes.md.` still references `notes.md`.
* Limits: at most MAX_FILES files, each at most MAX_FILE_BYTES, total
  MAX_TOTAL_BYTES. A file that exists but cannot be attached (too large,
  binary, unreadable, over a limit) keeps its `@token` and adds one
  `[reference skipped]` note with the reason — dropping it silently would let
  the model guess at content it never saw.
* The same file referenced twice is attached once.
* A directory is not expanded; `glob` / `grep` are the tools for that.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import re
from pathlib import Path

MAX_FILES = 5
MAX_FILE_BYTES = 64 * 1024
MAX_TOTAL_BYTES = 200 * 1024

# `@` at line start or after whitespace; lookbehind rejects `foo@bar`.
_AT = re.compile(r"(?<![^\s])@([^\s]+)")
_TRAILING = ".,;:!?)]}，。；：！？）】、`\"'"


def _resolve(root: Path, token: str) -> tuple[Path, str] | None:
    """(resolved file, workspace-relative posix path) or None.

    Only existing regular files inside the workspace qualify. `resolve()`
    follows symlinks first, so a link pointing outside the workspace is
    rejected by the same check.
    """
    cleaned = token.rstrip(_TRAILING)
    if not cleaned:
        return None
    candidate = Path(cleaned)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    try:
        rel = resolved.relative_to(root)
    except ValueError:
        return None
    if not resolved.is_file():
        return None
    return resolved, rel.as_posix()


def expand(workspace: Path | str | None, message: str) -> tuple[str, list[str]]:
    """Attach files referenced as `@path`; returns (text, attached paths)."""
    text = str(message or "")
    if "@" not in text or not workspace:
        return text, []
    try:
        root = Path(workspace).resolve()
    except OSError:
        return text, []
    if not root.is_dir():
        return text, []

    attached: list[str] = []
    blocks: list[str] = []
    notes: list[str] = []
    seen: set[str] = set()
    total = 0
    for match in _AT.finditer(text):
        token = match.group(1)
        found = _resolve(root, token)
        if found is None:
            continue
        resolved, rel = found
        if rel in seen:
            continue
        if len(attached) >= MAX_FILES:
            notes.append(
                f"[reference skipped] @{token}: over the limit of {MAX_FILES} files"
            )
            seen.add(rel)
            continue
        try:
            raw = resolved.read_bytes()
        except OSError as exc:
            notes.append(f"[reference skipped] @{token}: unreadable ({exc})")
            seen.add(rel)
            continue
        if b"\x00" in raw[:4096]:
            notes.append(f"[reference skipped] @{token}: binary file")
            seen.add(rel)
            continue
        if len(raw) > MAX_FILE_BYTES:
            notes.append(
                f"[reference skipped] @{token}: too large ({len(raw)} bytes > {MAX_FILE_BYTES})"
            )
            seen.add(rel)
            continue
        if total + len(raw) > MAX_TOTAL_BYTES:
            notes.append(
                f"[reference skipped] @{token}: total attachment limit ({MAX_TOTAL_BYTES} bytes) reached"
            )
            seen.add(rel)
            continue
        content = raw.decode("utf-8", "replace")
        body = content.rstrip("\n")
        line_count = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
        blocks.append(
            f"--- {rel} ({line_count} lines, {len(raw)} bytes) ---\n{body}\n--- end {rel} ---"
        )
        total += len(raw)
        attached.append(rel)
        seen.add(rel)

    if not blocks and not notes:
        return text, []
    parts: list[str] = []
    if blocks:
        parts.append("[referenced files]")
        parts.extend(blocks)
    if notes:
        parts.append("[reference notes]")
        parts.extend(notes)
    return text.rstrip() + "\n\n" + "\n\n".join(parts), attached
