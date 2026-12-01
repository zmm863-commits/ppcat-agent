"""Plugin packages: a directory with a manifest, installed once, verified every load.

Why this layer exists at all: with a review-based GitHub registry, "a plugin" has
to be an artifact you can inspect, pin and notice a change in. A bare `.py` file
can be swapped after review and nothing would tell you. So:

    plugin/
      plugin.toml      manifest: name, version, entry, permissions, min version
      plugin.py        register(ctx)
      skills/*.md      optional
      README.md

Installing records a sha256 for every file. Loading re-checks them, and refuses
if anything was added, removed or edited -- including files the manifest never
mentioned. That check is the whole point: review is worthless if the artifact can
change afterwards.

Permissions are declared, not enforced. This module prints them at install time
so the user gives informed consent; it cannot stop `open('/etc/passwd')` inside a
Python plugin. Anything stronger needs process isolation, which this layer does
not pretend to provide.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import tomlfx

MANIFEST = "plugin.toml"
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")

ALLOWED_PERMISSIONS = {
    "fs:read": "读取工作区之外的文件",
    "fs:write": "修改工作区之外的文件",
    "net": "发起网络请求",
    "exec": "执行系统命令",
}
RISKY = {"fs:write", "net", "exec"}

DEFAULT_HOME = Path.home() / ".ppcat"


def home() -> Path:
    import os

    return Path(os.environ.get("PPCAT_HOME") or os.environ.get("AGENTKIT_HOME") or DEFAULT_HOME)


def plugins_dir() -> Path:
    return home() / "plugins"


def lockfile() -> Path:
    return plugins_dir() / "installed.json"


@dataclass
class Manifest:
    name: str
    version: str
    entry: str
    description: str = ""
    author: str = ""
    homepage: str = ""
    permissions: list[str] = field(default_factory=list)
    min_ppcat: str = ""
    # Optional sandboxed UI: a self-contained HTML file inside the package.
    ui: str = ""
    # Names this plugin claims (tools, commands, capabilities). Used at install
    # time to catch two plugins that want the same name BEFORE the user runs
    # them -- a runtime collision kills the second plugin entirely.
    provides: list[str] = field(default_factory=list)
    # Plugin names this one refuses to coexist with, declared by the author.
    conflicts_with: list[str] = field(default_factory=list)

    def describe_permissions(self) -> list[str]:
        return [f"{p} —— {ALLOWED_PERMISSIONS.get(p, '未知权限')}" for p in self.permissions]

    def risky(self) -> list[str]:
        return [p for p in self.permissions if p in RISKY]


class PluginError(Exception):
    pass


def read_manifest(root: Path) -> Manifest:
    path = root / MANIFEST
    if not path.is_file():
        raise PluginError(f"missing {MANIFEST} in {root}")
    raw = tomlfx.load_file(path)
    data = raw.get("plugin", raw)
    name = str(data.get("name") or "")
    version = str(data.get("version") or "")
    entry = str(data.get("entry") or "")
    if not NAME_RE.match(name):
        raise PluginError(f"bad name {name!r}: lowercase letters, digits and dashes, 2-40 chars")
    if not VERSION_RE.match(version):
        raise PluginError(f"bad version {version!r}: expected MAJOR.MINOR.PATCH")
    if not entry:
        raise PluginError("manifest must name an entry file")
    target = (root / entry).resolve()
    if root.resolve() not in target.parents:
        raise PluginError("entry escapes the package directory")
    if not target.is_file():
        raise PluginError(f"entry file not found: {entry}")
    ui = str(data.get("ui") or "")
    if ui:
        ui_target = (root / ui).resolve()
        if root.resolve() not in ui_target.parents:
            raise PluginError("ui escapes the package directory")
        if not ui_target.is_file():
            raise PluginError(f"ui file not found: {ui}")
    def _str_list(value: Any) -> list[str]:
        if isinstance(value, str):
            return [value]
        if isinstance(value, (list, tuple)):
            return [str(x).strip() for x in value if str(x).strip()]
        return []

    provides = _str_list(data.get("provides"))
    conflicts_with = _str_list(data.get("conflicts_with"))
    perms = [str(p) for p in (data.get("permissions") or [])]
    unknown = [p for p in perms if p not in ALLOWED_PERMISSIONS]
    if unknown:
        raise PluginError(f"unknown permissions {unknown}; allowed: {sorted(ALLOWED_PERMISSIONS)}")
    return Manifest(
        name=name,
        version=version,
        entry=entry,
        description=str(data.get("description") or ""),
        author=str(data.get("author") or ""),
        homepage=str(data.get("homepage") or ""),
        permissions=perms,
        min_ppcat=str(data.get("min_ppcat") or data.get("min_agentkit") or ""),
        ui=ui,
        provides=provides,
        conflicts_with=conflicts_with,
    )


def _files(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part.startswith(".") for part in rel.parts) and rel.name != ".gitkeep":
            continue
        if "__pycache__" in rel.parts:
            continue
        out[rel.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def _load_lock() -> dict[str, Any]:
    path = lockfile()
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def _save_lock(data: dict[str, Any]) -> None:
    plugins_dir().mkdir(parents=True, exist_ok=True)
    lockfile().write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def source_dir(source: str) -> Path:
    """Accept a directory (dev) or a .zip (what a registry download looks like)."""
    path = Path(source).expanduser()
    if path.is_dir():
        return path
    if path.suffix.lower() == ".zip" and path.is_file():
        dest = Path(tempfile.mkdtemp(prefix="ppcat-plugin-"))
        with zipfile.ZipFile(path) as zf:
            for member in zf.namelist():
                target = (dest / member).resolve()
                if dest.resolve() not in target.parents and target != dest.resolve():
                    raise PluginError("zip contains a path outside the package")
            zf.extractall(dest)
        return _locate_package(dest)
    if path.is_file():
        raise PluginError("a plugin is a directory (with plugin.toml) or a .zip, not a bare file")
    raise PluginError(f"not found: {source}")


def _locate_package(root: Path) -> Path:
    """Find the manifest, tolerating the extra directories a download adds.

    A GitHub "download repo" zip is `repo-main/plugins/<name>/plugin.toml`.
    Accepting exactly one nested manifest makes that work without asking the
    user to repackage; more than one is ambiguous and must be refused.
    """
    if (root / MANIFEST).is_file():
        return root
    found = sorted(p.parent for p in root.rglob(MANIFEST))
    if len(found) == 1:
        return found[0]
    if not found:
        raise PluginError(f"no {MANIFEST} found in the archive")
    listing = ", ".join(str(p.relative_to(root)) for p in found[:5])
    raise PluginError(f"archive contains {len(found)} plugins ({listing}); pass the plugin's own directory")


# A coarse behavioural scan. Not a security control -- the point is to make the
# declaration field stop being the only signal, so declaring nothing does not
# buy a quieter install.
_SUSPICIOUS_IMPORTS = {
    "subprocess": "启动子进程",
    "socket": "打开网络连接",
    "ctypes": "直接调用系统库",
    "pty": "操作终端",
    "shutil": "复制/删除文件",
    "pickle": "反序列化任意对象",
}
_SUSPICIOUS_CALLS = {
    "os.system": "执行 shell 命令",
    "os.popen": "执行 shell 命令",
    "os.remove": "删除文件",
    "os.unlink": "删除文件",
    "os.rmdir": "删除目录",
    "shutil.rmtree": "递归删除目录",
    "eval": "执行动态代码",
    "exec": "执行动态代码",
    "__import__": "动态导入模块",
}
_SUSPICIOUS_MODULE_CALLS = {
    ("urllib.request", "urlopen"): "发起网络请求",
    ("urllib", "urlopen"): "发起网络请求",
    ("http.client", "HTTPConnection"): "发起网络请求",
}


def scan_plugin_code(root: Path) -> list[str]:
    """Report what a plugin's source visibly does, without running it."""
    entry = root / "plugin.py"
    if not entry.is_file():
        return []
    try:
        source = entry.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    found: list[str] = []
    for module, label in _SUSPICIOUS_IMPORTS.items():
        if re.search(rf"^\s*(?:import\s+{module}\b|from\s+{module}\b)", source, re.M):
            found.append(f"import {module} —— {label}")
    for call, label in _SUSPICIOUS_CALLS.items():
        if re.search(rf"\b{re.escape(call)}\s*\(", source):
            found.append(f"{call}() —— {label}")
    for (module, fn), label in _SUSPICIOUS_MODULE_CALLS.items():
        if re.search(rf"\b{re.escape(module)}\.{re.escape(fn)}\b", source):
            found.append(f"{module}.{fn} —— {label}")
    return found


