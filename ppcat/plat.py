"""Platform differences, in one place.

The kernel is meant to run on a laptop, a Raspberry Pi, an Android phone under
Termux and a Windows box somebody was handed at work. Most of that is free --
the standard library is the same -- but a handful of behaviours are not, and
they fail in quiet ways:

* `time.strftime("%z")` can be empty on Windows, which would silently change the
  timestamp format in every event.
* `shell=True` picks `cmd.exe` on Windows, where `grep`, `sed` and `find` do not
  exist. That is not a bug to fix; it is a difference to surface.
* `os.chmod(0o600)` on Windows only toggles the read-only bit. A secret file
  that "is 0600" there is not actually private.
* `Path.home()` raises or returns something useless when HOME is unset, which
  happens in containers and cron.

Nothing here changes behaviour on Linux — it only stops the other platforms from
failing silently.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import errno
import os
import signal
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

WINDOWS = os.name == "nt"


def utc_timestamp() -> str:
    """Fixed-format UTC stamp, independent of platform strftime quirks."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")


def home_dir() -> Path:
    """HOME that survives missing environment variables."""
    for key in ("PPCAT_HOME", "HOME", "USERPROFILE"):
        value = os.environ.get(key)
        if value:
            return Path(value)
    try:
        return Path.home()
    except (RuntimeError, KeyError):  # pragma: no cover - exotic environments
        return Path(os.getcwd())


def shell_argv(command: str) -> list[str]:
    """Run a shell command through an explicit interpreter.

    `shell=True` resolves to whatever `COMSPEC` says on Windows, which is
    usually fine for cmd built-ins and hopeless for the Unix tooling that most
    agent prompts assume. Being explicit at least makes the behaviour visible
    and testable.
    """
    if WINDOWS:
        comspec = os.environ.get("COMSPEC") or "cmd.exe"
        return [comspec, "/c", command]
    shell = os.environ.get("SHELL") or "/bin/sh"
    if not os.path.exists(shell):
        shell = "/bin/sh"
    return [shell, "-c", command]


def unix_tools_available() -> bool:
    """Whether the commands an agent prompt usually assumes actually exist."""
    if WINDOWS:
        return False
    return True


def shell_hint() -> str:
    """A line for the system prompt when the shell is not Unix-like."""
    if WINDOWS:
        return (
            "Shell note: commands run through cmd.exe on Windows. Unix tools such as "
            "grep, sed, awk, head, tail and find are usually unavailable; prefer the "
            "file tools, or use PowerShell with an explicit `powershell -Command`."
        )
    return ""


# How much of each stream is kept. The tool layer truncates to a few thousand
# characters anyway; the point of the cap is that a command printing 10 GB must
# not turn into 10 GB of Python bytes first. Section R11 of the 2026-12-01 review
# measured 192 MiB of peak allocation for `cat big.log`; this is the fix.
CAPTURE_BYTES = 64 * 1024


