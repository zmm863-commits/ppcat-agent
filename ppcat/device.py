"""`ppcat device`: run the agent as a small always-on robot.

The shape of the problem is different from `ppcat run`. There is no user typing:
something in the world changes, and that change is the prompt. So the loop is

    capture a frame -> did it change? -> if yes, run one turn -> the turn speaks
    -> wait out a cooldown -> repeat

Three decisions worth stating:

1. **Change detection is cheap and dumb on purpose.** Two frames are "the same"
   when their bytes are identical, and "different enough" when the file size
   moved by more than a threshold. Real motion detection needs an image library,
   and this project has no dependencies. A JPEG that changes size by 10% is a
   JPEG whose content changed; that is enough to decide "look at this one".

2. **The model decides whether to speak.** The trigger only says "the picture
   changed". If every change produced a sentence, the robot would narrate the
   air moving. The tools are `speak`, `look` and `wait`; silence is a legal
   answer, and the prompt says so.

3. **Hardware is a command, not a driver.** Camera, speaker and servo are
   configured as shell commands with a placeholder (`{out}`, `{text}`,
   `{angle}`). Termux, Raspberry Pi and a laptop each have different tools, and
   none of them should require a Python binding here. When no command is
   configured the device runs in simulation: it still captures (a synthetic
   frame), still triggers, still logs. That is what makes it testable.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

# How much the frame size has to move before we call it "something happened".
# Too small and a compression artefact triggers a turn; too large and a person
# walking past does not. 8% was picked by looking at two frames of the same
# empty room versus the same room with a chair moved.
DEFAULT_THRESHOLD = 0.08
DEFAULT_INTERVAL = 2.0
DEFAULT_COOLDOWN = 12.0

DEVICE_PERSONA = (
    "你叫泡泡猫。有人喊「泡泡猫」就是在叫你，先应一声，再听他要说什么。"
    "你是一个桌面机器人的大脑，坐在一个能看到前方的小盒子里。"
    "你的输入是一张刚拍的画面，你的输出只能是三种动作：说一句话、转一下头、或者什么都不做。"
    "看到画面变化时，先判断值不值得说话：有人经过、有新东西出现、有动静，可以说；"
    "光线轻微变化、画面只是噪声，就保持安静。"
    "不要描述画面，不要解释你在做什么，只说真正需要说出口的那一句。"
    "说的时候简短、自然，像一个人在房间里随口说的话。"
)


@dataclass
class Backend:
    """What this machine can actually do, and what to type if it cannot."""

    platform: str
    camera: str = ""
    speak: str = ""
    servo: str = ""
    mic: str = ""
    notify: str = ""
    notes: list[str] = field(default_factory=list)

    def describe(self) -> str:
        lines = [f"[device] 平台 {self.platform}"]
        lines.append(f"[device] 相机 {'模拟（没找到可用的拍照命令）' if not self.camera else self.camera}")
        lines.append(f"[device] 说话 {'只写日志（没找到 TTS）' if not self.speak else self.speak}")
        lines.append(f"[device] 转头 {'模拟' if not self.servo else self.servo}")
        lines.append(f"[device] 听声音 {'没接麦克风' if not self.mic else self.mic}")
        lines.append(f"[device] 通知 {'没有' if not self.notify else '说话时会弹一条'}")
        lines += [f"[device] 提示 {note}" for note in self.notes]
        return "\n".join(lines)


# Ordered by specificity: the first one present wins. Termux bundles its own
# camera and TTS binaries, Raspberry Pi OS renamed the camera tool in Bookworm,
# and a plain Linux box may have neither.
CAMERA_CANDIDATES = (
    # Termux 的相机没有分辨率参数，拍出来就是全分辨率（实测 2.4 MB 一张）。
    # 这会让每次触发都上传几 MB，所以提示里明说，见 Termux 分支的 notes。
    # 前置（camera 1）优先：脸和屏幕在同一侧，"它看着你"才成立。
    # 有些机型没有前置或权限不全，所以回退到后置（camera 0）。
    ("termux-camera-photo", "(termux-camera-photo -c 1 {out} || termux-camera-photo -c 0 {out})"),
    ("rpicam-still", "rpicam-still -o {out} --width 640 --height 480 -t 200 --nopreview"),
    ("libcamera-still", "libcamera-still -o {out} --width 640 --height 480 -t 200 --nopreview"),
    ("imagesnap", "imagesnap -q {out}"),
    ("fswebcam", "fswebcam -q --no-banner -r 640x480 {out}"),
)
NOTIFY_CANDIDATES = (
    # 手机锁屏时唯一看得见的通道。命令行里只放 ASCII：Windows 的 cmd.exe 用
    # ANSI 代码页传中文参数会乱码，而 stdin 是二进制通道，怎么说都对。
    ("termux-notification", "termux-notification --id ppcat-device --title ppcat"),
)
MIC_CANDIDATES = (
    # 一秒、16k、单声道：够判断"有没有动静"，又不至于每轮等太久。
    # 两个都写 wav，ppcat 用标准库 wave 读，不依赖任何解码器。
    ("termux-microphone-record", "termux-microphone-record -f {out} -l 1 -r 16000 -c"),
    # 树莓派 / 普通 Linux：alsa-utils 里的 arecord，Raspberry Pi OS 默认就有
    ("arecord", "arecord -q -f S16_LE -r 16000 -c 1 -d 1 {out}"),
    # macOS
    ("rec", "rec -q -r 16000 -c 1 -b 16 {out} trim 0 1"),
)
SPEAK_CANDIDATES = (
    ("termux-tts-speak", "termux-tts-speak {text}"),
    ("espeak-ng", "espeak-ng {text}"),
    ("espeak", "espeak {text}"),
    ("say", "say {text}"),
)


def detect_platform(env: dict[str, str] | None = None) -> str:
    env = env if env is not None else os.environ
    prefix = env.get("PREFIX", "")
    if "com.termux" in prefix or Path("/data/data/com.termux").is_dir():
        return "termux"
    if Path("/etc/rpi-issue").is_file() or Path("/proc/device-tree/model").is_file():
        try:
            model = Path("/proc/device-tree/model").read_text(errors="replace")
            if "Raspberry Pi" in model:
                return "raspberry-pi"
        except OSError:
            pass
        return "raspberry-pi"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        return "linux"
    return sys.platform


def detect_backends(
    which: Callable[[str], str | None] | None = None, env: dict[str, str] | None = None
) -> Backend:
    """Pick the first available camera / speaker for this machine.

    `which` is injectable so the detection itself is testable without any of
    these binaries being installed.
    """
    find = which or shutil.which
    platform = detect_platform(env)
    backend = Backend(platform=platform)

    for name, command in CAMERA_CANDIDATES:
        if find(name):
            backend.camera = command
            break
    # A phone camera has no resolution flag: one frame is ~2.4 MB, and every
    # trigger ships it to the model. ffmpeg is a 40 MB install but cuts that by
    # ~50x, which decides whether this is usable on a phone.
    if backend.camera.startswith("(termux-camera-photo") and find("ffmpeg"):
        backend.camera = (
            f"{backend.camera} && "
            "ffmpeg -y -loglevel error -i {out} -vf scale=480:-1 {out}.small.jpg && "
            "mv -f {out}.small.jpg {out}"
        )
        backend.notes.append("照片会被 ffmpeg 缩到 480 宽（原图约 2.4 MB）")
    for name, command in SPEAK_CANDIDATES:
        if find(name):
            backend.speak = command
            break
    for name, command in MIC_CANDIDATES:
        if find(name):
            backend.mic = command
            break
    for name, command in NOTIFY_CANDIDATES:
        if find(name):
            backend.notify = command
            break

    if platform == "termux":
        if backend.camera:
            backend.notes.append("用前置摄像头（camera 1），拍不到时自动退回后置")
        if not backend.camera or not backend.speak:
            backend.notes.append(
                "Termux 要先装 Termux:API 这个 App，再 pkg install termux-api，"
                "否则 termux-camera-photo / termux-tts-speak 不存在"
            )
        backend.notes.append("手机后台会被系统杀掉：先跑 termux-wake-lock，或者用 tmux 挂着")
        backend.notes.append("相机要存储权限：termux-setup-storage")
        if "(termux-camera-photo" in backend.camera and "ffmpeg" not in backend.camera:
            # Only when ffmpeg is missing: with it the command already shrinks.
            backend.notes.append(
                "手机相机拍的是全分辨率（实测 2.4 MB/张），每次触发都要上传；"
                "pkg install ffmpeg 之后会自动缩到 640 宽"
            )
    elif platform == "raspberry-pi":
        backend.notes.append("老系统用 libcamera-still，Bookworm 之后改名 rpicam-still")
        backend.notes.append("舵机没有通用命令，按你的接线写一个脚本，再用 --servo 指过去")
    elif platform == "macos":
        backend.notes.append("第一次用相机会弹权限，允许终端访问摄像头")
    else:
        backend.notes.append("没有相机就是模拟模式：一样能跑，只是画面是生成的纯色图")

    if not backend.servo:
        backend.notes.append("转头默认模拟；接舵机时用 --servo '你的脚本 {angle}'")
    return backend


@dataclass
class DeviceConfig:
    """Everything the loop needs, so the loop itself stays testable."""

    workspace: Path
    frames_dir: Path
    interval: float = DEFAULT_INTERVAL
    cooldown: float = DEFAULT_COOLDOWN
    threshold: float = DEFAULT_THRESHOLD
    camera_cmd: str = ""
    speak_cmd: str = ""
    servo_cmd: str = ""
    mic_cmd: str = ""
    notify_cmd: str = ""
    # XR-ESP32S3 视觉模块（见 ppcat/xr.py）。三个口各管一件事：
    # 眼睛（出图地址，空 = 用 camera_cmd / 模拟）、判断（识别结果串口）、
    # 腿（车体控制 host:port，空 = 舵机 / 模拟）。填了就优先于 shell 命令。
    esp32_url: str = ""
    esp32_serial: str = ""
    esp32_control: str = ""
    esp32_baud: int = 115200
    # 屏幕上那个齿轮改的就是这个文件。None = 没有可改的（比如测试里）
    settings_path: Any = None
    # 语音转文字。None = 没有识别服务，退回"只算响度"的老行为
    asr: Any = None
    # 语音合成（ppcat.tts）。None = 用 `speak_cmd` 那条 shell 路。
    # 有它的时候优先走它：同样是"出声"，这条嗓子带语气。
    tts: Any = None
    # Below this, a room is "quiet". RMS of ordinary speech at arm's length
    # lands around 0.05-0.15; a fan or air conditioner sits under 0.01.
    loudness: float = 0.05
    # 屏幕上那张脸（ppcat.face.Face）。None = 没接屏幕，只在终端里跑。
    face_state: Any = None
    # 算视线用的 ffmpeg（手机上已装）。空字符串 = 不追人，眼睛不动。
    gaze_cmd: str = ""
    turns: int = 0                      # 0 = run until stopped
    # A ceiling on frames looked at. `turns` counts triggers, and a long
    # cooldown can mean no trigger for hours; without this a test that asks for
    # three triggers in a quiet room never returns.
    max_frames: int = 0                 # 0 = no ceiling
    # Injected by tests; the real loop uses time.sleep / time.monotonic.
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic


@dataclass
class Frame:
    path: Path
    size: int
    digest: str
    simulated: bool = False
    # 这一帧哪来的（正常为空；模块没出图时写原因，日志里看得见）。
    source: str = ""


def frame_signature(data: bytes) -> tuple[int, str]:
    return len(data), hashlib.sha256(data).hexdigest()[:16]


def changed(previous: bytes | None, current: bytes, threshold: float) -> bool:
    """Whether this frame is different enough to be worth a look.

    File size alone was the first attempt and it was wrong in the obvious case:
    two pictures of the same resolution compress to nearly the same size, so a
    room going from red light to blue light looked like "no change" (both 115
    bytes). The share of differing bytes is cheap, needs no image library, and
    moves when the picture moves.

    This over-triggers on sensor noise by design: a missed event is worse than
    a model that looks and decides to stay quiet.
    """
    if previous is None:
        return True
    if previous == current:
        return False                     # byte-identical: nothing moved
    span = min(len(previous), len(current))
    if span == 0:
        return True
    same = sum(1 for a, b in zip(previous, current) if a == b)
    return (1 - same / span) >= threshold


def _run(cmd: str, timeout: float = 20.0, stdin_text: str | None = None) -> tuple[int, str]:
    """Run one hardware command. Missing commands are a report, not a crash.

    Goes through `plat.run_bounded` so a timeout kills the whole process group:
    a recorder or player that spawned its own children used to survive the
    timeout and keep consuming the device's CPU.
    """
    from .plat import run_bounded

    code, out, err, timed_out = run_bounded(cmd, timeout=timeout, stdin_text=stdin_text)
    if timed_out:
        return 124, (out + err) or f"超时（{timeout}s），已杀掉整组进程"
    return code, (out or "") + (err or "")


def _solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """A minimal PNG, so the simulated camera produces something a model can see.

    Writing a real image instead of a placeholder blob matters: the whole point
    of the simulation is to prove that "picture in, sentence out" works end to
    end without buying hardware.
    """
    import struct
    import zlib

    row = b"\x00" + bytes(rgb) * width
    raw = row * height

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


# Two "rooms" the simulated camera alternates between. Red and blue are far
# apart in every colour space, so a model that answers "红色" is really looking.
SIMULATED_ROOMS = ((198, 46, 46), (46, 72, 198))


# After this many consecutive real-camera failures, stop triggering the model
# on synthetic frames. The synthetic rooms alternate colours, so `changed()` is
# always true: a robot with a dead camera would otherwise call the model every
# cooldown forever, paying for pictures of nothing.
BLIND_AFTER = 3


class Camera:
    """Capture one frame, or a synthetic one when no camera is configured.

    `failures` counts consecutive real-camera failures; `blind` means the
    camera is not producing anything and the loop should stop treating
    synthetic frames as events.
    """

    def __init__(self, config: DeviceConfig):
        self.config = config
        self.config.frames_dir.mkdir(parents=True, exist_ok=True)
        self.count = 0
        self.failures = 0

    @property
    def blind(self) -> bool:
        return self.failures >= BLIND_AFTER

    def _prune(self, keep: int = 200) -> None:
        """只留最近若干帧。640x480 的 JPEG 约 50KB，7x24 跑几天能把 SD 卡写满。"""
        if self.count % 50:
            return
        frames = sorted(
            self.config.frames_dir.glob("frame-*"),
            key=lambda path: path.stat().st_mtime if path.exists() else 0,
        )
        for path in frames[:-keep]:
            try:
                path.unlink()
            except OSError:
                pass

    def capture(self) -> Frame:
        self.count += 1
        self._prune()
        # The simulated frames are PNGs (hand-written encoder); a real camera
        # decides its own format, and JPEG is what they all default to.
        suffix = ".jpg" if (self.config.camera_cmd or self.config.esp32_url) else ".png"
        target = self.config.frames_dir / f"frame-{self.count:05d}{suffix}"
        # 模块在手就用模块：它自己带 200 万像素摄像头和 ISP，主机不用再插
        # USB 摄像头。模块挂了才退回 shell 命令，命令也没有才模拟。
        if self.config.esp32_url:
            try:
                from . import xr

                body = xr.fetch_frame(self.config.esp32_url)
            except Exception as exc:  # noqa: BLE001 - 断电/热点掉了不该崩循环
                self.failures += 1
                frame = self._simulate(target)
                frame.simulated = True
                frame.source = f"模块没出图：{exc}"
                return frame
            target.write_bytes(body)
            self.failures = 0
            return self._describe(target)
        command = self.config.camera_cmd
        if not command:
            return self._simulate(target)
        code, output = _run(command.replace("{out}", str(target)))
        if code != 0 or not target.is_file():
            # A camera that fails must not stop the robot: fall back to a
            # synthetic frame and let the log say what happened. But count it:
            # a camera that has been dead for a while is not an event source.
            self.failures += 1
            frame = self._simulate(target)
            frame.simulated = True
            frame.source = f"拍照命令失败（{code}）：{output.strip()[:120]}"
            return frame
        self.failures = 0
        return self._describe(target)

    def _simulate(self, target: Path) -> Frame:
        body = _solid_png(48, 48, SIMULATED_ROOMS[self.count % len(SIMULATED_ROOMS)])
        target.write_bytes(body)
        size, digest = frame_signature(body)
        return Frame(target, size, digest, simulated=True)

    def _describe(self, target: Path) -> Frame:
        data = target.read_bytes()
        size, digest = frame_signature(data)
        return Frame(target, size, digest)


def wav_loudness(path: Path) -> float:
    """Loudness of a wav file, 0..1. Standard library only.

    `termux-microphone-record` writes wav; `wave` + `array` read it without any
    decoder. RMS over the whole clip is crude, but the question is only "is
    there something happening in the room", not "what was said".
    """
    import array
    import math
    import wave

    try:
        with wave.open(str(path), "rb") as handle:
            width = handle.getsampwidth()
            frames = handle.readframes(handle.getnframes())
    except (OSError, wave.Error, EOFError):
        return 0.0
    if not frames:
        return 0.0
    if width == 2:
        samples = array.array("h", frames)
        peak = 32768.0
    elif width == 1:
        # 8-bit wav is unsigned, centred on 128
        samples = array.array("b", bytes((byte - 128) & 0xFF for byte in frames))
        peak = 128.0
    else:
        return 0.0
    if not len(samples):
        return 0.0
    total = sum(sample * sample for sample in samples)
    return math.sqrt(total / len(samples)) / peak


class Ear:
    """Listen for a moment, or fake it when there is no microphone command."""

    def __init__(self, config: "DeviceConfig"):
        self.config = config
        self.count = 0

    def listen(self) -> tuple[float, Path | None]:
        self.count += 1
        target = self.config.frames_dir / f"ear-{self.count:05d}.wav"
        command = self.config.mic_cmd
        if not command:
            return 0.0, None
        code, _ = _run(command.replace("{out}", str(target)), timeout=15.0)
        if code != 0 or not target.is_file():
            return 0.0, None
        return wav_loudness(target), target


def notify(config: "DeviceConfig", title: str, body: str) -> None:
    """Put a line on the phone's screen. Silently does nothing when unavailable.

    This is the only channel that reaches a locked phone. Everything else the
    device says goes to stderr, which nobody is looking at.
    """
    if not config.notify_cmd:
        return
    text = f"{title}：{body}" if body else title
    _run(config.notify_cmd, timeout=10.0, stdin_text=text[:200])


class Voice:
    """Speak, or write the sentence to the log when there is no speaker."""

    def __init__(self, config: DeviceConfig):
        self.config = config
        self.spoken: list[str] = []

    def say(self, text: str) -> str:
        body = " ".join(str(text).split())[:400]
        if not body:
            return "没有内容可说"
        self.spoken.append(body)
        notify(self.config, "它说", body)

        # 优先用 TTS（语气更像人）；它没配好才落回 shell 命令。
        # 顺序不能反：反了之后，配了 TTS 也还是系统那个念稿子的声音。
        synthesizer = getattr(self.config, "tts", None)
        tts_note = ""
        if synthesizer is not None and getattr(synthesizer, "available", lambda: False)():
            result = str(synthesizer.speak(body))
            if not result.startswith("没出声"):
                return result
            # TTS 没成功别让这句消失：落回系统喇叭，同时把原因带出去
            tts_note = f"（TTS {result}）"

        command = self.config.speak_cmd
        if not command:
            return f"(模拟) 说：{body}{tts_note}"

        # 每次开口前读一遍设置：屏幕上的齿轮改完立刻生效，不用重启。
        settings = None
        if self.config.settings_path is not None:
            from . import settings as settings_module

            settings = settings_module.load(Path(str(self.config.settings_path)))
            command = settings_module.voice_command(command, settings)

        if "{text}" in command:
            # 老式：把话塞进命令行
            code, output = _run(command.replace("{text}", body.replace('"', "'")))
        else:
            # 新式：正文从 stdin 进，中文和标点都不打架
            code, output = _run(command, stdin_text=body + "\n")
        if code != 0:
            return f"说了，但扬声器命令失败（{code}）：{output.strip()[:120]}{tts_note}"
        return f"说：{body}{tts_note}"


class Neck:
    """Turn the head, if there is a head to turn.

    有舵机走舵机；没有舵机但接了车体（XR 模块 + 小车底盘），就把"转到 N 度"
    翻成方向脉冲——车没有脖子，但可以转个身，效果等价。
    """

    def __init__(self, config: DeviceConfig):
        self.config = config
        self.angle = 0
        self._body: Any = None

    def _carbody(self) -> Any:
        if self._body is None and self.config.esp32_control:
            from . import xr

            self._body = xr.CarBody(xr.parse_address(self.config.esp32_control))
        return self._body

    def look(self, angle: int) -> str:
        target = max(-90, min(90, int(angle)))
        command = self.config.servo_cmd
        self.angle = target
        if not command:
            body = self._carbody()
            if body is None:
                return f"(模拟) 转到 {target} 度"
            try:
                return body.pulse(target)
            except Exception as exc:  # noqa: BLE001 - 车没电了也不该崩机器人
                return f"车体转向失败：{exc}"
        code, output = _run(command.replace("{angle}", str(target)))
        if code != 0:
            return f"舵机命令失败（{code}）：{output.strip()[:120]}"
        return f"转到 {target} 度"


@dataclass
class DeviceStats:
    frames: int = 0
    triggers: int = 0
    spoken: list[str] = field(default_factory=list)
    heard: int = 0
    understood: int = 0
    typed: int = 0
    errors: int = 0
    # 相机连续失败后进入只听模式的帧数。非 0 说明这台机器的摄像头出了问题。
    blind_frames: int = 0
    # 最慢的一轮用了多少秒。`ppcat device` 一直在打印它，但字段不存在，
    # getattr 兜底成 0，于是那半句永远不显示——一个永远不会出现的诊断。
    slowest: float = 0.0


def _nap(config: "DeviceConfig", seconds: float, face_state: Any) -> bool:
    """睡一会儿，但有人说话就提前醒。

    不这么做的话，`sleep(interval)` 期间进来的话要干等最多一整个 interval——
    用户说完话屏幕迟迟不动，就是这个原因。
    """
    if seconds <= 0:
        return False
    deadline = config.clock() + seconds
    while True:
        if face_state is not None and face_state.pending():
            return True
        remaining = deadline - config.clock()
        if remaining <= 0:
            return False
        config.sleep(min(0.2, remaining))


def _chatty(config: "DeviceConfig") -> int:
    """屏幕上那个滑块的当前值。没接屏幕就用中等程度。"""
    if config.settings_path is None:
        return 1
    from . import settings as settings_module

    return int(settings_module.load(Path(str(config.settings_path))).get("chatty", 1))


MOOD_HINTS = (
    ("surprised", ("！", "！？", "惊", "竟然", "居然", "哇", "天哪")),
    ("shy", ("谢", "夸", "好看", "厉害", "喜欢")),
    ("sad", ("抱歉", "难过", "可惜", "遗憾", "唉")),
    ("happy", ("嘿", "哈", "开心", "好呀", "好嘞", "嗯！")),
)


def mood_of(text: str) -> str:
    """从它要说的话里挑一张脸。

    不额外调模型（那要多一次请求），就用话里的字面线索猜。
    猜不到就走 idle——宁可脸普通，也不要乱挂表情。
    """
    body = str(text or "")
    for mood, cues in MOOD_HINTS:
        if any(cue in body for cue in cues):
            return mood
    return ""


def recent_speech(agent: Any, limit: int = 3) -> list[str]:
    """What it already said, so it does not greet the same person twice.

    Read back out of the log rather than held in memory: the log is the only
    source of truth here, and after a restart the loop still knows.
    """
    said: list[str] = []
    try:
        events = list(agent.log.events)
    except Exception:  # noqa: BLE001 - a missing log is not worth a crash
        return said
    for event in events:
        if event.kind != "tool.result":
            continue
        if str(event.data.get("name") or "") != "speak":
            continue
        content = str(event.data.get("content") or "")
        if content.startswith("说："):
            said.append(content[2:].split("（")[0].strip())
    return said[-limit:]


CHATTY_LINES = {
    0: (
        "- 只是光线变化、空调风声、远处杂音：调用 wait，不要出声",
    ),
    1: (
        "- 只是光线变化、空调风声、远处杂音：调用 wait，不要出声",
    ),
    2: (
        "- 除非真的什么都没发生，否则都可以说一句；看到什么、想到什么都可以讲",
    ),
}


def trigger_message(frame: Frame, *, picture_changed: bool = True, loudness: float = 0.0,
                    said: list[str] | None = None, chatty: int = 1,
                    heard: str = "", observations: str = "") -> str:
    """The prompt that turns one changed picture (and maybe a sound) into a turn."""
    signals: list[str] = []
    if picture_changed:
        signals.append("画面和上一帧不一样了")
    if loudness > 0:
        signals.append(f"这一小段时间里有声音（响度 {loudness:.2f}，0 到 1）")
    if observations:
        signals.append("模块板端的识别结果有更新")
    lines = [
        "刚拍的一张画面就在这条消息里。" + ("；".join(signals) or "没有明显变化") + "。",
        "判断一下值不值得说话：",
        "- 有人、有新东西、有明显动静（画面或声音）：用 speak 说一句，需要的话用 look 转过去",
        *CHATTY_LINES.get(int(chatty), CHATTY_LINES[1]),
    ]
    if observations:
        # 板端已经认过的事实，比让模型看图猜更可靠——写在图片前面，
        # 它既是线索也是权威：二维码写了什么、人脸是谁，不用再猜。
        lines.insert(
            1,
            "模块自带的识别能力同时报了这些（这是板端算出来的事实，直接采信）：\n"
            + observations,
        )
    if heard:
        lines.insert(
            1,
            f"有人对你说：「{heard}」。用 speak 说一句话回应他"
            f"——这是唯一能出声的方式，不要读文件或执行命令。",
        )
    if int(chatty) >= 1:
        lines.insert(2, "- 你是个爱说话的人，一句话讲得不冷淡、带点自己的看法")
    if said:
        lines.append("你最近说过：" + " / ".join(f"「{line}」" for line in said))
        lines.append("如果这次没有新内容，就不要再重复一遍。")
    lines.append("只做一件事：调用一次 speak 或 wait 之后就结束这一轮，不要再调用任何工具。")
    return "\n".join(lines)


def run_device(
    agent: Any,
    config: DeviceConfig,
    stop: Callable[[], bool] | None = None,
    log: Callable[[str], None] | None = None,
) -> DeviceStats:
    """The device loop. Returns when `turns` is reached or `stop()` is true."""
    from . import xr

    say_raw = log or (lambda line: None)

    def say(line: str) -> None:
        """打一行日志，同时塞进屏幕的日志缓冲。

        后者是为调试：手机上跑出问题时，`curl /log` 就能看到它刚才
        在干什么，不用 adb 连、不用截图。
        """
        say_raw(line)
        face_now = config.face_state
        if face_now is not None and hasattr(face_now, "push_log"):
            face_now.push_log(line)

    camera = Camera(config)
    ear = Ear(config)
    stats = DeviceStats()
    face_state = config.face_state       # may be None: no screen attached

    # 板端识别的眼睛。打不开不算致命：设备继续跑，只是没有"它自己认出来"
    # 这一路信号——模块的识别结果是加分项，不是这台机器活着的前提。
    eye = None
    if config.esp32_serial:
        try:
            eye = xr.SerialEye(config.esp32_serial, baud=config.esp32_baud)
            eye.open_port()
            say(f"[device] 板端识别串口 {config.esp32_serial}（{config.esp32_baud} 波特率）")
        except Exception as exc:  # noqa: BLE001 - 没有串口也要继续当机器人
            say(f"[device] 板端识别串口打不开：{exc}（这一路信号没有，其余照常）")
            eye = None

    def finish(result: DeviceStats) -> DeviceStats:
        """所有出口都从这里走：串口要关，日志不能因为少关一个 fd 被人记住。"""
        if eye is not None:
            eye.close()
        return result

    def express(mood: str, text: str | None = None, gaze: float | None = None) -> None:
        """Tell the screen what to show. No screen, no call."""
        if face_state is not None:
            face_state.show(mood, text, gaze=gaze, seen=stats.triggers, spoke=len(stats.spoken))

    def face(symbol: str, note: str = "") -> None:
        """A one-line face on the terminal, so a running device looks alive."""
        line = f"{symbol} 第 {stats.frames} 帧 · 触发 {stats.triggers} · 听到 {stats.heard}"
        if note:
            line += f" · {note}"
        sys.stderr.write("\r\033[K" + line)
        sys.stderr.flush()
    previous: bytes | None = None
    previous_frame: Path | None = None
    previous_obs: tuple = ()
    last_spoke = -1e9

    while True:
        if stop is not None and stop():
            say("[device] 收到停止信号")
            return finish(stats)

        # 有人在对框里打字：这是他在跟我说话，比"画面变了"更要紧。
        typed = face_state.take_typed() if face_state is not None else ""
        if typed:
            stats.typed += 1
            say(f"\n[device] 你说：{typed}")
            notify(config, "你说了", typed)
            express("notice", typed)
            started = config.clock()
            try:
                # 只说"用户说：xxx"的话，模型会直接用文字回——文字没人听得见。
                # device 模式里唯一能被听见的出口是 speak 工具，所以必须点名要求。
                agent.log.append(
                    "user.message",
                    {
                        "text": (
                            f"有人对你说：「{typed}」\n"
                            "用 speak 说一句话回应他——这是唯一能出声的方式。\n"
                            "不要读文件、不要搜索项目、不要执行命令：你现在是桌面上"
                            "的机器人，不是编程助手。说完就结束这一轮。"
                        )
                    },
                    durable=True,
                )
                agent.run(None)
            except Exception as exc:  # noqa: BLE001 - 一句话失败不该让设备停
                stats.errors += 1
                say(f"[device] 这一轮失败：{type(exc).__name__}: {exc}")
            else:
                said = recent_speech(agent)
                if said:
                    # 别漏这一行：spoke 计数靠它。漏了之后屏幕上/日志里
                    # 永远显示"说过 0 句"，看着像没出声，其实 TTS 已经跑了。
                    stats.spoken.append(said[-1])
                    express(mood_of(said[-1]) or "talk", said[-1])
                else:
                    express("quiet")
                took = config.clock() - started
                stats.slowest = max(stats.slowest, took)
                say(f"[device]    这一轮 {took:.1f}s")
            if config.turns and stats.triggers + stats.typed >= config.turns:
                say(f"\n[device] 完成 {stats.triggers + stats.typed} 轮，退出")
                return finish(stats)
            continue

        frame = camera.capture()
        stats.frames += 1
        if face_state is not None:
            face_state.see(frame.path)

        # 板端识别：每帧顺手读一眼串口（非阻塞）。识别结果自己就是事件源——
        # 一个人站着不动，画面字节几乎没变，但"人脸从无到有"仍然值得看一眼。
        observations = eye.read() if eye is not None else []
        observation_text = xr.summarize(observations) if observations else ""
        observation_sig = tuple(item.signature() for item in observations)
        observation_event = bool(observations) and observation_sig != previous_obs
        previous_obs = observation_sig

        if camera.blind:
            # 相机连续失败：合成帧永远"有变化"，再触发就是拿钱买空气。
            # 只报一次，然后退避——等相机回来（failures 归零）自动恢复。
            stats.blind_frames += 1
            if stats.blind_frames == 1:
                say(
                    f"[device] 相机连续 {camera.failures} 次没出图，进入只听模式"
                    f"（不再为模拟帧调用模型）"
                )
                notify(config, "相机没反应", "已进入只听模式，检查摄像头或权限")
                express("notice", "看不见了")
            # 出口要放在这个分支里：下面的 turns/max_frames 检查在循环末尾，
            # 而这里 `continue` 跳过了它——少了这两行，瞎了的设备会永远转下去。
            if config.max_frames and stats.frames >= config.max_frames:
                say(f"[device] 看满 {stats.frames} 帧（相机没出图），退出")
                return finish(stats)
            pause = min(config.interval * (2 ** min(stats.blind_frames - 1, 5)), 60.0)
            config.sleep(pause)
            continue
        try:
            current = frame.path.read_bytes()
        except OSError:
            current = b""

        picture_changed = changed(previous, current, config.threshold)

        # 录一秒加处理要几百毫秒，而画面已经变了的时候听声音毫无意义——
        # 它迟一步响应，用户就是"这孩子反应慢"。所以声音只在画面没动时听。
        loudness = 0.0
        heard_text = ""
        if config.mic_cmd and not picture_changed:
            loudness, wav = ear.listen()
            if loudness >= config.loudness:
                stats.heard += 1
                # 能识别就把听到的话也带上；识别不了就只算"有动静"。
                if config.asr is not None and wav is not None:
                    heard_text = str(config.asr.transcribe(wav) or "").strip()
                    if heard_text:
                        stats.understood += 1
                        say(f"[device]    听清了：{heard_text}")
        if picture_changed or loudness >= config.loudness or observation_event:
            face("(⊙_⊙)", "注意到变化")
            # 眼睛看哪：板端给了人脸框就用它（那是真检测，比帧差猜的准）；
            # 没有模块才退回前后帧差。算不出来就不动——乱瞟比不看更像坏了。
            gaze = None
            for item in observations:
                if item.gaze is not None:
                    gaze = item.gaze
                    break
            if gaze is None and face_state is not None and config.gaze_cmd:
                from .face import gaze_from_frames

                gaze = gaze_from_frames(previous_frame, frame.path, decoder=config.gaze_cmd)
            express("notice", gaze=gaze)
            now = config.clock()
            if now - last_spoke >= config.cooldown:
                stats.triggers += 1
                say(
                    f"[device] 第 {stats.triggers} 次触发：{frame.path.name} "
                    f"（{frame.size} 字节{'，模拟' if frame.simulated else ''}）"
                )
                reasons: list[str] = []
                if picture_changed:
                    reasons.append("画面变了")
                if loudness >= config.loudness:
                    reasons.append(f"有声音（{loudness:.2f}）")
                if observation_event:
                    reasons.append("板端识别有新结果")
                why = "，".join(reasons) or "画面变了"
                say(f"\n[device]    信号：{why}")
                if observation_text:
                    for line in observation_text.splitlines():
                        say(f"[device]    板端：{line.lstrip('- ')}")
                notify(config, "它有动静了", f"第 {stats.triggers} 次 · {why}")
                express("think")
                try:
                    agent.log.append(
                        "user.message",
                        {
                            "text": trigger_message(
                                frame,
                                picture_changed=picture_changed,
                                loudness=loudness if loudness >= config.loudness else 0.0,
                                said=recent_speech(agent),
                                chatty=_chatty(config),
                                heard=heard_text,
                                observations=observation_text,
                            ),
                            "images": [str(frame.path)],
                        },
                        durable=True,
                    )
                    agent.run(None)
                except Exception as exc:  # noqa: BLE001 - a device must keep standing
                    stats.errors += 1
                    say(f"[device] 这一轮失败：{type(exc).__name__}: {exc}")
                last_spoke = now
                said = recent_speech(agent)
                face("(◕‿◕)♪" if said else "(－_－)", said[-1][:16] if said else "看过，没说话")
                if said:
                    stats.spoken.append(said[-1])
                    express("talk", said[-1])
                else:
                    express("quiet")
                # 慢在哪：设备上最常见的是 ASR/TTS 起的子进程。这条路径
                # （画面触发）才是主力，typed 只是少数情况。
                took = config.clock() - now
                stats.slowest = max(stats.slowest, took)
                say(f"[device]    这一轮 {took:.1f}s")
            else:
                say("\n[device] 有变化，但还在冷却期")
                face("(－_－)", "冷却中")
                express("quiet")
        previous = current
        previous_frame = frame.path

        if config.turns and stats.triggers >= config.turns:
            say(f"\n[device] 完成 {stats.triggers} 次触发，退出")
            return finish(stats)
        if config.max_frames and stats.frames >= config.max_frames:
            say(f"[device] 看满 {stats.frames} 帧，退出")
            return finish(stats)
        # 等人说话，而不是死睡一个 interval——说完话屏幕要立刻有反应
        _nap(config, config.interval, face_state)


SYSTEMD_TEMPLATE = """[Unit]
Description=ppcat agent device ({workspace})
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory={workspace}
Environment=PPCAT_HOME={home}
ExecStart={python} -m ppcat.cli device --workspace {workspace} --interval {interval} --cooldown {cooldown}{extra}
Restart=always
RestartSec=5
# The log is the only source of truth, so it must survive a crash of the service
# itself, not just of the agent.
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
"""


def systemd_unit(config: DeviceConfig, python: str | None = None, extra: str = "") -> str:
    """A unit file the user can drop into /etc/systemd/system and enable."""
    interpreter = python or shutil.which("python3") or "python3"
    return SYSTEMD_TEMPLATE.format(
        workspace=config.workspace,
        home=Path.home() / ".ppcat",
        python=interpreter,
        interval=config.interval,
        cooldown=config.cooldown,
        extra=extra,
    )
