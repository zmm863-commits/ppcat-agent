"""MCP client (stdio + Streamable HTTP) — the community's tool ecosystem, without the SDK.

Why a client and not a server: tools are where the ecosystem now invests. The
Model Context Protocol (README: the open spec at modelcontextprotocol.io, current
transport stdio / Streamable HTTP) is the community's answer to "how does one
tool reach every agent": filesystem, search, databases, browsers, GitHub, issue
trackers — each is an MCP server you launch as a subprocess and talk to over
stdin/stdout.

It speaks both transports the spec defines as current (2025-11-25):

  stdio  (below) — the server is our subprocess, messages are newline-delimited
  Streamable HTTP — the server is an endpoint URL; every JSON-RPC message is a
                   POST; responses come back as JSON or as an SSE stream;
                   stateful servers hand out an `Mcp-Session-Id` at initialize
                   which the client must echo, and a 404 means the session
                   expired (start a new one, per spec)

The stdio part:

    the client launches the server as a subprocess
    messages are JSON-RPC 2.0, one per line, no embedded newlines (UTF-8)
    stdout carries protocol messages only; the server may log to stderr
    handshake: `initialize` -> `notifications/initialized`
    discovery: `tools/list` (paged by `nextCursor`)
    execution: `tools/call` -> `{content: [...], isError?: bool, structuredContent?}`

Zero dependencies is a feature of this project, so no `modelcontextprotocol`
package is imported: the wire format is newline-delimited JSON and that is all
this client needs. The official Python SDK is a convenient client library for
people building servers; a client of a text protocol does not need it.

What this client deliberately does NOT do:
  * it does not implement `sampling` / `roots` / `elicitation` (server-initiated
    callbacks into the client). Requests from the server are ignored, which is
    legal: those capabilities are optional and we do not advertise them.
  * it does not implement the deprecated HTTP+SSE (2024-11-05) transport, nor
    SSE stream resumption (`Last-Event-ID` reconnects): an SSE response stream
    is read until the response for our request arrives.
  * it does not trust a server's tools with anything special: every MCP tool is
    registered as `external` (it reaches outside this process) and obeys the
    same approval / deny policy as any other tool.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import atexit
import json
import os
import queue
import re
import shlex
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .tools import EFFECT_EXTERNAL, Tool, ToolRegistry

# The spec version this client speaks. Servers negotiate down on their own in
# `initialize` (they answer with the version they support).
PROTOCOL_VERSION = "2025-11-25"
CLIENT_INFO = {"name": "ppcat-agent", "version": ""}

# A single tools/list page can be large; stop after this many pages rather than
# trust a buggy server's looping cursor forever.
MAX_PAGES = 50
# Last-resort cap on what one tool call hands back to the model. The registry
# truncates too; this keeps a 100 MB JSON response from being read into memory.
MAX_RESULT_CHARS = 60_000


class McpError(Exception):
    """A protocol- or transport-level failure talking to an MCP server."""


class _SessionExpired(McpError):
    """HTTP 404 on a request carrying an Mcp-Session-Id: the session is gone.

    Internal signal only — `_request_http` catches it, starts a new session per
    spec, and retries once. It never escapes to callers as this type.
    """


@dataclass
class McpServer:
    """One MCP server: a subprocess (stdio) or an endpoint URL (Streamable HTTP)."""

    name: str
    command: str
    cwd: Path | None = None
    timeout: float = 30.0
    env: dict[str, str] | None = None
    tools: list[dict[str, Any]] = field(default_factory=list)
    protocol: str = ""
    server_info: dict[str, Any] = field(default_factory=dict)
    # Non-empty means Streamable HTTP. A command that is an http(s) URL is taken
    # as the endpoint; `--mcp "fetch=http://127.0.0.1:8080/mcp"` is all it takes.
    url: str = ""

    _proc: subprocess.Popen | None = field(default=None, init=False, repr=False)
    _responses: "queue.Queue[dict[str, Any]]" = field(default_factory=queue.Queue, init=False, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    _id: int = field(default=0, init=False, repr=False)
    _stderr_tail: str = field(default="", init=False, repr=False)
    _session_id: str = field(default="", init=False, repr=False)
    _http: bool = field(default=False, init=False, repr=False)
    _initialized: bool = field(default=False, init=False, repr=False)

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        self._http = bool(self.url) or str(self.command).lower().startswith(("http://", "https://"))
        if self._http:
            self.url = self.url or self.command
            self._handshake()
            return
        argv = _split_command(self.command)
        if not argv:
            raise McpError("empty command")
        options: dict[str, Any] = {}
        if os.name == "nt":
            # No new console window for a headless bridge process.
            options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=str(self.cwd) if self.cwd else None,
                env=self.env,
                **options,
            )
        except (OSError, ValueError) as exc:
            raise McpError(f"cannot start {argv[0]!r}: {exc}") from exc

        threading.Thread(target=self._pump_stdout, daemon=True).start()
        threading.Thread(target=self._pump_stderr, daemon=True).start()
        self._handshake()

    def close(self) -> None:
        if self._http:
            # Best effort: terminate a stateful session. 405 just means the
            # server does not do that; nothing for us to clean up either way.
            if self._session_id:
                try:
                    request = urllib.request.Request(
                        self.url,
                        method="DELETE",
                        headers={"Mcp-Session-Id": self._session_id},
                    )
                    urllib.request.urlopen(request, timeout=5).close()
                except Exception:  # noqa: BLE001 - closing must never raise
                    pass
                self._session_id = ""
            self._initialized = False
            return
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except (subprocess.TimeoutExpired, OSError):
            try:
                proc.kill()
            except OSError:
                pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass

    def alive(self) -> bool:
        if self._http:
            return self._initialized
        return self._proc is not None and self._proc.poll() is None

    def _pump_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        for raw in proc.stdout:
            line = raw.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                # Spec: the server MUST NOT write anything but messages to
                # stdout. A chatty server gets its noise ignored, not a crash.
                continue
            if isinstance(message, dict) and "id" in message and (
                "result" in message or "error" in message
            ):
                self._responses.put(message)
            # Notifications and server-initiated requests (roots/list, sampling)
            # are ignored: this client advertises no such capabilities.
        self._responses.put({"__closed__": True})

    def _pump_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        tail: list[str] = []
        for raw in proc.stderr:
            tail.append(raw.rstrip()[-400:])
            if len(tail) > 20:
                tail = tail[-20:]
        self._stderr_tail = " | ".join(tail)[-1500:]

    # -- JSON-RPC ----------------------------------------------------------

    def _send(self, message: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise McpError(f"server {self.name!r} is not running")
        try:
            proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            raise McpError(f"cannot write to server {self.name!r}: {exc}") from exc

    def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if self._http:
            self._http_post(message, expect_response=False)
            return
        self._send(message)

    def _request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._http:
            return self._request_http(method, params)
        with self._lock:
            self._id += 1
            request_id = self._id
            self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})
            deadline = time.monotonic() + self.timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise McpError(
                        f"{method}: no answer from {self.name!r} in {self.timeout:.0f}s"
                    )
                try:
                    message = self._responses.get(timeout=remaining)
                except queue.Empty:
                    continue
                if message.get("__closed__"):
                    raise McpError(
                        f"server {self.name!r} closed stdout during {method}"
                        + (f" (stderr: {self._stderr_tail[:300]})" if self._stderr_tail else "")
                    )
                if message.get("id") != request_id:
                    continue
                if "error" in message:
                    error = message.get("error") or {}
                    raise McpError(
                        f"{method}: server error {error.get('code')}: {error.get('message')}"
                    )
                result = message.get("result")
                return result if isinstance(result, dict) else {}

    # -- Streamable HTTP transport ----------------------------------------

    def _http_post(self, message: dict[str, Any], expect_response: bool) -> dict[str, Any]:
        """POST one JSON-RPC message to the endpoint.

        Headers follow the spec: `Accept` lists both response types, the session
        id (once the server gave us one) is echoed on every later request, and
        `MCP-Protocol-Version` is sent once a version has been negotiated.
        """
        body = json.dumps(message, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self.protocol and self._initialized:
            headers["MCP-Protocol-Version"] = self.protocol
        request = urllib.request.Request(
            self.url,
            data=body,
            headers=headers,
            method="POST",
        )
        try:
            response = urllib.request.urlopen(request, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            if exc.code == 404 and self._session_id:
                # The server dropped our session: start a new one (we may not be
                # inside initialize ourselves; the caller decides whether to retry).
                raise _SessionExpired(f"session expired at {self.url}: {detail}")
            raise McpError(f"HTTP {exc.code} from {self.url}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise McpError(f"cannot reach {self.url}: {exc}") from exc

        with response:
            session = response.headers.get("Mcp-Session-Id")
            if session:
                self._session_id = session.strip()
            if not expect_response:
                response.read()
                return {}
            content_type = (response.headers.get("Content-Type") or "").lower()
            if "text/event-stream" in content_type:
                return self._read_sse(response, message.get("id"))
            raw = response.read()
        return self._unwrap(raw, message.get("id"), message.get("method"))

    def _read_sse(self, response: Any, want_id: Any) -> dict[str, Any]:
        """Read an SSE response stream until the reply to our request arrives.

        The stream may carry server notifications and requests before the
        response; those are skipped (same rule as stdio: we advertise no
        server-initiated capabilities). Each event is `data:` lines terminated
        by a blank line.
        """
        method_hint = ""
        data_lines: list[str] = []
        for raw in response:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
                continue
            if line.strip() != "":
                # event:, id:, retry: — only `data:` matters for a single reply.
                continue
            if not data_lines:
                continue
            payload = "\n".join(data_lines)
            data_lines = []
            try:
                message = json.loads(payload)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("id") == want_id and (
                "result" in message or "error" in message
            ):
                return self._result_of(message, method_hint or "request")
        # A data block at EOF without its trailing blank line.
        if data_lines:
            try:
                message = json.loads("\n".join(data_lines))
            except ValueError:
                message = None
            if isinstance(message, dict) and message.get("id") == want_id and (
                "result" in message or "error" in message
            ):
                return self._result_of(message, method_hint or "request")
        raise McpError(
            f"SSE stream from {self.url} ended without a response for id {want_id!r}"
        )

    def _unwrap(self, raw: bytes, want_id: Any, method: Any) -> dict[str, Any]:
        text = raw.decode("utf-8", "replace").strip()
        if not text:
            raise McpError(f"empty response from {self.url} for {method}")
        try:
            message = json.loads(text)
        except ValueError as exc:
            raise McpError(f"non-JSON response from {self.url}: {text[:200]}") from exc
        if isinstance(message, list):
            message = next(
                (m for m in message if isinstance(m, dict) and m.get("id") == want_id),
                None,
            )
        if not isinstance(message, dict):
            raise McpError(f"unexpected response from {self.url}: {text[:200]}")
        if "error" in message:
            error = message.get("error") or {}
            raise McpError(
                f"{method}: server error {error.get('code')}: {error.get('message')}"
            )
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    def _result_of(self, message: dict[str, Any], method: str) -> dict[str, Any]:
        if "error" in message:
            error = message.get("error") or {}
            raise McpError(f"{method}: server error {error.get('code')}: {error.get('message')}")
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    def _request_http(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            self._id += 1
            message = {
                "jsonrpc": "2.0",
                "id": self._id,
                "method": method,
                "params": params or {},
            }
            try:
                return self._http_post(message, expect_response=True)
            except _SessionExpired as exc:
                if method == "initialize":
                    raise McpError(str(exc)) from exc
                # Spec: on 404 for a request carrying a session id, start a new
                # session with a fresh initialize, then retry the request once.
                self._session_id = ""
                self._initialized = False
                self._handshake()
                self._id += 1
                message["id"] = self._id
                return self._http_post(message, expect_response=True)

    def _handshake(self) -> None:
        result = self._request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": CLIENT_INFO,
            },
        )
        # Follow the version the server negotiated; without it, keep the one we asked for.
        self.protocol = str(result.get("protocolVersion") or PROTOCOL_VERSION)
        self.server_info = result.get("serverInfo") or {}
        self._initialized = True
        self._notify("notifications/initialized")

    # -- discovery / execution --------------------------------------------

    def list_tools(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(MAX_PAGES):
            params: dict[str, Any] = {}
            if cursor:
                params["cursor"] = cursor
            result = self._request("tools/list", params)
            found.extend(t for t in (result.get("tools") or []) if isinstance(t, dict))
            cursor = result.get("nextCursor")
            if not cursor:
                break
        self.tools = found
        return found

    def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
        """Invoke a tool. Returns (text, is_error). Raises McpError on transport/protocol errors."""
        result = self._request("tools/call", {"name": name, "arguments": arguments or {}})
        parts: list[str] = []
        for block in result.get("content") or []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                parts.append(str(block.get("text") or ""))
            elif kind == "resource":
                resource = block.get("resource") or {}
                parts.append(str(resource.get("text") or f"[resource {resource.get('uri') or '?'}]"))
            elif kind:
                parts.append(f"[{kind} content omitted]")
        structured = result.get("structuredContent")
        if structured is not None and not parts:
            parts.append(json.dumps(structured, ensure_ascii=False, default=str))
        text = "\n".join(p for p in parts if p).strip() or "(empty result)"
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + "\n...(MCP result truncated)"
        return text, bool(result.get("isError"))


# -- process-wide management --------------------------------------------------


def _split_command(command: str) -> list[str]:
    """Split a server command line. No shell: the server is exec'd directly."""
    command = str(command or "").strip()
    if not command:
        return []
    try:
        argv = shlex.split(command, posix=(os.name != "nt"))
    except ValueError:
        argv = command.split()
    if os.name == "nt":
        argv = [part.strip('"') for part in argv]
    return argv