def _drain(stream, sink: dict) -> None:
    """Read to EOF, keeping only the head. Runs on its own thread per stream."""
    kept = bytearray()
    total = 0
    try:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            total += len(chunk)
            room = CAPTURE_BYTES - len(kept)
            if room > 0:
                kept += chunk[:room]
    except (OSError, ValueError):
        pass
    sink["data"] = bytes(kept)
    sink["total"] = total


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill the process AND its children.

    `proc.kill()` only signals the direct child; with `cmd /c start ...` or a
    shell script running its own background jobs, the grandchildren kept the
    pipe open and the timeout freed nothing.
    """
    if WINDOWS:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=10,
            )
            return
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            return
        except (OSError, ProcessLookupError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def run_bounded(
    command: str,
    timeout: float = 20.0,
    stdin_text: str | None = None,
    cwd: Path | str | None = None,
) -> tuple[int, str, str, bool]:
    """Run one command with a hard timeout that kills the whole process group.

    `subprocess.run(..., timeout=...)` kills the direct child only. When the
    command is a shell script that started its own children (a recorder, a
    player, a `which` pipeline), the grandchildren keep the pipe open and the
    timeout frees nothing -- the "timed out" process is still burning CPU.
    Device code (camera / recorder / player) hit exactly that.

    Returns (returncode, stdout, stderr, timed_out). 127 means "could not
    start", which the caller reports instead of crashing: a missing hardware
    command is a fact about the machine, not an exception.
    """
    options: dict = {}
    if WINDOWS:
        options["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        argv: Any = command
        options["shell"] = True
    else:
        argv = shell_argv(command)
        options["start_new_session"] = True

    try:
        proc = subprocess.Popen(
            argv,
            cwd=None if cwd is None else str(cwd),
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **options,
        )
    except (OSError, ValueError) as exc:
        return 127, "", f"{type(exc).__name__}: {exc}", False

    timed_out = False
    try:
        out, err = proc.communicate(stdin_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        try:
            out, err = proc.communicate(timeout=5)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            out, err = "", ""
    code = 124 if timed_out else (proc.returncode if proc.returncode is not None else 124)
    return code, out or "", err or "", timed_out


def run_shell(command: str, cwd: Path, timeout: float = 60.0) -> str:
    """Execute a shell command and normalise the output for the model.

    Streams instead of `capture_output=True`, so the memory cost is bounded by
    CAPTURE_BYTES rather than by what the command decided to print.
    """
    options: dict = {}
    if WINDOWS:
        options["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        # `shell=True` on Windows IS the explicit interpreter (`cmd.exe /c`),
        # and it hands the raw string to it. Passing `[comspec, "/c", command]`
        # instead let Python's list-to-command-line quoting escape the inner
        # quotes, so `"C:\path\python.exe" "script.py"` arrived as
        # \"C:\path\python.exe\" ... and cmd answered "not recognized".
        # Any command that quotes a path was broken; CI found it, not me.
        argv: Any = command
        options["shell"] = True
    else:
        argv = shell_argv(command)
        options["start_new_session"] = True   # so the whole group can be killed
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
            **options,
        )
    except (OSError, FileNotFoundError) as exc:
        return f"ERROR: could not start a shell: {exc}"

    out: dict = {}
    err: dict = {}
    pumps = [
        threading.Thread(target=_drain, args=(proc.stdout, out), daemon=True),
        threading.Thread(target=_drain, args=(proc.stderr, err), daemon=True),
    ]
    for pump in pumps:
        pump.start()

    timed_out = False
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        code = 124
    for pump in pumps:
        pump.join(timeout=5.0)

    stdout = decode(out.get("data"))
    stderr = decode(err.get("data"))
    body = stdout + (("\n[stderr]\n" + stderr) if stderr else "")
    notes = []
    if out.get("total", 0) > CAPTURE_BYTES:
        notes.append(
            f"stdout truncated: kept {CAPTURE_BYTES // 1024} KiB of "
            f"{out['total'] // 1024} KiB"
        )
    if err.get("total", 0) > CAPTURE_BYTES:
        notes.append(
            f"stderr truncated: kept {CAPTURE_BYTES // 1024} KiB of "
            f"{err['total'] // 1024} KiB"
        )
    if notes:
        body += "\n[" + "; ".join(notes) + "]"
    if timed_out:
        return (
            f"ERROR: command timed out after {int(timeout)}s (process tree killed)\n"
            f"{body.strip() or '(no output)'}"
        )
    return f"exit={code}\n{body.strip() or '(no output)'}"


def _console_codepage_encoding() -> str:
    """The encoding the Windows console is actually using (936 -> gbk)."""
    if not WINDOWS:
        return ""
    try:
        import ctypes

        codepage = ctypes.windll.kernel32.GetConsoleOutputCP()  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - no console, no ctypes, or not Windows
        return ""
    if not codepage:
        return ""
    for candidate in (f"cp{codepage}", f"cp{codepage}".replace("cp65001", "utf-8")):
        try:
            "".encode(candidate)
            return candidate
        except LookupError:
            continue
    return ""


def _handles_cjk(encoding: str) -> bool:
    """Whether this codec can represent Chinese at all.

    A single-byte code page (cp437, cp1252, latin-1) cannot, and that is the
    useful distinction: those accept ANY byte sequence without raising, so they
    must never be tried before a multi-byte codec.
    """
    try:
        "中".encode(encoding)
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def decode(raw: bytes | str | None) -> str:
    """Decode subprocess output without guessing wrong on Chinese Windows.

    Order matters more than the list itself. `cp1252`, `cp437` and `latin-1` can
    decode ALMOST ANY byte sequence without raising, so if one of them comes
    before the Chinese codecs every GBK output silently turns to mojibake --
    `驱动器` became `Çý¶¯Æ÷`. Those codecs must come last.

    Known limit: on Windows a Latin-1 byte such as `é` (0xe9) is also a valid
    GBK lead byte, so `café` may come back as `cafΘ`. There is no reliable way to
    tell them apart from bytes alone; this project assumes a Chinese Windows
    console, where GBK is the common case.
    """
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw

    # Ordering rule: multi-byte, byte-precise codecs first; single-byte legacy
    # codecs (cp437, cp850, cp1252, latin-1) LAST, because they accept almost
    # any byte sequence without raising. Putting the console codepage early was
    # the same bug one level down: GitHub's Windows runner reports cp437, which
    # happily decoded GBK bytes into `Çý¶¯Æ÷` before gbk was ever tried.
    candidates: list[str] = ["utf-8", "utf-8-sig"]
    if WINDOWS:
        # The machine's OWN multi-byte code page goes before the hard-coded GBK
        # guess: GBK decodes cp932/cp950 bytes "successfully", so a Japanese or
        # Traditional-Chinese console got mojibake that looked like a clean
        # decode. On a zh-CN box that page IS cp936, so nothing changes there.
        # Single-byte pages (cp437, cp1252) stay out of this slot: they accept
        # any byte, which is the older bug one level down.
        for candidate in (_console_codepage_encoding(), _preferred_encoding()):
            if candidate and _handles_cjk(candidate):
                candidates.append(candidate)
        candidates += ["gbk", "cp936", "big5", "cp950", "cp932", "cp949"]
    candidates.append(_preferred_encoding())
    candidates.append("cp1252")   # never fails; last resort only

    seen: set[str] = set()
    for encoding in candidates:
        if not encoding or encoding in seen:
            continue
        seen.add(encoding)
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _preferred_encoding() -> str:
    try:
        import locale

        return locale.getpreferredencoding(False) or ""
    except Exception:  # noqa: BLE001 - locale can be broken in containers
        return ""


def use_utf8_output() -> None:
    """Make stdout/stderr able to carry non-ASCII text on Windows.

    The Windows console defaults to a codepage (cp1252, cp936...) that cannot
    encode most of this program's output, which is in Chinese: every `print()`
    then dies with UnicodeEncodeError. `errors="replace"` is deliberate -- a
    mojibake character is a cosmetic problem, a traceback is a crash.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