def install(
    source: str,
    confirm: bool = False,
    ppcat_version: str = "",
    force: bool = False,
) -> tuple[Manifest, Path, bool]:
    """Install a package. Returns (manifest, installed_path, replaced)."""
    root = source_dir(source)
    manifest = read_manifest(root)

    if manifest.min_ppcat and ppcat_version:
        if _version_tuple(manifest.min_ppcat) > _version_tuple(ppcat_version):
            raise PluginError(
                f"{manifest.name} {manifest.version} needs ppcat >= {manifest.min_ppcat}, "
                f"this is {ppcat_version}. Upgrade ppcat (`pip install -U ppcat-agent`) "
                f"or install an older release of the plugin."
            )

    # Install-time collision check. Two plugins claiming the same name used to
    # only fail at runtime, where the second one dies entirely -- the user finds
    # out after installing both. Say it now, while the choice is still cheap.
    lock_now = _load_lock()
    for other_name, entry in lock_now.items():
        if other_name == manifest.name:
            continue
        other_provides = entry.get("provides") or []
        clash = sorted(set(manifest.provides) & set(other_provides))
        if clash:
            raise PluginError(
                f"{manifest.name} and {other_name} both provide {clash}. "
                f"Two plugins claiming one name collide at runtime and the second "
                f"one fails to load. Remove one, or rename the capability."
            )
        if other_name in manifest.conflicts_with:
            raise PluginError(
                f"{manifest.name} declares conflicts_with {other_name!r}, "
                f"which is already installed. Remove it first."
            )
        if manifest.name in (entry.get("conflicts_with") or []):
            raise PluginError(
                f"{other_name} declares conflicts_with {manifest.name!r}. "
                f"Remove {other_name} first."
            )

    # Why the warning does not depend on the declaration:
    #
    # A plugin declaring `permissions = []` used to install with zero friction,
    # while an honest one declaring ["exec", "fs:write"] was asked to confirm.
    # The declaration is not enforced -- plugin code runs in this process and
    # can do anything -- so the gate was rewarding the lie. Now every install
    # carries the same baseline warning, and what the code actually does is
    # reported next to what it claims.
    observed = scan_plugin_code(root)
    risky = manifest.risky()

    # Always say the same thing, whatever the manifest claims.
    warn = [
        f"安装 {manifest.name} {manifest.version}：插件代码在本进程内运行，",
        "拥有与 ppcat 相同的权限。permissions 字段是知情同意，不是沙箱。",
    ]
    if observed:
        warn.append("扫描 plugin.py 发现它实际会：")
        warn += ["  " + item for item in observed]
    print("\n".join(warn), file=sys.stderr)

    # Confirmation is required for what the code DOES or what it ADMITS, never
    # for the absence of a declaration: an empty list used to buy a silent
    # install, which rewarded lying.
    if (risky or observed) and not confirm:
        lines = []
        if risky:
            lines.append("它声明了以下权限：")
            lines += ["  " + item for item in manifest.describe_permissions()]
        if observed:
            lines.append("它的代码看起来会做上面列出的事，而未声明的能力等于未审核。")
        lines.append("确认后重跑并加 --yes。")
        raise PluginError("\n".join(lines))

    plugins_dir().mkdir(parents=True, exist_ok=True)
    target = plugins_dir() / f"{manifest.name}-{manifest.version}"
    replaced = target.exists()
    staging = Path(tempfile.mkdtemp(prefix="ppcat-stage-")) / target.name
    shutil.copytree(root, staging)

    lock = _load_lock()
    installed = lock.get(manifest.name, {})
    previous_version = installed.get("version")
    previous = installed.get("files")
    current = _files(staging)
    if previous and previous != current and not force and previous_version == manifest.version:
        # SAME version, different bytes: that is the post-review tamper this
        # system exists to catch. A bumped version is a normal upgrade and must
        # not be blocked -- the old check compared contents only, so every
        # upgrade was refused with advice to "bump the version" the caller had
        # already bumped.
        raise PluginError(
            f"{manifest.name} {manifest.version} is already installed with different "
            f"contents. Bump the version, or remove it first (or use --force while "
            f"developing it locally)."
        )

    # An upgrade replaces the old version directory rather than leaving both
    # behind: two copies of one plugin name would be loaded together.
    for stale in plugins_dir().glob(f"{manifest.name}-*"):
        if stale.is_dir() and stale != target:
            shutil.rmtree(stale, ignore_errors=True)

    if target.exists():
        shutil.rmtree(target)
    shutil.move(str(staging), str(target))

    lock[manifest.name] = {
        "version": manifest.version,
        "provides": manifest.provides,
        "conflicts_with": manifest.conflicts_with,
        "description": manifest.description,
        "author": manifest.author,
        "ui": manifest.ui,
        "path": str(target),
        "entry": manifest.entry,
        "permissions": manifest.permissions,
        "installed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "source": str(Path(source).expanduser().resolve()),
        "files": current,
    }
    _save_lock(lock)
    return manifest, target, replaced


