"""把录音变成文字。

`ppcat` 的"说话"那半（TTS）早就有；缺的一直是"听懂"这半——麦克风只算响度，
知道有声但不知道说什么。这个模块补的正是这一段。

三条路，按「要不要外部服务」排：

- `OpenAICompatASR`：POST 到 `/audio/transcriptions`，任何兼容服务都能用。
  要 key、要联网、按量计费，但最准也最快。
- `CommandASR`：调一个本地命令，stdout 就是文字。whisper.cpp 的 `main`
  就长这样。不用 key，但要一块能跑得动的机器。
- `NullASR`：没有可用服务时占位，返回空串——上层据此退回「只算响度」的老行为。

**没有 ASR 时一切照旧**，这不是一个会让设备起不来的开关。
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


class ASR(Protocol):
    name: str

    def transcribe(self, wav: Path) -> str:
        """一段录音 → 一句话。听不出来返回空串，不要抛。"""
        ...


@dataclass
class NullASR:
    """没有识别服务时的占位。"""

    name: str = "none"

    def transcribe(self, wav: Path) -> str:
        return ""


class OpenAICompatASR:
    """OpenAI 的 `/audio/transcriptions` 协议。

    multipart 手写：标准库没有现成的表单编码，但一个文件字段够简单——
    自己拼边界比引一个 multipart 库省事。
    """

    name = "openai-compat"

    def __init__(
        self,
        model: str = "whisper-1",
        base_url: str = "https://api.openai.com/v1",
        api_key_env: str = "OPENAI_API_KEY",
        api_key: str = "",
        language: str = "zh",
        timeout_s: float = 60.0,
    ):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key or os.environ.get(api_key_env, "")
        self.language = language
        self.timeout_s = timeout_s

    def transcribe(self, wav: Path) -> str:
        try:
            data = wav.read_bytes()
        except OSError:
            return ""
        if not data:
            return ""

        boundary = "----ppcat" + os.urandom(8).hex()
        parts: list[bytes] = []
        for field, value in (("model", self.model), ("language", self.language)):
            parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n'
                f"{value}\r\n".encode()
            )
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="{wav.name}"\r\nContent-Type: audio/wav\r\n\r\n'.encode()
            + data
            + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode())
        body = b"".join(parts)

        request = urllib.request.Request(
            f"{self.base_url}/audio/transcriptions",
            data=body,
            method="POST",
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(len(body)),
                **({"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}),
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                payload = json.loads(response.read().decode("utf-8", "replace"))
        except (urllib.error.URLError, ValueError, OSError):
            return ""
        return str(payload.get("text") or "").strip()


@dataclass
class CommandASR:
    """本地命令：`whisper main -f <wav>` 这类，文字从 stdout 出来。

    命令里用 `{wav}` 占位。输出可能是多行，取最后一行非空——
    whisper.cpp 会把进度打到 stderr，stdout 才是文字。
    """

    command: str
    timeout_s: float = 120.0
    name: str = "command"
    # 上一次为什么没听清。TTS 早就有 why_not()，ASR 没有——于是断网之后
    # 设备永久「耳聋」，日志里一个字都没有。
    last_error: str = ""

    def transcribe(self, wav: Path) -> str:
        if not self.command:
            self.last_error = "没有配置识别命令"
            return ""
        if not wav.is_file():
            self.last_error = f"录音文件不存在：{wav}"
            return ""
        from .plat import run_bounded

        command = self.command.replace("{wav}", str(wav))
        code, out, err, timed_out = run_bounded(command, timeout=self.timeout_s)
        if timed_out:
            self.last_error = f"识别命令超时（{self.timeout_s}s），已杀整组"
            return ""
        if code != 0:
            self.last_error = f"识别命令退出 {code}：{(err or out).strip()[:120]}"
            return ""
        self.last_error = ""
        lines = [line.strip() for line in (out or "").splitlines() if line.strip()]
        return lines[-1] if lines else ""


def from_args(args) -> ASR:
    """按命令行参数造一个。默认什么都不做，行为跟以前完全一样。"""
    kind = str(getattr(args, "asr", "none") or "none").lower()
    if kind == "command" and getattr(args, "asr_cmd", ""):
        return CommandASR(
            command=args.asr_cmd,
            timeout_s=float(getattr(args, "asr_timeout", 120.0) or 120.0),
        )
    if kind == "openai":
        return OpenAICompatASR(
            model=getattr(args, "asr_model", None) or "whisper-1",
            base_url=getattr(args, "asr_base_url", None) or "https://api.openai.com/v1",
            api_key_env=getattr(args, "asr_key_env", None) or "OPENAI_API_KEY",
            language=getattr(args, "asr_language", None) or "zh",
        )
    return NullASR()
