"""把一句话变成声音——不用系统那个"机器人腔"。

手机自带的 `termux-tts-speak` 能听懂，但那是念稿子的声音，一句一句平着出来。
MiMo-V2.5-TTS 是**指令式**的：请求里先写一段"你该怎么读"，再给要读的那句，
所以它能带语气、有起伏。返回的是一段 wav，落盘之后用播放器放出来。

接口形状是 OpenAI 兼容的 chat/completions：

    POST {base}/chat/completions
    Authorization: Bearer $MIMO_API_KEY
    {
      "model": "mimo-v2.5-tts",
      "messages": [
        {"role": "user",      "content": "怎么读"},
        {"role": "assistant", "content": "要读的那句话"}
      ],
      "audio": {"format": "wav", "voice": "冰糖"}
    }

回应里 `choices[0].message.audio.data` 是 base64 的 wav。

**没有 key 就不启用**，设备照旧用 `--speak` 那条路——这不是一个会让机器人
起不来的开关，只是一条更好的嗓子。
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

DEFAULT_API_URL = "https://api.xiaomimimo.com/v1"
DEFAULT_MODEL = "mimo-v2.5-tts"
DEFAULT_VOICE = "冰糖"

# 桌面机器人不是播音员：短、自然、别端着。太长会显得像在念通知。
DEFAULT_STYLE = (
    "自然、亲切、口语化，像一个认识对方的人在屋里说话；"
    "语速偏慢一点，句子短，别像在朗读。"
)

# 播放器按"这台机器上最可能有的"排。每个都用 {file} 占位。
PLAYERS: tuple[tuple[str, str], ...] = (
    ("termux-media-player", "termux-media-player play {file}"),
    ("mpv", "mpv --no-video --really-quiet {file}"),
    ("ffplay", "ffplay -nodisp -autoexit -loglevel quiet {file}"),
    ("afplay", "afplay {file}"),
    ("paplay", "paplay {file}"),
    ("aplay", "aplay -q {file}"),
)


class TTS(Protocol):
    name: str

    def speak(self, text: str) -> str:
        """念一句。失败返回说明文字，不要抛。"""
        ...


@dataclass
class NullTTS:
    """没配 TTS 时的占位。"""

    name: str = "none"

    def available(self) -> bool:
        return False

    def why_not(self) -> str:
        return "没启用 TTS"

    def speak(self, text: str) -> str:
        return ""


def detect_player() -> str:
    """找一个能放 wav 的命令。找不到返回空串。"""
    for binary, template in PLAYERS:
        if shutil.which(binary):
            return template
    return ""


@dataclass
class MiMoTTS:
    """MiMo-V2.5-TTS。合成一段 wav，然后交给播放器。"""

    api_url: str = DEFAULT_API_URL
    api_key_env: str = "MIMO_API_KEY"
    model: str = DEFAULT_MODEL
    voice: str = DEFAULT_VOICE
    style: str = DEFAULT_STYLE
    player: str = ""
    timeout_s: float = 60.0
    workdir: Path | None = None
    name: str = "mimo-tts"
    _cache: dict[str, Path] = field(default_factory=dict)

    # -- 配置检查 ---------------------------------------------------

    @property
    def api_key(self) -> str:
        return os.environ.get(self.api_key_env, "").strip()

    def available(self) -> bool:
        """key 和播放器都在才算能用。"""
        return bool(self.api_key) and bool(self.player or detect_player())

    def why_not(self) -> str:
        """不能用的原因，一句话。"""
        if not self.api_key:
            return f"环境变量 {self.api_key_env} 是空的"
        if not (self.player or detect_player()):
            return "找不到播放器（termux-media-player / mpv / ffplay 都没有）"
        return ""

    # -- 合成 -------------------------------------------------------

    def synthesize(self, text: str) -> Path:
        """一句话 → 一个 wav 文件。同一句重复说不再花钱。"""
        body = text.strip()
        if body in self._cache and self._cache[body].is_file():
            return self._cache[body]

        payload = {
            "model": self.model,
            "messages": [
                {"role": "user", "content": self.style},
                {"role": "assistant", "content": body},
            ],
            "audio": {"format": "wav", "voice": self.voice},
        }
        request = urllib.request.Request(
            f"{self.api_url.rstrip('/')}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
            raw = response.read()
        try:
            data = json.loads(raw.decode("utf-8"))
            encoded = data["choices"][0]["message"]["audio"]["data"]
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise RuntimeError(f"返回里没有 audio.data：{raw[:160]!r}") from exc

        audio = base64.b64decode(encoded)
        target_dir = self.workdir or Path(tempfile.gettempdir())
        target_dir.mkdir(parents=True, exist_ok=True)
        # hashlib, not hash(): `hash()` is salted per process (PYTHONHASHSEED),
        # so every restart recomputed different names and the old wav files
        # became orphans that nothing would ever delete.
        import hashlib as _hashlib

        digest = _hashlib.sha256(body.encode("utf-8")).hexdigest()[:8]
        path = target_dir / f"tts-{digest}.wav"
        path.write_bytes(audio)
        self._cache[body] = path
        return path

    def prune_cache(self, keep_seconds: float = 24 * 3600) -> int:
        """删掉上次运行留下的 wav。返回删了几个。

        不清理的话，一个每天重启的设备会把临时目录堆成几百兆——而且因为
        以前用 `hash()` 命名，重启后连"这是同一句话"都认不出来，缓存永远不命中。
        """
        import time as _time

        target_dir = self.workdir or Path(tempfile.gettempdir())
        if not target_dir.is_dir():
            return 0
        cutoff = _time.time() - keep_seconds
        removed = 0
        for path in target_dir.glob("tts-*.wav"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed

    def duration(self, wav: Path) -> float:
        """wav 有多长。算不出来返回 0——播放器不依赖这个值。"""
        try:
            with wave.open(str(wav), "rb") as handle:
                return handle.getnframes() / float(handle.getframerate() or 1)
        except (wave.Error, OSError, EOFError):
            return 0.0

    # -- 放出来 -----------------------------------------------------

    def speak(self, text: str) -> str:
        body = " ".join(str(text).split())[:400]
        if not body:
            return "没有内容可说"
        reason = self.why_not()
        if reason:
            return f"没出声：{reason}"

        try:
            wav = self.synthesize(body)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read()[:160].decode("utf-8", "replace")
            except OSError:
                pass
            return f"没出声：TTS 接口 HTTP {exc.code} {detail}".strip()
        except (urllib.error.URLError, RuntimeError, OSError) as exc:
            return f"没出声：TTS 失败 {type(exc).__name__}: {exc}"

        from .plat import run_bounded

        command = self.player or detect_player()
        code, out, err, timed_out = run_bounded(
            command.replace("{file}", str(wav)), timeout=120
        )
        if timed_out:
            return "没出声：播放器超时（已杀整组进程）"
        if code == 127:
            return f"没出声：播放器起不来 {err.strip()[:120]}"
        if code != 0:
            tail = (err or out).strip()[:120]
            return f"没出声：播放器返回 {code} {tail}"
        return f"说：{body}"


def from_args(args) -> TTS:
    """按命令行参数决定用哪条嗓子。

    没明确要 TTS、或者 key 不在，就返回 NullTTS，上层继续用 `--speak`。
    """
    choice = str(getattr(args, "tts", "") or "").strip().lower()
    if choice in ("", "none", "off", "0"):
        return NullTTS()
    if choice not in ("mimo", "mimo-tts"):
        raise SystemExit(f"--tts 只能是 mimo 或 none，收到 {choice!r}")

    tts = MiMoTTS(
        api_url=str(getattr(args, "tts_api_url", "") or DEFAULT_API_URL),
        api_key_env=str(getattr(args, "tts_key_env", "") or "MIMO_API_KEY"),
        model=str(getattr(args, "tts_model", "") or DEFAULT_MODEL),
        voice=str(getattr(args, "tts_voice", "") or DEFAULT_VOICE),
        style=str(getattr(args, "tts_style", "") or DEFAULT_STYLE),
        player=str(getattr(args, "player", "") or ""),
        timeout_s=float(getattr(args, "tts_timeout", 60.0) or 60.0),
    )
    # 不在这里抛错：设备还能用 `--speak` 跑，只是嗓子没换成。
    return tts
