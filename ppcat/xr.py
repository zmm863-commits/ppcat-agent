"""XR-ESP32S3 视觉模块的适配层：它的眼睛、它的判断、它的腿。

小二极客 XR-ESP32S3 视觉模块（ESP32-S3-WROOM-1-N16R8，16MB Flash + 8MB
PSRAM）出厂跑图传固件：上电自建热点 `ESP32-Camera`，浏览器开
`192.168.4.1` 就能看到画面；换上识别固件后，人脸 / 颜色 / 二维码 / 猫脸
的识别结果从串口 115200 打出来；配上智能小车底盘，控制指令走 TCP 2001
的五字节帧。这三样正好是 `ppcat device` 缺的三块：

1. **眼睛** —— `fetch_frame` 从模块的 MJPEG 流里抠一帧 JPEG。模块自己带
   200 万像素摄像头和 ISP，主机不用再插 USB 摄像头。
2. **判断** —— `SerialEye` 读串口、`parse_line` 把固件打印变成结构化的
   观测（谁、在哪、多可信）。板端已经算完的东西，主机不用再传图给模型
   去猜"画面里有没有人"。
3. **腿** —— `CarBody` 说底盘那套五字节协议（`FF 00 [指令] 00 FF`，
   TCP 2001 透传 UART 9600）。机器人从"只能转头"变成"能走过去看"。

三个决定：

* **零依赖。** urllib / socket / termios / select / re 全是标准库，和内核
  一个规矩：同一份代码在树莓派、Termux、Windows 上跑，跑不了的地方如实说
  跑不了（Windows 没有 termios，串口直接报"不支持"而不是崩）。
* **串口是非阻塞的。** 设备循环每两秒看一眼，串口不能挡住取帧；固件没在
  说话时 `read()` 立刻返回空列表。
* **观测是"事件源"。** 二维码从无到有、人脸从无到有，即使画面字节几乎没
  变（静止的人），也是一次值得触发的变化——所以观测有自己的触发条件，
  不依附于画面差异。
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
import re
import socket
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse, urlunparse
from urllib.request import Request, urlopen

# AP 模式下的默认地址（固件出厂即如此）。STA 模式下模块会拿到局域网 IP，
# 用户拿 --esp32 覆盖即可。
DEFAULT_BASE = "http://192.168.4.1"
DEFAULT_CONTROL_PORT = 2001
DEFAULT_BAUD = 115200

# 一帧最多读多少字节。320x240 的 JPEG 约 20-60KB，8MB 是纯保险丝：
# 流被别的东西占住（比如浏览器同时在看）时，读到上限就报错，不无限攒。
FRAME_LIMIT = 8_000_000

# 车体协议：5 字节定长帧 0xFF 0x00 [指令] 0x00 0xFF，指令见 MOVE。
FRAME_HEADER = b"\xff\x00"
FRAME_TAIL = b"\x00\xff"

# 固件文档里那张表：停止/前进/后退/右转/左转。
MOVE = {"stop": 0, "forward": 1, "back": 2, "right": 3, "left": 4}


class XRError(Exception):
    """模块这边的问题：连不上、读不到帧、串口打不开。都如实往上抛。"""


# --------------------------------------------------------------------------
# 眼睛：从模块抓一帧
# --------------------------------------------------------------------------


def _first_jpeg(buffer: bytes) -> bytes | None:
    """从字节流里切出第一个完整的 JPEG（SOI 到 EOI）。

    MJPEG 流是 `--boundary --headers --jpeg --boundary ...` 的拼接，直接
    `read()` 整个响应会永远读不完；按 JPEG 自身的定界符切才停得下来。
    """
    start = buffer.find(b"\xff\xd8")
    if start < 0:
        return None
    end = buffer.find(b"\xff\xd9", start + 2)
    if end < 0:
        return None
    return buffer[start : end + 2]


def fetch_frame(url: str, timeout: float = 6.0) -> bytes:
    """抓一帧 JPEG。`url` 可以是单帧接口（/capture）或流接口（:81/stream）。

    两种都先找 JPEG 定界符：单帧响应本身就是一整个 JPEG，切出来等于原样；
    流响应切出当前帧。这样调用方不需要知道自己连的是哪一种。
    """
    if not url:
        raise XRError("没有配置模块地址")
    base = url if "://" in url else f"http://{url}"
    request = Request(base, headers={"User-Agent": "ppcat-device"})
    try:
        with urlopen(request, timeout=timeout) as response:
            content_type = (response.headers.get("Content-Type") or "").lower()
            if "multipart" in content_type or "mixed" in content_type:
                buffer = b""
                while len(buffer) < FRAME_LIMIT:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    buffer += chunk
                    frame = _first_jpeg(buffer)
                    if frame:
                        return frame
                raise XRError("流里没读到完整的一帧（可能被别的观看者占住了）")
            data = response.read(FRAME_LIMIT)
    except XRError:
        raise
    except Exception as exc:  # noqa: BLE001 - 网络错误统一翻译成人话
        raise XRError(f"连不上 {base}：{exc}") from exc

    frame = _first_jpeg(data)
    if frame:
        return frame
    if data[:2] == b"\xff\xd8":
        # 只有 SOI 没等到 EOI：响应被截断了，宁可报错也不给半张图。
        raise XRError("帧读了一半就断了")
    raise XRError(f"{base} 返回的不是 JPEG（{len(data)} 字节）")


def probe(base: str = DEFAULT_BASE, timeout: float = 2.0) -> str:
    """探测模块在哪个地址出图，返回可用 URL；都不通就报错。

    顺序按"固件文档里怎么写的"来：出厂固件的单帧接口在根路径 `/capture`，
    图传流在 81 端口 `/stream`。先试便宜的（单帧一次 GET 完事）。
    """
    root = base.rstrip("/")
    parsed = urlparse(root if "://" in root else f"http://{root}")
    host = parsed.hostname or "192.168.4.1"
    # 第一个候选沿用用户给的端口（单帧接口和流可能都在同一个端口上），
    # 第二个才按固件文档去试 81 端口的图传流。
    candidates = [
        urlunparse((parsed.scheme, parsed.netloc or host, "/capture", "", "", "")),
        urlunparse((parsed.scheme, f"{host}:81", "/stream", "", "", "")),
    ]
    errors: list[str] = []
    for candidate in candidates:
        try:
            fetch_frame(candidate, timeout=timeout)
            return candidate
        except XRError as exc:
            errors.append(str(exc))
    raise XRError("模块没探到（" + "；".join(errors) + "）。热点连了吗？")


# --------------------------------------------------------------------------
# 判断：板端识别结果 → 结构化观测
# --------------------------------------------------------------------------


@dataclass
class Observation:
    """板端说它看到了什么。`text` 是给模型看的一句话，`gaze` 是视线建议。"""

    kind: str                       # face / face-id / cat / color / qr / line
    text: str
    gaze: float | None = None       # -1（偏左）.. 1（偏右），来自人脸框中心
    box: tuple[int, int, int, int] | None = None

    def signature(self) -> tuple[str, str]:
        return (self.kind, self.text)


# 串口样本全部来自厂商课程文档里贴的真实输出（320x240 画面）。
_BOX = re.compile(
    r"detection_result:.*?\[\s*\d+\s*\]:\s*\(\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)\s*\)"
)
_LANDMARKS = re.compile(
    r"left eye:\s*\((\d+),\s*(\d+)\).*?right eye:\s*\((\d+),\s*(\d+)\).*?"
    r"nose:\s*\((\d+),\s*(\d+)\).*?mouth left:\s*\((\d+),\s*(\d+)\).*?"
    r"mouth right:\s*\((\d+),\s*(\d+)\)"
)
_RECOGNITION = re.compile(
    r"\[recognition result\]\s*id:\s*(\d+),\s*name:\s*([^,]+),\s*similarity:\s*([0-9.]+)"
)
_CAT = re.compile(r"score:\s*([0-9.]+),\s*box:\s*\[\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)\s*[\]\)]")
_COLOR = re.compile(r"(COLOR_[A-Z]+)\s*中心点:\s*\(\s*(\d+)\s*,\s*(\d+)\s*\),\s*宽度:\s*(\d+),\s*高度:\s*(\d+)")
_QR = re.compile(r"num_codes:\s*(\d+)\s+QR code:\s*(.+?)\s*$")
_LINE = re.compile(r"计算线中心偏差:\s*x1=(-?\d+),\s*x2=(-?\d+),\s*偏差=(-?[\d.]+)")

# 画面宽度：颜色/二维码/人脸坐标都是在这块 320x240 的屏上算的。
FRAME_WIDTH = 320.0

COLOR_NAMES = {
    "COLOR_RED": "红色", "COLOR_GREEN": "绿色", "COLOR_BLUE": "蓝色",
    "COLOR_YELLOW": "黄色", "COLOR_BLACK": "黑色", "COLOR_WHITE": "白色",
    "COLOR_ORANGE": "橙色", "COLOR_PURPLE": "紫色",
}


def gaze_of(box: tuple[int, int, int, int], width: float = FRAME_WIDTH) -> float:
    """人脸框中心在画面里的水平位置，-1..1。偏左为负——和 `look` 的角度
    约定一致（负数向左），模型不需要换算。"""
    x1, _, x2, _ = box
    center = (x1 + x2) / 2.0
    return round(max(-1.0, min(1.0, (center / width - 0.5) * 2)), 2)


def parse_line(line: str) -> Observation | None:
    """一行串口输出 → 一条观测；不是识别结果的行返回 None（固件日志很吵）。"""
    text = line.strip()
    if not text:
        return None

    match = _RECOGNITION.search(text)
    if match:
        name, similarity = match.group(2).strip(), float(match.group(3))
        return Observation(
            "face-id",
            f"认识这张脸：{name}（相似度 {similarity:.2f}）",
        )

    match = _BOX.search(text)
    if match:
        box = tuple(int(match.group(i)) for i in range(1, 5))
        return Observation("face", f"检测到人脸，框 {box}", gaze=gaze_of(box), box=box)  # type: ignore[arg-type]

    match = _CAT.search(text)
    if match:
        score = float(match.group(1))
        box = tuple(int(match.group(i)) for i in range(2, 6))
        return Observation("cat", f"检测到猫脸（得分 {score:.2f}，框 {box}）")  # type: ignore[arg-type]

    match = _COLOR.search(text)
    if match:
        name = match.group(1)
        x, y = int(match.group(2)), int(match.group(3))
        width, height = int(match.group(4)), int(match.group(5))
        friendly = COLOR_NAMES.get(name, name)
        return Observation(
            "color",
            f"识别到{friendly}，中心 ({x}, {y})，色块 {width}x{height}",
        )

    match = _QR.search(text)
    if match:
        count, content = int(match.group(1)), match.group(2)
        if count <= 0:
            return None
        return Observation("qr", f"读到二维码，内容：{content}")

    match = _LINE.search(text)
    if match:
        x1, x2, deviation = int(match.group(1)), int(match.group(2)), float(match.group(3))
        side = "偏左" if deviation < 0 else "偏右" if deviation > 0 else "居中"
        return Observation(
            "line",
            f"巡线中：黑线中心 x1={x1} x2={x2}，偏差 {deviation:+.1f}（{side}）",
        )

    return None


def parse_lines(lines: list[str]) -> list[Observation]:
    """一批串口行 → 观测列表。

    五官坐标那行（left eye / nose / mouth）单独出现没有意义，它只补充刚
    出现的人脸——固件总是先打框、紧接着打五官，所以把它挂到上一条人脸上。
    """
    observations: list[Observation] = []
    for line in lines:
        landmark = _LANDMARKS.search(line)
        if landmark:
            for previous in reversed(observations):
                if previous.kind in ("face", "face-id"):
                    previous.text += "，五官已定位"
                    break
            continue
        observation = parse_line(line)
        if observation is not None:
            observations.append(observation)
    return observations


def summarize(observations: list[Observation]) -> str:
    """给提示词用的一段话。没有观测就返回空字符串（调用方整段省略）。"""
    if not observations:
        return ""
    # 同类同文案只留一条：静止的人脸每帧都打一行，重复不增加信息。
    seen: set[tuple[str, str]] = set()
    lines: list[str] = []
    for observation in observations:
        key = observation.signature()
        if key in seen:
            continue
        seen.add(key)
        lines.append(f"- {observation.text}")
    return "\n".join(lines)


class SerialEye:
    """读模块的识别串口。非阻塞：固件没说话时 `read()` 立刻返回 []。

    只在 POSIX 上可用（termios 配波特率）。Windows 上构造不报错，`open()`
    抛 `XRError`，调用方如实告诉用户"这条路走不通"。
    """

    def __init__(self, path: str, baud: int = DEFAULT_BAUD, timeout: float = 0.0):
        self.path = path
        self.baud = baud
        self.timeout = timeout
        self.fd: int | None = None
        self._buffer = b""
        self.errors = 0

    @property
    def open(self) -> bool:
        return self.fd is not None

    def open_port(self) -> None:
        """打开并配置串口。重复调用是幂等的。"""
        if self.fd is not None:
            return
        if os.name != "posix":
            raise XRError(f"串口 {self.path} 只在 Linux/Termux/树莓派上可用（当前系统 {os.name}）")
        try:
            import termios
        except ImportError as exc:  # pragma: no cover - 非 POSIX 才走
            raise XRError("这个 Python 没有 termios，读不了串口") from exc

        try:
            fd = os.open(self.path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except OSError as exc:
            raise XRError(f"串口 {self.path} 打不开：{exc}") from exc
        try:
            speed = getattr(termios, f"B{self.baud}", None)
            if speed is None:
                raise XRError(f"不支持的波特率 {self.baud}")
            attrs = termios.tcgetattr(fd)
            attrs[0] = 0                       # iflag：原始输入
            attrs[1] = 0                       # oflag
            attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL   # 8N1
            attrs[3] = 0                       # lflag：非规范，读到什么是什么
            attrs[4] = speed
            attrs[5] = speed
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
        except XRError:
            os.close(fd)
            raise
        except Exception as exc:  # noqa: BLE001 - 配置失败统一翻译
            os.close(fd)
            raise XRError(f"串口 {self.path} 配置失败：{exc}") from exc
        self.fd = fd

    def read(self) -> list[Observation]:
        """读走当前可读的字节，返回新解析出的观测。没有就返回 []。"""
        if self.fd is None:
            return []
        try:
            import select
        except ImportError:  # pragma: no cover - 非 POSIX 才走
            return []

        chunks: list[bytes] = []
        while True:
            ready, _, _ = select.select([self.fd], [], [], self.timeout)
            if not ready:
                break
            try:
                chunk = os.read(self.fd, 4096)
            except (OSError, BlockingIOError):
                break
            if not chunk:
                break
            chunks.append(chunk)
            if self.timeout <= 0:
                # 非阻塞模式：把这一刻积压的读完就停，不为等下一行拖住取帧。
                ready, _, _ = select.select([self.fd], [], [], 0)
                if not ready:
                    break
        if not chunks:
            return []
        self._buffer += b"".join(chunks)
        # 固件按行打印（\r\n）。留最后一段没换行的在缓冲里，等下一次。
        *lines, self._buffer = self._buffer.split(b"\n")
        decoded = [line.decode("utf-8", errors="replace") for line in lines]
        try:
            return parse_lines(decoded)
        except Exception:  # noqa: BLE001 - 一行脏数据不该让眼睛瞎掉
            self.errors += 1
            return []

    def close(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


# --------------------------------------------------------------------------
# 腿：车体控制（TCP 2001 → UART 9600 透传）
# --------------------------------------------------------------------------


@dataclass
class CarBody:
    """智能小车底盘。地址写成 `host:port`，不填端口用 2001。

    协议是固件文档里那张表：5 字节定长帧，客户端连上 TCP 2001 之后原样
    透传到底盘串口。底盘没有"转到 N 度"，只有方向 + 时间，所以 `pulse`
    用"发方向帧 → 睡一会儿 → 发停止帧"凑出角度。
    """

    address: str
    timeout: float = 3.0
    sock: socket.socket | None = field(default=None, repr=False)

    @property
    def hostport(self) -> tuple[str, int]:
        host, _, port = self.address.partition(":")
        return host or "127.0.0.1", int(port or DEFAULT_CONTROL_PORT)

    def connect(self) -> socket.socket:
        if self.sock is not None:
            return self.sock
        host, port = self.hostport
        try:
            self.sock = socket.create_connection((host, port), timeout=self.timeout)
        except OSError as exc:
            raise XRError(f"车体 {host}:{port} 连不上：{exc}") from exc
        return self.sock

    @staticmethod
    def frame(direction: str) -> bytes:
        """`FF 00 [指令] 00 FF`。指令名不认识就当"停"——宁可不动，不乱走。"""
        code = MOVE.get(direction, MOVE["stop"])
        return FRAME_HEADER + bytes([code]) + FRAME_TAIL

    def send(self, direction: str) -> None:
        sock = self.connect()
        sock.sendall(self.frame(direction))

    def move(self, direction: str, seconds: float = 1.0) -> str:
        """走/停一个方向若干秒，然后自动停。返回给人看的一句话。"""
        if direction not in MOVE:
            return f"没有「{direction}」这个动作（可选：{'/'.join(MOVE)}）"
        if direction == "stop":
            self.send("stop")
            return "停车"
        duration = max(0.1, min(30.0, float(seconds)))
        self.send(direction)
        time.sleep(duration)
        self.send("stop")
        names = {"forward": "前进", "back": "后退", "left": "左转", "right": "右转"}
        return f"{names.get(direction, direction)} {duration:.1f}s，已停车"

    def pulse(self, angle: int) -> str:
        """把"转到 angle 度"翻成方向脉冲。0 度 = 停在原地。"""
        target = max(-90, min(90, int(angle)))
        if target == 0:
            self.send("stop")
            return "车体回正（停车）"
        # 90 度给 1 秒，线性缩放；下限 0.2 秒是底盘从收到帧到动起来的死区。
        duration = 0.2 + 0.8 * abs(target) / 90.0
        direction = "left" if target < 0 else "right"
        self.send(direction)
        time.sleep(duration)
        self.send("stop")
        side = "左" if target < 0 else "右"
        return f"车体向{side}转约 {abs(target)} 度（{duration:.1f}s 脉冲），已停车"

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


def parse_address(value: str) -> str:
    """`192.168.4.1` / `192.168.4.1:2001` / `host` → 规范的 `host:port`。"""
    value = (value or "").strip()
    if not value:
        return ""
    if "://" in value:
        parsed = urlparse(value)
        value = f"{parsed.hostname or ''}:{parsed.port or DEFAULT_CONTROL_PORT}"
    if ":" not in value:
        value = f"{value}:{DEFAULT_CONTROL_PORT}"
    return value


def summarize_observations(observations: list[Observation]) -> str:
    """`summarize` 的别名，给 device 循环用（名字里带模块语境）。"""
    return summarize(observations)