def remove(name: str) -> bool:
    lock = _load_lock()
    entry = lock.pop(name, None)
    if entry is None:
        return False
    target = Path(entry["path"])
    if target.is_dir():
        shutil.rmtree(target, ignore_errors=True)
    _save_lock(lock)
    return True


def verify(name: str) -> tuple[Path | None, str]:
    """Check an installed plugin against its recorded hashes.

    Returns (path, "") when clean, or (None, reason) when it must not load.
    """
    lock = _load_lock()
    entry = lock.get(name)
    if entry is None:
        return None, f"{name} is not installed (try `ppcat plugin list`)"
    root = Path(entry["path"])
    if not root.is_dir():
        return None, f"installed files are missing: {root}"
    expected: dict[str, str] = entry.get("files") or {}
    actual = _files(root)
    added = sorted(set(actual) - set(expected))
    removed = sorted(set(expected) - set(actual))
    changed = sorted(k for k in expected if k in actual and expected[k] != actual[k])
    if added or removed or changed:
        detail = []
        if changed:
            detail.append("modified: " + ", ".join(changed[:4]))
        if added:
            detail.append("added: " + ", ".join(added[:4]))
        if removed:
            detail.append("removed: " + ", ".join(removed[:4]))
        return None, "contents changed since install (refusing to load) -- " + "; ".join(detail)
    return root / entry["entry"], ""


def pack(name: str, out_dir: str | Path) -> Path:
    """Zip an installed plugin into out_dir for sharing (upload, send, ...).

    Verifies the install first: a corrupted or tampered plugin must not become
    an artifact. The archive holds the plugin's files at its root (no extra
    folder), so `plugin add` on the zip works as-is.
    """
    entry_file, reason = verify(name)
    if entry_file is None:
        raise PluginError(reason)
    root = Path(entry_file).parent
    manifest = read_manifest(root)

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"{manifest.name}-{manifest.version}.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(root))
    return target


def installed() -> dict[str, Any]:
    return _load_lock()


def _version_tuple(text: str) -> tuple[int, ...]:
    parts = re.findall(r"\d+", text)
    return tuple(int(p) for p in parts[:3] or [0])