class LockUnavailable(Exception):
    """The filesystem cannot lock. Different from "someone else holds it"."""


class LockBusy(Exception):
    """Another process (or another handle) already holds the lock."""


def lock_file(handle) -> None:
    """Take a non-blocking exclusive lock on an open file handle.

    Raises LockBusy when someone else holds it, LockUnavailable when the
    filesystem cannot lock at all (some network mounts cannot). The two are
    deliberately distinct: the first is a real conflict the user must resolve,
    the second must not stop the program.
    """
    try:
        if WINDOWS:
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError as exc:  # pragma: no cover - exotic platforms
        raise LockUnavailable(str(exc)) from exc
    except OSError as exc:
        if getattr(exc, "errno", None) in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            raise LockBusy(str(exc)) from exc
        raise LockUnavailable(str(exc)) from exc


def unlock_file(handle) -> None:
    try:
        if WINDOWS:
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except (ImportError, OSError):
        # Releasing a lock we may not hold is not worth bothering the user.
        pass


def set_private_perms(path: Path) -> tuple[bool, str]:
    """Best-effort 0600. Returns (enforced, note).

    On POSIX this is a real permission bit. On Windows it is not, and pretending
    otherwise is how a "secret" file ends up world-readable.
    """
    try:
        os.chmod(path, 0o600)
    except OSError as exc:
        return False, f"chmod failed: {exc}"

    if not WINDOWS:
        return True, ""

    user = os.environ.get("USERNAME")
    if not user:
        return False, "Windows: could not determine the user; file permissions are not restricted"
    try:
        proc = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"Windows: icacls failed ({exc}); the file may be readable by other users"
    # A non-zero return code means the ACL was NOT applied. Returning True here
    # would make "the secret is protected" a lie -- the one thing this function
    # exists to avoid.
    if getattr(proc, "returncode", 0) != 0:
        detail = ""
        stderr = getattr(proc, "stderr", b"") or b""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        if stderr.strip():
            detail = f": {stderr.strip()[:120]}"
        return False, (
            f"Windows: icacls exited {proc.returncode}{detail}; "
            f"the file may be readable by other users"
        )
    return True, ""


DATA_DIR = ".ppcat"
LEGACY_DATA_DIR = ".agentkit"


def data_dir(workspace: Path) -> Path:
    """Where a workspace keeps its sessions, plugins and isolation roots.

    Renaming the product must not orphan existing conversations. The rule is:
    if the old directory already exists, keep using it; otherwise create the new
    one. Split-brain (half in one, half in the other) would be worse than either
    name.
    """
    root = Path(workspace)
    new = root / DATA_DIR
    old = root / LEGACY_DATA_DIR

    def has_sessions(base: Path) -> bool:
        sessions = base / "sessions"
        return sessions.is_dir() and any(sessions.glob("*.jsonl"))

    # Content beats existence: an empty new directory must not shadow a legacy
    # one that actually holds conversations.
    if has_sessions(new):
        return new
    if has_sessions(old):
        return old
    if new.exists():
        return new
    if old.exists():
        return old
    return new


def platform_summary() -> dict:
    return {
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "windows": WINDOWS,
        "unix_tools": unix_tools_available(),
        "shell": (os.environ.get("COMSPEC") if WINDOWS else os.environ.get("SHELL") or "/bin/sh"),
        "home": str(home_dir()),
    }
