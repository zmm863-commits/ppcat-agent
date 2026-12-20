"""Checkpoints: snapshots of a file before a write tool touches it.

Why this exists: a coding agent that can write files with confidence needs a
way back. "Review the diff and fix it by hand" is not a plan when the agent
already overwrote three files in a row. The mature tools answer this with
per-turn snapshots (a shadow git repo, an automatic commit, or file copies);
ppcat cannot assume git is installed and does not auto-commit, so this is the
smallest design that keeps those promises:

  * **per file, before the write** — when `write_file` or `edit` is about to
    touch a path, the file's current contents (or the fact that it did not
    exist) are copied under `.ppcat/checkpoints/<session-id>/`. Nothing else
    in the workspace is touched.
  * **first state wins** — the first time a session touches a path, that is
    the state `restore` returns to; later writes in the same session do not
    overwrite the snapshot.
  * **manifest is a JSONL ledger** — one line per path: whether it existed, the
    backup's relative path, size and sha256. A missing backup or a hash
    mismatch is reported, never silently overwritten.
  * **`restore` is explicit** — `ppcat restore <log>` (or `--last`) applies the
    snapshots; `--dry-run` prints the plan and `--path` narrows it to one file.
    Restoring a session also removes the files that session created.

Honest limits, stated in the docs too:

  * only tools that **declare which argument is a file path** are covered
    (`Tool.writes`), i.e. the built-in `write_file` and `edit`; `bash` can
    change anything and is not snapshotted, and neither are MCP/plugin tools;
  * files larger than `MAX_FILE_BYTES` are recorded as skipped, not copied;
  * the snapshot is the state before the session's first touch, not a timeline
    of every intermediate version.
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
        self._seen: set[str] | None = None

    # -- write side ---------------------------------------------------------

    def _load_seen(self) -> set[str]:
        if self._seen is None:
            self._seen = set(self.first_by_path().keys())
        return self._seen

    def backup(self, target: Path, call_id: str = "") -> dict[str, Any] | None:
        """Snapshot `target` before a tool changes it. Returns the entry, or
        None when this path was already snapshotted in this session.

        `target` is the resolved absolute path; it must be inside the root (the
        caller resolved it through the same workspace guard the tools use).
        """
        from .events import now

        target = Path(target)
        rel = target.relative_to(self.root).as_posix()
        with self._lock:
            if rel in self._load_seen():
                return None
            entry: dict[str, Any] = {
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
                    if size > MAX_FILE_BYTES:
                        entry["skipped"] = (
                            f"too large to snapshot ({size} bytes > {MAX_FILE_BYTES})"
                        )
                    else:
                        try:
                            blob = target.read_bytes()
                        except OSError as exc:
                            entry["skipped"] = f"read failed: {exc}"
                        else:
                            backup_rel = f"{FILES_DIR}/{rel}"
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
            self._seen.add(rel)
            return entry

    # -- read side ----------------------------------------------------------

    def raw_entries(self) -> list[dict[str, Any]]:
        if not self.manifest.is_file():
            return []
        out: list[dict[str, Any]] = []
        try:
            lines = self.manifest.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue                    # a torn tail line is skipped, not fatal
            if isinstance(entry, dict) and entry.get("path"):
                out.append(entry)
        return out

    def first_by_path(self) -> dict[str, dict[str, Any]]:
        first: dict[str, dict[str, Any]] = {}
        for entry in self.raw_entries():
            rel = str(entry.get("path") or "")
            if rel and rel not in first:
                first[rel] = entry
        return first

    def _safe_target(self, rel: str) -> Path | None:
        candidate = (self.root / rel).resolve()
        if candidate != self.root and self.root not in candidate.parents:
            return None
        return candidate

    def plan(self, only_path: str | None = None) -> tuple[list[RestoreOp], list[str]]:
        """Work out what a restore would do, without touching anything."""
        ops: list[RestoreOp] = []
        problems: list[str] = []
        first = self.first_by_path()
        if only_path:
            wanted = Path(only_path).as_posix().lstrip("./")
            first = {k: v for k, v in first.items() if k == wanted}
            if not first:
                problems.append(f"这个会话的检查点里没有 {wanted}")
        for rel, entry in first.items():
            target = self._safe_target(rel)
            if target is None:
                problems.append(f"{rel}: 路径逃出了工作区，拒绝恢复")
                continue
            skipped = str(entry.get("skipped") or "")
            if skipped:
                ops.append(RestoreOp("skip", rel, skipped, entry))
                continue
            if entry.get("existed"):
                backup_rel = str(entry.get("backup") or "")
                backup = (self.dir / backup_rel).resolve() if backup_rel else None
                if backup is None or not backup.is_file():
                    problems.append(f"{rel}: 备份文件缺失（{backup_rel or '未记录'}）")
                    ops.append(RestoreOp("skip", rel, "备份文件缺失", entry))
                    continue
                if self.dir.resolve() not in backup.parents:
                    problems.append(f"{rel}: 备份路径异常，拒绝读取")
                    ops.append(RestoreOp("skip", rel, "备份路径异常", entry))
                    continue
                try:
                    blob = backup.read_bytes()
                except OSError as exc:
                    problems.append(f"{rel}: 读备份失败 {exc}")
                    ops.append(RestoreOp("skip", rel, f"读备份失败：{exc}", entry))
                    continue
                digest = hashlib.sha256(blob).hexdigest()
                if entry.get("sha256") and digest != entry["sha256"]:
                    problems.append(f"{rel}: 备份内容校验失败（sha256 不符），拒绝覆盖")
                    ops.append(RestoreOp("skip", rel, "备份校验失败", entry))
                    continue
                ops.append(RestoreOp("restore", rel, f"{len(blob)} 字节回写", entry))
            else:
                if target.is_file() or target.is_symlink():
                    ops.append(RestoreOp("delete", rel, "会话新建，恢复到会话前即删除", entry))
                else:
                    ops.append(RestoreOp("already-absent", rel, "会话新建但已不存在", entry))
        return ops, problems

    def apply(self, only_path: str | None = None, dry_run: bool = False) -> tuple[list[RestoreOp], list[str]]:
        ops, problems = self.plan(only_path)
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
    """Delete a checkpoint directory (used by tests/cleanup; CLI has no purge yet)."""
    shutil.rmtree(directory, ignore_errors=True)
