"""Checkpoints: snapshots of a file before a write tool touches it.

Why this exists: a coding agent that can write files with confidence needs a
way back. "Review the diff and fix it by hand" is not a plan when the agent
already overwrote three files in a row. The mature tools answer this with
per-turn snapshots (a shadow git repo, an automatic commit, or file copies);
ppcat cannot assume git is installed and does not auto-commit, so this is the
smallest design that keeps those promises:

  * **per file, before every write** — when `write_file` or `edit` is about to
    touch a path, the file's current contents (or the fact that it did not
    exist) are copied under `.ppcat/checkpoints/<session-id>/files/<seq>/`.
    Nothing else in the workspace is touched.
  * **timeline** — every write gets its own numbered snapshot (`seq` 1, 2, 3 …
    in the order the writes happen, across all files). `restore` with no
    target goes back to before the session started; `restore --to K` goes back
    to just before the K-th file write: for each path, the first write at or
    after K is undone by putting that write's pre-state back; paths that were
    never touched at or after K are left alone.
  * **manifest is a JSONL ledger** — one line per write: `seq`, `path`,
    whether the file existed, the backup's relative path, size and sha256.
    A missing backup or a hash mismatch is reported, never silently overwritten.
  * **`restore` is explicit** — `ppcat restore <log>` (or `--last`) applies the
    snapshots; `--dry-run` prints the plan, `--path` narrows it to one file,
    `--list` shows the timeline and `--purge` removes this session's snapshots.
  * **size caps** — a single file over `MAX_FILE_BYTES`, or a session whose
    snapshots would exceed `MAX_TOTAL_BYTES`, is recorded as skipped instead of
    copied; a restore reports exactly which files it could not bring back.

Honest limits, stated in the docs too:

  * only tools that **declare which argument is a file path** are covered
    (`Tool.writes`), i.e. the built-in `write_file` and `edit`; `bash` can
    change anything and is not snapshotted, and neither are MCP/plugin tools;
  * snapshots live until `--purge` (no automatic retention yet);
  * a file's *state before the session's first touch* is always available,
    and any intermediate state is addressable through `--to K`.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MANIFEST_NAME = "manifest.jsonl"
FILES_DIR = "files"
# A 2 MB source file is every practical edit target; beyond this a copy per
# write would cost more disk than the edit is worth. Recorded as skipped so a
# restore can say exactly which files it could not bring back.
MAX_FILE_BYTES = 2 * 1024 * 1024
# One session that edits the same file a hundred times should not be able to
# fill the disk with snapshots. Hitting this cap turns later writes into
# "skipped" entries; the first N versions still restore fine.
MAX_TOTAL_BYTES = 20 * 1024 * 1024


def checkpoint_dir_for(log_path: Path | str) -> Path:
    """Where a session's snapshots live, derived from its log path.

    Normal layout: `<ws>/.ppcat/sessions/<id>.jsonl` ->
    `<ws>/.ppcat/checkpoints/<id>/`. For a log parked anywhere else, a sibling
    `<log>.checkpoints/` keeps the data next to its session instead of guessing.
    """
    path = Path(log_path)
    parent = path.parent
    if parent.name == "sessions" and parent.parent.name in (".ppcat", ".agentkit"):
        return parent.parent / "checkpoints" / path.stem
    return parent / f"{path.stem}.checkpoints"


@dataclass
class RestoreOp:
    action: str      # "restore" | "delete" | "skip" | "already-absent"
    path: str        # workspace-relative posix path
    detail: str = ""
    entry: dict[str, Any] | None = None


class CheckpointStore:
    """Read/write snapshots for one session. Thread-safe within the process."""

    def __init__(self, root: Path | str, directory: Path | str):
        self.root = Path(root).resolve()
        self.dir = Path(directory)
        self.manifest = self.dir / MANIFEST_NAME
        self._lock = threading.Lock()
        self._entries: list[dict[str, Any]] | None = None

    # -- manifest -----------------------------------------------------------

    def _load(self) -> list[dict[str, Any]]:
        """The manifest, in order. Entries written before `seq` existed get
        their line number as seq, so old checkpoints still have a timeline."""
        if self._entries is not None:
            return self._entries
        entries: list[dict[str, Any]] = []
        if self.manifest.is_file():
            try:
                lines = self.manifest.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                lines = []
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue                    # a torn tail line is skipped, not fatal
                if not isinstance(entry, dict) or not entry.get("path"):
                    continue
                try:
                    seq = int(entry.get("seq") or 0)
                except (TypeError, ValueError):
                    seq = 0
                if seq <= 0:
                    seq = len(entries) + 1
                entry["seq"] = seq
                entries.append(entry)
        self._entries = entries
        return entries

    def entries(self) -> list[dict[str, Any]]:
        """Every snapshot entry (copy of the list), oldest write first."""
        return list(self._load())

    def raw_entries(self) -> list[dict[str, Any]]:
        """Backwards-compatible alias of :meth:`entries`."""
        return self.entries()

    def first_by_path(self) -> dict[str, dict[str, Any]]:
        first: dict[str, dict[str, Any]] = {}
        for entry in self._load():
            rel = str(entry.get("path") or "")
            if rel and rel not in first:
                first[rel] = entry
        return first

    def max_seq(self) -> int:
        return max((int(e.get("seq") or 0) for e in self._load()), default=0)

    # -- write side ---------------------------------------------------------

    def backup(self, target: Path, call_id: str = "") -> dict[str, Any] | None:
        """Snapshot `target` before a tool changes it.

        Every write gets its own entry and seq -- that is what makes `--to K`
        possible. Returns the new entry.
        """
        from .events import now

        # 目标统一 resolve 成与 self.root 同一种形态再求相对路径。Windows 上
        # tempfile 等会给出 8.3 短路径（如 RUNNER~1），而 root 在构造函数里
        # 已 resolve 成长路径，直接 relative_to 会因前缀不同抛 ValueError。
        target = Path(target).resolve()
        rel = target.relative_to(self.root).as_posix()
        with self._lock:
            entries = self._load()
            seq = self.max_seq() + 1
            entry: dict[str, Any] = {
                "seq": seq,
                "path": rel,
                "existed": False,
                "backup": "",
                "size": 0,
                "sha256": "",
                "call_id": str(call_id or ""),
                "at": now(),
                "skipped": "",
            }
            if target.is_file():
                entry["existed"] = True
                try:
                    size = target.stat().st_size
                except OSError as exc:
                    entry["skipped"] = f"stat failed: {exc}"
                else:
                    entry["size"] = size
                    spent = sum(int(e.get("size") or 0) for e in entries)
                    if size > MAX_FILE_BYTES:
                        entry["skipped"] = (
                            f"too large to snapshot ({size} bytes > {MAX_FILE_BYTES})"
                        )
                    elif spent + size > MAX_TOTAL_BYTES:
                        entry["skipped"] = (
                            f"session snapshot budget exceeded ({spent + size} > {MAX_TOTAL_BYTES})"
                        )
                    else:
                        try:
                            blob = target.read_bytes()
                        except OSError as exc:
                            entry["skipped"] = f"read failed: {exc}"
                        else:
                            backup_rel = f"{FILES_DIR}/{seq}/{rel}"
                            backup_path = self.dir / backup_rel
                            backup_path.parent.mkdir(parents=True, exist_ok=True)
                            tmp = backup_path.with_name(backup_path.name + ".tmp")
                            tmp.write_bytes(blob)
                            os.replace(tmp, backup_path)
                            entry["backup"] = backup_rel
                            entry["sha256"] = hashlib.sha256(blob).hexdigest()
            elif target.exists():
                # A directory (or something that is not a regular file): never
                # copied and never deleted by restore, but recorded so the
                # session's footprint is complete.
                entry["skipped"] = "not a regular file"
            self.dir.mkdir(parents=True, exist_ok=True)
            with self.manifest.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
                handle.flush()
            entries.append(entry)
            return entry

    # -- restore planning ---------------------------------------------------

    def _safe_target(self, rel: str) -> Path | None:
        candidate = (self.root / rel).resolve()
        if candidate != self.root and self.root not in candidate.parents:
            return None
        return candidate

    def _op_for(self, rel: str, entry: dict[str, Any]) -> tuple[RestoreOp | None, str | None]:
        """What restoring to *entry's pre-state* means for one path."""
        target = self._safe_target(rel)
        if target is None:
            return None, f"{rel}: 路径逃出了工作区，拒绝恢复"
        skipped = str(entry.get("skipped") or "")
        if skipped:
            return RestoreOp("skip", rel, skipped, entry), None
        if entry.get("existed"):
            backup_rel = str(entry.get("backup") or "")
            backup = (self.dir / backup_rel).resolve() if backup_rel else None
            if backup is None or not backup.is_file():
                return (
                    RestoreOp("skip", rel, "备份文件缺失", entry),
                    f"{rel}: 备份文件缺失（{backup_rel or '未记录'}）",
                )
            if self.dir.resolve() not in backup.parents:
                return (
                    RestoreOp("skip", rel, "备份路径异常", entry),
                    f"{rel}: 备份路径异常，拒绝读取",
                )
            try:
                blob = backup.read_bytes()
            except OSError as exc:
                return (
                    RestoreOp("skip", rel, f"读备份失败：{exc}", entry),
                    f"{rel}: 读备份失败 {exc}",
                )
            digest = hashlib.sha256(blob).hexdigest()
            if entry.get("sha256") and digest != entry["sha256"]:
                return (
                    RestoreOp("skip", rel, "备份校验失败", entry),
                    f"{rel}: 备份内容校验失败（sha256 不符），拒绝覆盖",
                )
            return RestoreOp("restore", rel, f"{len(blob)} 字节回写", entry), None
        if target.is_file() or target.is_symlink():
            return RestoreOp("delete", rel, "会话新建，恢复到会话前即删除", entry), None
        return RestoreOp("already-absent", rel, "会话新建但已不存在", entry), None

    def plan(
        self,
        only_path: str | None = None,
        to_seq: int | None = None,
    ) -> tuple[list[RestoreOp], list[str]]:
        """Work out what a restore would do, without touching anything.

        *to_seq=None* means "before the session started" (each path's first
        snapshot). *to_seq=K* means "just before the K-th file write": for each
        path, undo its first write at or after K by restoring that write's
        pre-state; paths untouched at or after K stay as they are.
        """
        ops: list[RestoreOp] = []
        problems: list[str] = []
        entries = self._load()
        wanted: str | None = None
        if only_path:
            wanted = Path(only_path).as_posix().lstrip("./")

        if to_seq is not None:
            limit = int(to_seq)
            top = self.max_seq()
            if limit < 1 or limit > top:
                problems.append(f"--to {limit} 超出范围（本会话的写入序号是 1..{top}）")
                return ops, problems
            by_path: dict[str, list[dict[str, Any]]] = {}
            for entry in entries:
                rel = str(entry.get("path") or "")
                if rel:
                    by_path.setdefault(rel, []).append(entry)
            for rel, items in by_path.items():
                if wanted is not None and rel != wanted:
                    continue
                items.sort(key=lambda e: int(e.get("seq") or 0))
                victims = [e for e in items if int(e.get("seq") or 0) >= limit]
                if not victims:
                    continue              # nothing at/after K touched this path
                op, problem = self._op_for(rel, victims[0])
                if op is not None:
                    ops.append(op)
                if problem:
                    problems.append(problem)
            if wanted is not None and not any(
                str(e.get("path") or "") == wanted for e in entries
            ):
                problems.append(f"这个会话的检查点里没有 {wanted}")
            return ops, problems

        first = self.first_by_path()
        if wanted is not None:
            first = {k: v for k, v in first.items() if k == wanted}
            if not first:
                problems.append(f"这个会话的检查点里没有 {wanted}")
        for rel, entry in first.items():
            op, problem = self._op_for(rel, entry)
            if op is not None:
                ops.append(op)
            if problem:
                problems.append(problem)
        return ops, problems

    def apply(
        self,
        only_path: str | None = None,
        dry_run: bool = False,
        to_seq: int | None = None,
    ) -> tuple[list[RestoreOp], list[str]]:
        ops, problems = self.plan(only_path, to_seq)
        if dry_run:
            return ops, problems
        for op in ops:
            if op.action == "restore":
                entry = op.entry or {}
                backup = self.dir / str(entry.get("backup") or "")
                target = self._safe_target(op.path)
                if target is None:
                    problems.append(f"{op.path}: 路径逃出了工作区")
                    continue
                try:
                    blob = backup.read_bytes()
                    target.parent.mkdir(parents=True, exist_ok=True)
                    tmp = target.with_name(target.name + ".restore-tmp")
                    tmp.write_bytes(blob)
                    os.replace(tmp, target)
                except OSError as exc:
                    problems.append(f"{op.path}: 回写失败 {exc}")
            elif op.action == "delete":
                target = self._safe_target(op.path)
                if target is None:
                    problems.append(f"{op.path}: 路径逃出了工作区")
                    continue
                try:
                    target.unlink()
                except OSError as exc:
                    problems.append(f"{op.path}: 删除失败 {exc}")
        return ops, problems


def remove_dir(directory: Path) -> None:
    """Delete one session's checkpoint directory (`ppcat restore --purge`)."""
    shutil.rmtree(directory, ignore_errors=True)
