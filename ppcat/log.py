"""The session log.

This is module #1 in the README's decomposition, and it is #1 for a reason:
every later decision (compaction, replay, resume, debugging a bad turn) is
either easy or impossible depending on whether a request can be rebuilt from
this file alone.

Invariants this file enforces
-----------------------------
1. Append-only, monotonic `seq`, one JSON object per line.
2. `messages()` is the ONLY way to produce model input. There is no other
   code path that assembles a request, so replay and live execution cannot
   diverge.
3. A tool call is recorded durably (inside `assistant.message`) BEFORE the
   tool runs. Therefore `pending_tool_calls()` after a crash is exactly the
   set of calls whose result never landed -- that is what `resume` re-runs.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

from .events import (
    ASSISTANT_MESSAGE,
    COMPACTION,
    EFFECT,
    LOOP_END,
    SESSION_START,
    TOOL_RESULT,
    USER_MESSAGE,
    Event,
    now,
)


class LogError(Exception):
    pass


class SessionLog:
    """Write side. One instance per session; appends and fsyncs on demand."""

    def __init__(
        self, path: Path, events: list[Event] | None = None, lock: bool = True
    ):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._events: list[Event] = list(events or [])
        self._fh = open(self.path, "a", encoding="utf-8")
        self._lock_path = self.path.with_name(self.path.name + ".lock")
        self._lock_fh = None
        self._locked = False
        # Readers pass lock=False. Locking a read-only use created stray
        # `.lock` files next to protocol fixtures and would have blocked a
        # legitimate `ppcat replay` while another process was writing.
        if lock:
            self._take_lock()

    def _take_lock(self) -> None:
        """Claim this session for writing.

        Two processes appending to one JSONL both start from the last seq they
        read, so the file ends up with duplicate seq numbers and the session
        becomes unloadable. Failing here, loudly and immediately, is the only
        honest option: silently interleaving writes corrupts history.
        """
        from .plat import LockBusy, LockUnavailable, lock_file

        # Lock a SIDECAR file, not the log itself. Windows byte-range locks are
        # mandatory: locking the JSONL would make every concurrent read fail
        # with PermissionError, and the web shell reads session files while it
        # holds them open. A separate .lock file serialises writers without
        # getting in the way of readers.
        try:
            self._lock_fh = open(self._lock_path, "a+", encoding="utf-8")
            lock_file(self._lock_fh)
            self._locked = True
        except LockBusy as exc:
            self._fh.close()
            if self._lock_fh is not None:
                self._lock_fh.close()
                self._lock_fh = None
            raise LogError(
                f"{self.path} is being written by another process ({exc}).\n"
                f"  Two writers would duplicate seq numbers and make the session "
                f"unloadable. Wait for the other run to finish, or work on a "
                f"different session."
            ) from exc
        except LockUnavailable:
            # Some network filesystems cannot lock. Losing the guarantee is
            # better than refusing to run, but the user deserves to know.
            if self._lock_fh is not None:
                self._lock_fh.close()
                self._lock_fh = None
            print(
                f"[warn] {self.path}: this filesystem cannot lock files; "
                f"concurrent writers are not protected",
                file=__import__("sys").stderr,
            )

    # -- construction -------------------------------------------------------

    @classmethod
    def create(cls, path: Path, system_prompt: str, model: str) -> "SessionLog":
        """Fresh session: the first event carries everything a rebuild needs."""
        log = cls(path)
        log.append(SESSION_START, {"system": system_prompt, "model": model})
        return log

    @classmethod
    def load(cls, path: Path, lock: bool = True) -> "SessionLog":
        return cls(path, read_events(Path(path)), lock=lock)

    # -- access -------------------------------------------------------------

    @property
    def events(self) -> list[Event]:
        return list(self._events)

    def append(self, kind: str, data: dict[str, Any], durable: bool = False) -> Event:
        seq = self._events[-1].seq + 1 if self._events else 1
        event = Event(seq=seq, ts=now(), kind=kind, data=data)
        line = json.dumps(event.to_dict(), ensure_ascii=False)
        self._fh.write(line + "\n")
        self._fh.flush()
        if durable:
            # Durable = survives the next line of code being `os._exit()`.
            import os

            os.fsync(self._fh.fileno())
        self._events.append(event)
        return event

    def close(self) -> None:
        if not self._fh.closed:
            if self._locked and self._lock_fh is not None:
                from .plat import unlock_file

                unlock_file(self._lock_fh)
                self._locked = False
            if self._lock_fh is not None:
                self._lock_fh.close()
                self._lock_fh = None
                # Remove the sidecar so sessions do not accumulate empty
                # `*.jsonl.lock` files. Racy by nature -- another process may
                # have opened it a microsecond ago -- and that is fine: an
                # unlink of a file someone else holds only means their lock
                # file disappears, not their lock.
                try:
                    self._lock_path.unlink()
                except OSError:
                    pass
            self._fh.close()

    def __enter__(self) -> "SessionLog":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- the one true request builder --------------------------------------

    def system_prompt(self) -> str:
        for event in self._events:
            if event.kind == SESSION_START:
                return str(event.data.get("system") or "")
        return ""

    def messages(self) -> list[dict[str, Any]]:
        """Rebuild model input from the log. Live runs and replay both use this."""
        return self._messages(self._events)

    def messages_at(self, seq: int) -> list[dict[str, Any]]:
        """The request as it was assembled just before event `seq`.

        This is what makes per-step cost auditable: replay any single request
        from history instead of only knowing the session total.
        """
        return self._messages([e for e in self._events if e.seq < seq])

    def _messages(self, events: list["Event"]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        system = self.system_prompt()
        if system:
            out.append({"role": "system", "content": system})

        # A tool result may only be emitted next to a call that has one: an
        # assistant tool_calls block with no matching tool message is rejected
        # by every provider, so unresolved calls are held back entirely.
        results: dict[str, str] = {}
        for event in events:
            if event.kind == TOOL_RESULT:
                results[str(event.data.get("call_id") or "")] = str(
                    event.data.get("content") or ""
                )

        for event in events:
            if event.kind == USER_MESSAGE:
                entry = {"role": "user", "content": str(event.data.get("text") or "")}
                # Pictures travel as paths in the log and as base64 on the wire
                # (provider.expand_images). Keeping them out of the event keeps
                # a device session from growing by megabytes per minute.
                images = event.data.get("images") or []
                if images:
                    entry["images"] = list(images)
                out.append(entry)
                continue
            if event.kind != ASSISTANT_MESSAGE:
                continue
            text = str(event.data.get("text") or "")
            recorded = list(event.data.get("tool_calls") or [])
            # An assistant turn with an unresolved call is INCOMPLETE, not
            # history: the loop will resume it. Holding back the whole entry
            # (text included) keeps requests unambiguous -- and stops a
            # silently rewritten history from confusing the next model call.
            if any(str(c.get("id") or "") not in results for c in recorded):
                continue
            calls = [c for c in recorded if str(c.get("id") or "") in results]
            entry: dict[str, Any] = {"role": "assistant", "content": text}
            if calls:
                entry["tool_calls"] = [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": json.dumps(
                                call.get("arguments") or {}, ensure_ascii=False
                            ),
                        },
                    }
                    for call in calls
                ]
            if text or calls:
                out.append(entry)
            for call in calls:
                out.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": results[call["id"]],
                    }
                )
        out = self._apply_compactions(out, events)
        return out

    def _apply_compactions(
        self, messages: list[dict[str, Any]], events: list["Event"]
    ) -> list[dict[str, Any]]:
        """Fold logged summaries back in.

        Without this, every request after a compaction would ask the model for
        the same summary again -- paying twice for one history, and letting two
        replays of one session produce two different requests.
        """
        for event in events:
            if event.kind != COMPACTION:
                continue
            # Rewrites first, then the drop: that is the order Compactor.fit()
            # applied them, and the indices are relative to the list as it stood
            # at that moment.
            for rewrite in event.data.get("rewrites") or []:
                try:
                    index = int(rewrite["index"])
                except (KeyError, TypeError, ValueError):
                    continue
                if 0 <= index < len(messages):
                    messages[index] = dict(messages[index])
                    messages[index]["content"] = rewrite.get("content")
            covered = int(event.data.get("covered_prefix") or 0)
            if covered <= 0:
                continue
            head = 1 if messages and messages[0].get("role") == "system" else 0
            if len(messages) < head + covered:
                continue
            replacement = event.data.get("summary_message")
            keep = [dict(replacement)] if replacement else []
            messages = messages[:head] + keep + messages[head + covered :]
        return messages

    def pending_tool_calls(self) -> list[dict[str, Any]]:
        """Tool calls that were recorded but whose result never landed."""
        recorded: list[dict[str, Any]] = []
        answered: set[str] = set()
        for event in self._events:
            if event.kind == ASSISTANT_MESSAGE:
                recorded.extend(event.data.get("tool_calls") or [])
            elif event.kind == TOOL_RESULT:
                answered.add(str(event.data.get("call_id") or ""))
        return [call for call in recorded if str(call.get("id") or "") not in answered]

    def effect_states(self) -> dict[str, dict[str, Any]]:
        """Ledger of external effects, keyed by tool call id.

        `{"phase": "begin"}` means the call may have reached the outside world;
        `{"phase": "done", "result": {...}}` means it did and we know what came
        back. A call with no entry never started. That third state is why this
        is a ledger and not a retry counter.
        """
        states: dict[str, dict[str, Any]] = {}
        for event in self._events:
            if event.kind != EFFECT:
                continue
            call_id = str(event.data.get("call_id") or "")
            if not call_id:
                continue
            states[call_id] = dict(event.data)
        return states

    def user_messages(self) -> list[str]:
        return [
            str(e.data.get("text") or "")
            for e in self._events
            if e.kind == USER_MESSAGE
        ]

    def last_end(self) -> dict[str, Any] | None:
        for event in reversed(self._events):
            if event.kind == LOOP_END:
                return dict(event.data)
        return None


def read_events(path: Path) -> list[Event]:
    if not path.exists():
        raise LogError(f"session log not found: {path}")
    events: list[Event] = []
    with open(path, encoding="utf-8") as fh:
        unknown: list[dict] = []
        total_lines = 0
        for lineno, line in enumerate(fh, 1):
            total_lines = lineno
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError as exc:
                # Two different situations, deliberately handled differently:
                #
                #  * the file does not end with a newline and this is that last
                #    line -> the writer died mid-append. Dropping it is correct
                #    and is exactly why tool results are fsynced.
                #  * anything else -> the line was fully written and is still
                #    not valid JSON. That is real corruption; hiding it would
                #    silently lose history, so it must surface.
                if _tail_is_truncated(path) and lineno == total_lines:
                    break
                raise LogError(
                    f"{path}:{lineno}: corrupt event ({exc.msg}).\n"
                    f"  This line was fully written (it ends with a newline), so the file was "
                    f"not truncated mid-append -- the content itself is damaged.\n"
                    f"  Fix: inspect line {lineno}, then either repair it or delete it. "
                    f"Other sessions are unaffected; `ppcat report` will list this one as "
                    f"unreadable instead of failing."
                ) from exc
            try:
                events.append(Event.from_dict(raw))
            except ValueError:
                # Forward compatibility: a newer writer may emit kinds this
                # reader does not know. Skipping beats refusing to open the
                # session -- but a malformed LINE is still an error, above.
                # (Seq contiguity is checked against what we kept, so a skipped
                # kind must still occupy its number; see _renumber below.)
                unknown.append(raw)
    if unknown:
        # Keep the numbering honest: if we skip events, seq would look broken.
        events = _restore_seq(events)
    seqs = [e.seq for e in events]
    if seqs != sorted(seqs) or (seqs and seqs != list(range(1, len(seqs) + 1))):
        raise LogError(f"{path}: seq is not contiguous from 1")
    return events


def _restore_seq(events: list[Event]) -> list[Event]:
    """Re-number from the file order when unknown kinds were skipped.

    The log's seq is positional, so dropping a kind must not look like a gap.
    """
    for index, event in enumerate(events, 1):
        event.seq = index
    return events


def _tail_is_truncated(path: Path) -> bool:
    """True when the file ends mid-write (no terminating newline).

    Counting newlines was off by one for any file that ends with a newline,
    which made the "drop the truncated tail line" branch unreachable in the most
    common case -- a corrupt last line raised LogError instead of being dropped,
    and the whole session became unreadable.
    """
    with open(path, "rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        if size == 0:
            return False
        fh.seek(-1, 2)
        return fh.read(1) != b"\n"


def render(events: Iterable[Event], limit: int = 400) -> str:
    """Human-readable dump, used by `cli replay` and by tests."""
    lines: list[str] = []
    for event in events:
        data = event.data
        kind = event.kind
        if kind == SESSION_START:
            body = f"model={data.get('model')} system={_clip(data.get('system'), 120)}"
        elif kind == USER_MESSAGE:
            body = _clip(data.get("text"), limit)
        elif kind == ASSISTANT_MESSAGE:
            text = _clip(data.get("text"), limit)
            calls = data.get("tool_calls") or []
            names = ", ".join(f"{c.get('name')}({_clip(c.get('arguments'), 80)})" for c in calls)
            body = text + (f"  [tools: {names}]" if names else "")
        elif kind == TOOL_RESULT:
            flag = " ERROR" if data.get("is_error") else ""
            trunc = " (truncated)" if data.get("truncated") else ""
            body = f"{data.get('name')}{flag}{trunc}: {_clip(data.get('content'), limit)}"
        elif kind == COMPACTION:
            body = (
                f"tokens {data.get('before_tokens')} -> {data.get('after_tokens')}; "
                f"actions={data.get('actions')}"
            )
        elif kind == LOOP_END:
            body = f"reason={data.get('reason')} steps={data.get('steps')}"
        else:
            body = _clip(data, limit)
        lines.append(f"{event.seq:>4} {event.ts[11:19] if len(event.ts) >= 19 else '':<8} {kind:<18} {body}")
    return "\n".join(lines)


def _clip(value: Any, limit: int | None) -> str:
    text = "" if value is None else str(value)
    text = " ".join(text.split())
    if limit is not None and len(text) > limit:
        return text[: limit - 1] + "…"
    return text
