"""Provider adapters.

Contract, and it is deliberately strict:

    stream(messages, tools) yields TextDelta / ToolCallComplete chunks and MUST
    end with exactly one Done. Anything else is a ProviderError.

Why the "must end with Done" rule matters: if a stream can just stop, then
every caller has to guess whether that was completion, a dropped connection, or
a cancellation -- and retry logic leaks into the loop, the tool layer, and the
CLI. One terminal value keeps that decision in one place.

Retries do NOT live here. A provider is one attempt. Wrap it (see `Retrying` in
the README's "what to add next") if you want retries; do not build them into an
adapter, or you will fight it at the first cancellation.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import base64

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Union, Iterator, Protocol


class ProviderError(Exception):
    """A provider attempt failed. Retryable or not is the caller's decision."""


@dataclass
class TextDelta:
    text: str


@dataclass
class ToolCallComplete:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class Usage:
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


@dataclass
class Done:
    reason: str  # "stop" | "tool_calls" | "length" | "cancelled"
    usage: Usage = field(default_factory=Usage)


# typing.Union, not `A | B`: a module-level assignment is evaluated at import
# time, where PEP 604 needs Python 3.10+. `from __future__ import annotations`
# only covers annotations, not statements like this one.
Chunk = Union[TextDelta, ToolCallComplete, Done]