def _tool_name(server: str, tool: str) -> str:
    """A model-facing tool name: `mcp_<server>_<tool>`, <= 64 chars.

    Provider APIs cap function names at 64 characters and restrict the alphabet.
    Two servers can both expose `search`; the prefix is what keeps them apart.
    """
    def clean(text: str) -> str:
        return re.sub(r"[^a-zA-Z0-9_-]+", "_", str(text or "")).strip("_") or "x"

    raw = f"mcp_{clean(server)}_{clean(tool)}"
    if len(raw) <= 64:
        return raw
    import hashlib

    tail = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
    return f"{raw[: 64 - 9]}_{tail}"


def parse_spec(spec: str) -> tuple[str, str]:
    """`name=command args` -> (name, command). Without `=` the name comes from argv[0]."""
    text = str(spec or "").strip()
    if not text:
        raise McpError("empty --mcp spec")
    if "=" in text:
        name, _, command = text.partition("=")
        name, command = name.strip(), command.strip()
    else:
        argv = _split_command(text)
        command = text
        name = Path(argv[0]).stem if argv else ""
        if name.lower().startswith("mcp-server-"):
            name = name[len("mcp-server-"):] or name
    if not name or not command:
        raise McpError(f"bad --mcp spec {spec!r}: expected NAME=COMMAND")
    return name, command


