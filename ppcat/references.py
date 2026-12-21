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
* **Line ranges**: `@path:10`, `@path:10-20`, `@path:10-` attach only that
  slice (1-based, end clamped to the file length; header shows the actual
  range). Ranges are attached per (path, range), so `@a.py:1-5` and
  `@a.py:20-30` are two blocks; the whole-file form still works and wins over
  the range parse when a file name genuinely contains `:` + digits. A malformed
  or out-of-bounds range leaves the `@token` alone (out-of-bounds adds a note).
* A directory is not expanded; `glob` / `grep` are the tools for that.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import re
from pathlib import Path

MAX_FILES = 5
MAX_FILE_BYTES = 64 * 1024
MAX_TOTAL_BYTES = 200 * 1024
# A range reference may scan a bigger file than a whole-file reference (a
# 10-line slice of a 1 MB source file is exactly the use case), but not an
# unbounded one.
MAX_RANGE_FILE_BYTES = 4 * 1024 * 1024

# `@` at line start or after whitespace; lookbehind rejects `foo@bar`.
_AT = re.compile(r"(?<![^\s])@([^\s]+)")
_TRAILING = ".,;:!?)]}，。；：！？）】、`\"'"
_RANGE = re.compile(r"^(?P<base>.+?):(?P<start>\d+)(?:-(?P<end>\d*))?$")


def _resolve_path(root: Path, text: str) -> tuple[Path, str] | None:
    """(resolved file, workspace-relative posix path) or None.

    Only existing regular files inside the workspace qualify. `resolve()`
    follows symlinks first, so a link pointing outside the workspace is
    rejected by the same check.
    """
    candidate = Path(text)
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


def _resolve(root: Path, token: str) -> tuple[Path, str, int | None, int | None] | None:
    """(resolved file, relative path, start line, end line) or None.

    `start is None` means the whole file. Otherwise lines are 1-based and
    `end is None` means "to the end of the file"; a single-line reference has
    `end == start`. A file whose own name ends in `:digits` is tried as a
    whole path first, so the range parse never steals a real file name.
    """
    cleaned = token.rstrip(_TRAILING)
    if not cleaned:
        return None
    whole = _resolve_path(root, cleaned)
    if whole is not None:
        return whole[0], whole[1], None, None
    match = _RANGE.match(cleaned)
    if not match:
        return None
    base = match.group("base")
    if not base:
        return None
    found = _resolve_path(root, base)
    if found is None:
        return None
    start = int(match.group("start"))
    if start < 1:
        return None
    end_raw = match.group("end")
    if end_raw is None:          # `:10` -- exactly line 10
        end: int | None = start
    elif end_raw == "":          # `:10-` -- from line 10 to the end
        end = None
    else:                        # `:10-20`
        end = int(end_raw)
        if end < start:
            return None
    return found[0], found[1], start, end


def _range_display(rel: str, start: int | None, end: int | None, total_lines: int) -> tuple[str, int | None, int | None]:
    """Canonical display text for a reference plus the clamped (start, end)."""
    if start is None:
        return rel, None, None
    eff_end = total_lines if end is None else min(end, total_lines)
    if eff_end == start:
        return f"{rel}:{start}", start, eff_end
    return f"{rel}:{start}-{eff_end}", start, eff_end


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
        resolved, rel, start, end = found
        # A range token is identified by its (path, range), so two slices of
        # the same file attach independently; the whole-file key is just `rel`.
        key = rel if start is None else f"{rel}:{start}:{end if end is not None else ''}"
        if key in seen:
            continue
        if len(attached) >= MAX_FILES:
            notes.append(
                f"[reference skipped] @{token}: over the limit of {MAX_FILES} files"
            )
            seen.add(key)
            continue
        try:
            raw = resolved.read_bytes()
        except OSError as exc:
            notes.append(f"[reference skipped] @{token}: unreadable ({exc})")
            seen.add(key)
            continue
        if b"\x00" in raw[:4096]:
            notes.append(f"[reference skipped] @{token}: binary file")
            seen.add(key)
            continue
        content = raw.decode("utf-8", "replace")
        lines = content.splitlines()
        total_lines = len(lines)
        display, eff_start, eff_end = _range_display(rel, start, end, total_lines)
        if start is None:
            if len(raw) > MAX_FILE_BYTES:
                notes.append(
                    f"[reference skipped] @{token}: too large ({len(raw)} bytes > {MAX_FILE_BYTES})"
                )
                seen.add(key)
                continue
            body = content.rstrip("\n")
            line_count = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
            payload = raw
        else:
            if len(raw) > MAX_RANGE_FILE_BYTES:
                notes.append(
                    f"[reference skipped] @{token}: too large to scan for a line range "
                    f"({len(raw)} bytes > {MAX_RANGE_FILE_BYTES})"
                )
                seen.add(key)
                continue
            if eff_start is None or eff_start > total_lines:
                notes.append(
                    f"[reference skipped] @{token}: line range out of bounds "
                    f"(file has {total_lines} lines)"
                )
                seen.add(key)
                continue
            assert eff_end is not None
            body = "\n".join(lines[eff_start - 1:eff_end])
            payload = body.encode("utf-8")
            line_count = eff_end - eff_start + 1
            if len(payload) > MAX_FILE_BYTES:
                notes.append(
                    f"[reference skipped] @{token}: selected range too large "
                    f"({len(payload)} bytes > {MAX_FILE_BYTES})"
                )
                seen.add(key)
                continue
        if total + len(payload) > MAX_TOTAL_BYTES:
            notes.append(
                f"[reference skipped] @{token}: total attachment limit ({MAX_TOTAL_BYTES} bytes) reached"
            )
            seen.add(key)
            continue
        blocks.append(
            f"--- {display} ({line_count} lines, {len(payload)} bytes) ---\n{body}\n--- end {display} ---"
        )
        total += len(payload)
        attached.append(display)
        seen.add(key)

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