class Provider(Protocol):
    name: str

    def stream(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> Iterator[Chunk]: ...


# --- scripted provider: the one you use in tests and demos ------------------


@dataclass
class Turn:
    """One scripted assistant turn."""

    text: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    reason: str | None = None


class MockProvider:
    """Replays a fixed script. Deterministic, offline, no API key.

    This exists so the framework's hard parts (log, compaction, resume,
    cancellation) can be tested without a network or a bill.
    """

    name = "mock"

    def __init__(self, script: list[Turn], fallback_text: str = "（脚本已结束）"):
        self.script = list(script)
        self.fallback_text = fallback_text
        self.calls = 0

    def stream(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> Iterator[Chunk]:
        self.calls += 1
        turn = self.script.pop(0) if self.script else Turn(text=self.fallback_text)
        if turn.tool_calls:
            for i, call in enumerate(turn.tool_calls):
                yield ToolCallComplete(
                    id=str(call.get("id") or f"call_{self.calls}_{i}"),
                    name=str(call["name"]),
                    arguments=dict(call.get("arguments") or {}),
                )
            yield Done(reason=turn.reason or "tool_calls")
            return
        # Stream the text in word-ish slices so the CLI's streaming path is
        # exercised by every demo, not just the real provider.
        words = turn.text.split(" ")
        for i, word in enumerate(words):
            yield TextDelta(text=word if i == 0 else " " + word)
        yield Done(reason=turn.reason or "stop")


class DemoProvider:
    """A scripted provider that actually reacts to tool results.

    MockProvider replays canned text; this one reads the last tool result and
    reports it back. It exists so `ppcat run` demonstrates the real loop
    (tool call -> result -> answer) with no network and no API key.
    """

    name = "demo"

    def __init__(self) -> None:
        self.calls = 0

    def stream(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> Iterator[Chunk]:
        self.calls += 1
        available = {t.get("function", {}).get("name") for t in tools}

        if self.calls == 1 and "list_dir" in available:
            yield ToolCallComplete(id="demo-1", name="list_dir", arguments={"path": "."})
            yield Done(reason="tool_calls")
            return

        if self.calls == 2 and "read_file" in available:
            # Read something that actually exists. The first version hardcoded
            # README.md and produced "not a file" in a fresh directory -- a
            # terrible first impression for a demo that exists to prove the loop.
            target = self._pick_file(messages)
            if target:
                yield ToolCallComplete(
                    id="demo-2", name="read_file", arguments={"path": target, "limit": 25}
                )
                yield Done(reason="tool_calls")
                return

        tool_messages = [m for m in messages if m.get("role") == "tool"]
        body = str(tool_messages[-1].get("content") or "(没有工具结果)") if tool_messages else ""
        yield TextDelta(text="这是脚本演示，我读了工作区。最后一个工具返回：\n\n")
        yield TextDelta(text=body[:400])
        yield Done(reason="stop")

    @staticmethod
    def _pick_file(messages: list[dict[str, Any]]) -> str | None:
        """Choose a readable file from the most recent directory listing."""
        for message in reversed(messages):
            if message.get("role") != "tool":
                continue
            for line in str(message.get("content") or "").splitlines():
                name = line.strip()
                if not name or name.endswith("/") or name.startswith("["):
                    continue
                if name.startswith("."):
                    continue
                if name.rsplit(".", 1)[-1].lower() in {"md", "txt", "py", "toml", "json", "html"}:
                    return name
            break
        return None


# --- OpenAI-compatible provider: the one you use for real ------------------


def expand_images(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Turn `{"role": "user", "images": [path]}` into OpenAI content parts.

    The log stores image *paths*, not base64: a session with a hundred frames
    must not become a hundred megabytes of JSON. The bytes come back here, once
    per request, from the file on disk.

    A missing image is dropped rather than raised: the frame may have been
    cleaned up by then, and losing one picture must not lose the turn.
    """
    out: list[dict[str, Any]] = []
    for message in messages:
        images = message.get("images") or []
        if not images or message.get("role") != "user":
            out.append({k: v for k, v in message.items() if k != "images"})
            continue
        parts: list[dict[str, Any]] = [{"type": "text", "text": str(message.get("content") or "")}]
        for raw in images:
            try:
                data = Path(raw).read_bytes()
            except OSError:
                continue
            suffix = Path(raw).suffix.lower()
            mime = "image/jpeg" if suffix in (".jpg", ".jpeg") else "image/png"
            encoded = base64.b64encode(data).decode("ascii")
            parts.append(
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}}
            )
        if len(parts) == 1:
            # Nothing readable: send it as plain text rather than an empty part list.
            out.append({"role": "user", "content": parts[0]["text"]})
        else:
            out.append({"role": "user", "content": parts})
    return out


class OpenAICompatProvider:
    """Any `/chat/completions` + SSE server: OpenAI, DeepSeek, Ollama, vLLM.

    Verified against a local fake server in tests/test_ppcat.py; the wire
    format is the OpenAI streaming contract.
    """

    name = "openai-compat"

    def __init__(
        self,
        model: str,
        base_url: str | None = None,
        api_key: str | None = None,
        api_key_env: str = "OPENAI_API_KEY",
        timeout_s: float = 120.0,
        temperature: float | None = None,
        # Ask for a usage block by default. Without it the harness records token
        # COUNT estimates, and every cost number derived from them is a guess --
        # a --max-cost cap measured in guessed dollars is not a cap.
        include_usage: bool = True,
        max_tokens: int | None = None,
    ):
        self.model = model
        self.base_url = (base_url or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        self.api_key = api_key or os.environ.get(api_key_env) or ""
        self.timeout_s = timeout_s
        self.temperature = temperature
        # Needed to calibrate the local token estimator against the provider's
        # own count -- and to make cost accounting real instead of estimated.
        self.include_usage = include_usage
        # Set when a server rejects `stream_options`. Remembered so the second
        # turn does not pay for the same failed request again.
        self.usage_unsupported = False
        self.max_tokens = max_tokens

    def _payload(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": expand_images(messages),
            "stream": True,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        if self.max_tokens is not None:
            payload["max_tokens"] = self.max_tokens
        if self.include_usage:
            payload["stream_options"] = {"include_usage": True}
        return payload

    def stream(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> Iterator[Chunk]:
        body = json.dumps(self._payload(messages, tools)).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                **({"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}),
            },
        )
        try:
            response = urllib.request.urlopen(request, timeout=self.timeout_s)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:800]
            # Some compatible servers do not implement `stream_options` and
            # answer 400 rather than ignoring it. Usage accounting is worth one
            # retry, not a failed turn: drop the option, remember the decision,
            # and let the loop fall back to estimates for this provider.
            if (
                self.include_usage
                and exc.code == 400
                and "stream_options" in detail.lower()
            ):
                self.include_usage = False
                self.usage_unsupported = True
                body = json.dumps(self._payload(messages, tools)).encode("utf-8")
                request = urllib.request.Request(
                    f"{self.base_url}/chat/completions",
                    data=body,
                    method="POST",
                    headers=request.headers,
                )
                try:
                    response = urllib.request.urlopen(request, timeout=self.timeout_s)
                except urllib.error.HTTPError as second:
                    detail = second.read().decode("utf-8", "replace")[:800]
                    raise ProviderError(
                        f"HTTP {second.code} from {self.base_url}: {detail}"
                    ) from second
                except urllib.error.URLError as second:
                    raise ProviderError(
                        f"cannot reach {self.base_url}: {second.reason}"
                    ) from second
            else:
                raise ProviderError(f"HTTP {exc.code} from {self.base_url}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise ProviderError(f"cannot reach {self.base_url}: {exc.reason}") from exc

        finish: str | None = None
        usage = Usage()
        # index -> accumulating tool call
        pending: dict[int, dict[str, Any]] = {}
        try:
            with response:
                for raw in response:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line or line.startswith(":"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError as exc:
                        raise ProviderError(f"bad SSE chunk: {data[:200]}") from exc

                    if chunk.get("usage"):
                        usage = Usage(
                            prompt_tokens=chunk["usage"].get("prompt_tokens"),
                            completion_tokens=chunk["usage"].get("completion_tokens"),
                        )
                    for choice in chunk.get("choices") or []:
                        if choice.get("finish_reason"):
                            finish = choice["finish_reason"]
                        delta = choice.get("delta") or {}
                        if delta.get("content"):
                            yield TextDelta(text=delta["content"])
                        for call in delta.get("tool_calls") or []:
                            slot = pending.setdefault(
                                int(call.get("index", 0)),
                                {"id": "", "name": "", "arguments": ""},
                            )
                            if call.get("id"):
                                slot["id"] = call["id"]
                            fn = call.get("function") or {}
                            if fn.get("name"):
                                slot["name"] = fn["name"]
                            if fn.get("arguments"):
                                slot["arguments"] += fn["arguments"]
        except (TimeoutError, OSError) as exc:
            raise ProviderError(f"stream broke: {exc}") from exc

        if finish is None:
            raise ProviderError("stream ended without finish_reason")
        for slot in pending.values():
            if not slot["name"]:
                raise ProviderError("tool call delta ended without a function name")
            try:
                arguments = json.loads(slot["arguments"]) if slot["arguments"] else {}
            except json.JSONDecodeError as exc:
                # Two very different causes, and the caller must be able to tell
                # them apart: a stream that broke mid-JSON is worth retrying, a
                # reply cut off by the output cap is not -- retrying would burn
                # the same budget and fail identically.
                if finish == "length":
                    raise ProviderError(
                        f"TRUNCATED: the reply hit the output token cap while writing "
                        f"arguments for tool {slot['name']!r}. Ask for less per call "
                        f"(create the file in parts) or raise max_tokens."
                    ) from exc
                raise ProviderError(
                    f"tool {slot['name']} got unparseable arguments (stream ended "
                    f"mid-json, finish={finish}): {slot['arguments'][:200]}"
                ) from exc
            yield ToolCallComplete(
                id=slot["id"] or f"call_{slot['name']}", name=slot["name"], arguments=arguments
            )
        yield Done(reason="tool_calls" if pending else finish, usage=usage)