_CLIENTS: list[McpServer] = []
_CLIENTS_LOCK = threading.Lock()


def _client_specs_timeout() -> float:
    try:
        return float(os.environ.get("PPCAT_MCP_TIMEOUT") or 30.0)
    except ValueError:
        return 30.0


def start_all(specs: list[str] | None, cwd: Path | None = None) -> list[McpServer]:
    """Start every MCP server. A server that fails is reported and skipped.

    Never raises: one broken server must not make `ppcat run` unusable for
    everything else (the same rule as plugins).
    """
    started: list[McpServer] = []
    for raw in specs or []:
        try:
            name, command = parse_spec(raw)
        except McpError as exc:
            print(f"[mcp] {raw}: {exc}", file=sys.stderr)
            continue
        is_url = command.lower().startswith(("http://", "https://"))
        server = McpServer(
            name=name,
            command="" if is_url else command,
            url=command if is_url else "",
            cwd=cwd,
            timeout=_client_specs_timeout(),
        )
        try:
            server.start()
            tools = server.list_tools()
        except McpError as exc:
            print(f"[mcp] {name}: {exc}", file=sys.stderr)
            server.close()
            continue
        started.append(server)
        print(
            f"[mcp] {name}: {len(tools)} tools"
            + (f" · server {server.server_info.get('name')} {server.server_info.get('version') or ''}".rstrip()
               if server.server_info else "")
            + (f" · protocol {server.protocol}" if server.protocol else ""),
            file=sys.stderr,
        )
    with _CLIENTS_LOCK:
        _CLIENTS.extend(started)
    return started


def attach(registry: ToolRegistry, clients: list[McpServer] | None = None) -> list[str]:
    """Register each server's tools into a registry. Returns the local names added."""
    added: list[str] = []
    for server in clients if clients is not None else _CLIENTS:
        for spec in server.tools:
            remote = str(spec.get("name") or "").strip()
            if not remote:
                continue
            local = _tool_name(server.name, remote)
            if registry.get(local) is not None:
                # Two servers exposing the same name, or a re-attach into the
                # same registry: first one wins, the rest are reported.
                print(f"[mcp] {server.name}/{remote}: name {local} already taken; skipped",
                      file=sys.stderr)
                continue
            description = str(spec.get("description") or "").strip()
            header = f"[MCP {server.name}] {remote}"
            if description:
                header = f"{header} — {description}"
            schema = spec.get("inputSchema") or {"type": "object", "properties": {}}
            if not isinstance(schema, dict):
                schema = {"type": "object", "properties": {}}

            def caller(remote_name: str = remote, owner: McpServer = server):
                def invoke(**arguments: Any) -> str:
                    try:
                        text, is_error = owner.call_tool(remote_name, arguments)
                    except McpError as exc:
                        raise RuntimeError(str(exc)) from exc
                    if is_error:
                        raise RuntimeError(text or f"MCP tool {remote_name} reported an error")
                    return text

                return invoke

            registry.add(
                Tool(
                    name=local,
                    description=header[:1000],
                    parameters=schema,
                    fn=caller(),
                    # An MCP server reaches outside this process by definition:
                    # a filesystem server writes files, a github server opens
                    # issues. Conservative default, same as plugin tools.
                    effect=EFFECT_EXTERNAL,
                    owner=f"mcp:{server.name}",
                )
            )
            added.append(local)
    return added


def shutdown_all() -> None:
    with _CLIENTS_LOCK:
        clients, _CLIENTS[:] = list(_CLIENTS), []
    for server in clients:
        server.close()


def describe(clients: list[McpServer] | None = None) -> list[dict[str, Any]]:
    """For `ppcat tools` / audit-style output: what each server offers."""
    out = []
    for server in clients if clients is not None else _CLIENTS:
        for spec in server.tools:
            remote = str(spec.get("name") or "")
            out.append(
                {
                    "server": server.name,
                    "name": _tool_name(server.name, remote),
                    "remote": remote,
                    "description": str(spec.get("description") or ""),
                }
            )
    return out


atexit.register(shutdown_all)
