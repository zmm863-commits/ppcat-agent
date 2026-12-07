"""一张脸：让手机屏幕成为它的表情。

`ppcat device` 干活时，屏幕上是滚动的日志——那是给修程序的人看的，不是给
跟它相处的人看的。这个模块起一个极小的 HTTP 服务，手机浏览器打开就是一张
会看人的脸：平时眨眼，注意到变化时睁大，说话时嘴动，判断没什么就眯起来。

三个决定：

1. **用浏览器，不用 App。** 写一个安卓界面要装 SDK、编 APK、还要处理权限；
   一个 HTML 页面用数据线推到手机浏览器里就能全屏，改一行 CSS 就能调表情。

2. **状态走轮询，不走 WebSocket。** 每秒问一次 `/state` 足够了，人类的眼睛
   分不出 200ms 和 1s 的差别；而 WebSocket 要在标准库里手写握手和帧解析。

3. **零依赖，纯标准库。** 和项目其它部分一致：一个线程 + http.server 就够。
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


class Face:
    """What the face is doing right now. One writer (the device loop), many readers."""

    #: idle    等着，没人也没事
    #: notice  看到变化，正在看
    #: think   在想（调模型那一小会儿）
    #: talk    正在说话
    #: quiet   看过了，决定不说
    #: happy   被摸头了
    #: surprised 被吓了一跳／看到了怪东西
    #: sad       被说难过了
    #: shy       被夸了
    #: sleepy    很久没人理
    #: wink      打招呼
    FACES = ("idle", "notice", "think", "talk", "quiet", "happy",
             "surprised", "sad", "shy", "sleepy", "wink")

    def __init__(self, settings_path: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._typed: list[str] = []
        # 最近的日志行。调试时不用再 adb 连手机、也不用截图，
        # 浏览器打开 /log 就能看它刚才在干什么。
        self._log: list[str] = []
        # 屏幕上的齿轮改的就是这个文件
        self._settings_path = settings_path
        self._state: dict[str, Any] = {
            "face": "idle",
            "text": "",
            "gaze": 0.0,
            "seen": 0,
            "spoke": 0,
            "since": 0.0,
        }

    def settings(self) -> dict:
        from . import settings as settings_module

        if self._settings_path is None:
            return dict(settings_module.DEFAULTS)
        return settings_module.load(Path(str(self._settings_path)))

    def update_settings(self, changes: dict) -> dict:
        from . import settings as settings_module

        if self._settings_path is None:
            merged = dict(settings_module.DEFAULTS)
            for key, value in changes.items():
                if key in merged:
                    merged[key] = settings_module.clamp(key, value)
            return merged
        return settings_module.save(Path(str(self._settings_path)), changes)
        self._state: dict[str, Any] = {
            "face": "idle",
            "text": "",
            "gaze": 0.0,      # -1 看左 .. 1 看右
            "seen": 0,
            "spoke": 0,
            "since": 0.0,
        }

    def show(
        self,
        face: str | None = None,
        text: str | None = None,
        gaze: float | None = None,
        **counters: int,
    ) -> None:
        with self._lock:
            if face in self.FACES:
                self._state["face"] = face
            if text is not None:
                self._state["text"] = text[:200]
            if gaze is not None:
                self._state["gaze"] = max(-1.0, min(1.0, round(float(gaze), 2)))
            for key, value in counters.items():
                if key in ("seen", "spoke"):
                    self._state[key] = int(value)
            self._state["since"] = time.time()

    def typed(self, text: str) -> None:
        """用户在对框里打了字。排队，下一轮优先处理。"""
        body = " ".join(str(text).split())[:400]
        if not body:
            return
        with self._lock:
            self._typed.append(body)

    def push_log(self, line: str) -> None:
        body = str(line).strip()
        if not body:
            return
        with self._lock:
            self._log.append(body[:400])
            if len(self._log) > 200:
                del self._log[: len(self._log) - 200]

    def log_tail(self, count: int = 60) -> str:
        with self._lock:
            return "\n".join(self._log[-count:])

    def pending(self) -> bool:
        """有没有人正在跟我说话。只看不取——用来决定要不要提前醒。"""
        with self._lock:
            return bool(self._typed)

    def take_typed(self) -> str:
        """取走一条用户输入。没有就返回空串。"""
        with self._lock:
            return self._typed.pop(0) if self._typed else ""

    def see(self, frame: Any) -> None:
        """记住最近一帧的位置，好让 /frame 把它吐出来。

        这是"它眼里的世界"：调试的时候比任何日志都直观——
        模型说"有个塑料筐"，你能自己看看那个筐长什么样。
        """
        with self._lock:
            self._state["frame"] = str(frame) if frame else ""

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            data = dict(self._state)
        data["age"] = round(time.time() - data["since"], 1)
        return data


def image_decoder() -> str:
    """找一个能解码图片的可执行文件，找不到就返回空串。

    两个坑：
    - Windows 自带 `convert.exe`，那是磁盘格式转换工具，不是 ImageMagick；
      拿它去解码图片会直接失败（exit 4）。
    - ImageMagick 7 把命令改成了 `magick`，`convert` 只是兼容别名。

    所以 `convert` 要验一下它认不认 `-version`，Windows 上干脆跳过。
    """
    for name in ("ffmpeg", "magick", "convert"):
        path = shutil.which(name)
        if not path:
            continue
        if name == "convert" and sys.platform.startswith("win"):
            continue
        return path
    return ""


def _gray16(path: Path, decoder: str = "ffmpeg") -> bytes | None:
    """一帧压成 16x16 灰度，256 字节。没有图像库也能看画面。

    两条路：ffmpeg（手机/Termux 上有，也是 pkg install 的那个）和
    ImageMagick 的 convert（很多桌面上反而先有它）。都没有就返回 None，
    眼睛不动——退化成"没有视线"比报错好。
    """
    name = Path(decoder).name.lower()
    if "convert" in name or "magick" in name:
        command = [decoder, str(path), "-resize", "16x16!", "-colorspace", "Gray",
                   "-depth", "8", "gray:-"]
        expected = 256
    else:
        command = [decoder, "-v", "error", "-i", str(path), "-vf", "scale=16:16",
                   "-f", "rawvideo", "-pix_fmt", "gray", "-"]
        expected = 256
    try:
        done = subprocess.run(command, capture_output=True, timeout=8)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if len(done.stdout) == expected else None


def gaze_from_frames(previous: Path | None, current: Path, decoder: str = "ffmpeg") -> float | None:
    """画面上"有动静的地方"偏左还是偏右，-1..1。

    这不是人脸检测——没有图像库，也不该为了一个眼神引进一个。
    用的是前后两帧的灰度差异：人在哪边动，重心就落在哪边。静止的时候
    退回亮度重心，那只是个粗略的"画面哪半边有东西"。

    看不出来的时候返回 None，调用方就别改眼睛的位置——乱动比不动更像坏了。
    """
    now = _gray16(current, decoder)
    if now is None:
        return None
    before = _gray16(previous, decoder) if previous is not None else None

    if before is not None and len(before) == len(now):
        weights = [abs(a - b) for a, b in zip(before, now)]
        if sum(weights) < 600:      # 几乎没动，位置没意义
            weights = list(now)
    else:
        weights = list(now)

    total = sum(weights)
    if total <= 0:
        return None
    columns = [0] * 16
    for index, weight in enumerate(weights):
        columns[index % 16] += weight
    column_total = sum(columns)
    if column_total <= 0:
        return None
    center = sum(x * weight for x, weight in enumerate(columns)) / column_total
    return round((center / 15.0 - 0.5) * 2, 2)


PAGE = """<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>ppcat</title>
<style>
  :root { --ink: #0b0f14; --glow: #6ee7ff; --warm: #ffd166; --gaze: 0; }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  html, body { height: 100%; background: var(--ink); overflow: hidden; }
  body {
    display: flex; flex-direction: column; align-items: center; justify-content: center;
    font-family: -apple-system, "PingFang SC", "Noto Sans CJK SC", sans-serif;
    -webkit-tap-highlight-color: transparent; transition: background .6s ease;
  }
  body.talk { background: #0d1418; }
  body.quiet { background: #0a0c10; }
  body.happy { background: #14101a; }

  .head {
    position: relative; width: 62vmin; height: 52vmin; border-radius: 18vmin;
    background: radial-gradient(120% 120% at 50% 0%, #16313d 0%, #0e1a22 60%, #0a1218 100%);
    box-shadow: 0 0 18vmin rgba(110, 231, 255, .10), inset 0 0 6vmin rgba(110, 231, 255, .07);
    display: flex; flex-direction: column; align-items: center; justify-content: center;
    gap: 5vmin; transition: transform .4s cubic-bezier(.2,.9,.3,1.4), box-shadow .4s ease;
  }
  body.notice .head, body.think .head {
    transform: scale(1.04);
    box-shadow: 0 0 26vmin rgba(110,231,255,.22), inset 0 0 6vmin rgba(110,231,255,.12);
  }
  body.happy .head {
    box-shadow: 0 0 30vmin rgba(255,209,102,.25), inset 0 0 6vmin rgba(255,209,102,.12);
    transform: scale(1.03) rotate(-1.2deg);
  }

  .eyes { display: flex; gap: 12vmin; }
  .eye {
    position: relative; width: 11vmin; height: 11vmin; border-radius: 50%;
    background: var(--glow); box-shadow: 0 0 4vmin rgba(110,231,255,.55);
    transition: transform .55s cubic-bezier(.2,.9,.3,1.2), width .28s ease, height .28s ease,
                border-radius .28s ease, background .28s ease;
    transform: translateX(calc(var(--gaze) * 4.2vmin));
    animation: blink 5.2s infinite;
  }
  .eye::after {
    content: ''; position: absolute; width: 2.6vmin; height: 2.6vmin; border-radius: 50%;
    background: rgba(255,255,255,.85); left: 20%; top: 18%; transition: opacity .3s;
  }
  @keyframes blink {
    0%, 92%, 100% { transform: translateX(calc(var(--gaze) * 4.2vmin)) scaleY(1); }
    95% { transform: translateX(calc(var(--gaze) * 4.2vmin)) scaleY(.08); }
  }
  body.notice .eye { width: 13vmin; height: 13vmin; animation: none; }
  body.quiet .eye { height: 2.4vmin; border-radius: 2vmin; animation: none; }
  body.quiet .eye::after { opacity: 0; }
  /* 思考：眼睛压成半闭、视线往上飘，头上冒三个点 */
  body.think .eye {
    height: 3.4vmin; width: 9.6vmin; border-radius: 5vmin 5vmin 1.6vmin 1.6vmin;
    animation: none;
    transform: translateX(calc(var(--gaze) * 4.2vmin + 1.2vmin)) translateY(-1.2vmin);
  }
  body.think .eye::after { opacity: 0; }
  body.think .mouth { width: 3.2vmin; height: 1.1vmin; border-radius: 3vmin; opacity: .5; }
  body.think .head { transform: scale(.98) rotate(-1.5deg); }
  .dots { display: none; position: absolute; top: 7vmin; right: 9vmin; gap: 1.4vmin; }
  body.think .dots { display: flex; }
  .dots i {
    width: 1.8vmin; height: 1.8vmin; border-radius: 50%; background: var(--glow);
    animation: dotpulse 1.4s infinite ease-in-out;
  }
  .dots i:nth-child(2) { animation-delay: .22s; }
  .dots i:nth-child(3) { animation-delay: .44s; }
  @keyframes dotpulse {
    0%, 100% { opacity: .25; transform: translateY(0); }
    50% { opacity: 1; transform: translateY(-1.2vmin); }
  }
  body.happy .eye {
    height: 4.6vmin; border-radius: 3vmin 3vmin 4vmin 4vmin; animation: none;
    background: var(--warm); box-shadow: 0 0 4.5vmin rgba(255,209,102,.7);
    transform: translateX(calc(var(--gaze) * 4.2vmin)) rotate(-4deg);
  }
  body.happy .eyes .eye:last-child {
    transform: translateX(calc(var(--gaze) * 4.2vmin)) rotate(4deg);
  }
  body.happy .eye::after { opacity: 0; }

  /* ── 多出来的五张脸 ──────────────────────────────────────── */

  /* 惊讶：眼睛变圆变大，嘴缩成一个小圆 */
  body.surprised .eye {
    width: 14vmin; height: 14vmin; border-radius: 50%; animation: none;
    background: #d9a8ff; box-shadow: 0 0 5vmin rgba(190,120,255,.8);
  }
  body.surprised .eye::after { opacity: .9; }
  body.surprised .mouth { width: 4.6vmin; height: 4.6vmin; border-radius: 50%; }
  body.surprised .head {
    box-shadow: 0 0 30vmin rgba(190,120,255,.22), inset 0 0 6vmin rgba(190,120,255,.12);
    transform: scale(1.05);
  }

  /* 难过：眼睛压扁下垂，嘴向下弯 */
  /* 难过：眼睛压扁、下垂，嘴向下弯。
     用 transform 缩放而不是改 width/height——后者在这里不知被谁盖住了，
     同一块里 background 生效、尺寸却不生效，改成 scaleY 就稳。 */
  body.sad .eye {
    transform: translateX(calc(var(--gaze) * 4.2vmin)) translateY(.9vmin) scaleY(.18);
    border-radius: 6vmin; animation: none;
    background: #6fa8c8; box-shadow: 0 0 3vmin rgba(90,150,190,.6);
  }
  body.sad .eye::after { opacity: 0; }
  body.sad .mouth { width: 4.6vmin; height: 2.2vmin; border-radius: 4vmin 4vmin 0 0; }
  body.sad .head { transform: scale(.97) translateY(1vmin); }

  /* 害羞：眼睛眯成月牙，粉色 */
  body.shy .eye {
    width: 5.6vmin; height: 1.5vmin; border-radius: 3vmin 3vmin 0 0; animation: none;
    background: #ff9ec4; box-shadow: 0 0 3.6vmin rgba(255,140,180,.75);
  }
  body.shy .eye::after { opacity: 0; }
  body.shy .mouth { width: 3.6vmin; height: 1.7vmin; border-radius: 0 0 3vmin 3vmin; }
  body.shy .head {
    box-shadow: 0 0 26vmin rgba(255,150,180,.2), inset 0 0 6vmin rgba(255,150,180,.1);
    transform: scale(1.02) rotate(-2deg);
  }

  /* 困：眼睛细成一条线，头往下沉 */
  body.sleepy .eye {
    width: 5.8vmin; height: 1vmin; border-radius: 2vmin; animation: none;
    background: #4a7a90; box-shadow: 0 0 2vmin rgba(70,120,140,.5);
  }
  body.sleepy .eye::after { opacity: 0; }
  body.sleepy .mouth { width: 2.8vmin; height: 1.2vmin; }
  body.sleepy .head { transform: scale(.96) translateY(1.6vmin) rotate(-1deg); }

  /* 眨眼打招呼：闭一只 */
  body.wink .eye:first-child {
    height: 1.1vmin; width: 5.6vmin; border-radius: 2vmin; animation: none;
  }
  body.wink .eye:first-child::after { opacity: 0; }
  body.wink .mouth { width: 8vmin; height: 4vmin; border-radius: 0 0 8vmin 8vmin; }

  .mouth {
    width: 10vmin; height: 3.2vmin; border-radius: 0 0 10vmin 10vmin;
    background: var(--glow); opacity: .75; transition: all .25s ease;
  }
  body.notice .mouth, body.think .mouth {
    width: 4.6vmin; height: 4.6vmin; border-radius: 50%; opacity: .9;
  }
  body.quiet .mouth { width: 7vmin; height: 1.1vmin; border-radius: 1vmin; opacity: .45; }
  body.happy .mouth {
    width: 12vmin; height: 5.4vmin; border-radius: 0 0 12vmin 12vmin;
    background: var(--warm); opacity: .95;
  }
  body.talk .mouth {
    width: 7.6vmin; background: var(--warm);
    animation: talk .18s infinite alternate ease-in-out;
  }
  @keyframes talk { from { height: 1.6vmin; } to { height: 6.4vmin; } }

  .caption {
    margin-top: 7vmin; min-height: 8vmin; max-width: 84vw; padding: 0 3vw;
    color: #cfe9f2; font-size: 5.2vmin; line-height: 1.45; text-align: center;
    opacity: 0; transform: translateY(1.2vmin); transition: all .35s ease;
  }
  .caption.on { opacity: 1; transform: translateY(0); }
  body.happy .caption { color: #ffd9a0; }

  .foot {
    position: fixed; bottom: 1.4vh; font-size: 2.6vmin; letter-spacing: .18em;
    color: #2f4a55; text-transform: uppercase;
  }
  #gear {
    position: fixed; top: 2vh; right: 3vw; width: 9vmin; height: 9vmin;
    border-radius: 50%; border: 1px solid rgba(110,231,255,.28);
    background: rgba(14,26,34,.8); color: #7fd4e8; font-size: 4.4vmin;
    line-height: 1; z-index: 5;
  }
  .panel {
    position: fixed; inset: 0; background: rgba(6,10,14,.975); z-index: 10;
    display: none; flex-direction: column; justify-content: center; gap: 4vmin;
    padding: 6vh 7vw; color: #cfe9f2; font-size: 4.2vmin;
  }
  .panel.on { display: flex; }
  body.panel-open .say { display: none; }
  .ptitle { font-size: 5.4vmin; color: #dff4ff; margin-bottom: 1vmin; letter-spacing: .1em; }
  .row { display: flex; flex-direction: column; gap: 1.6vmin; }
  .row label { color: #8fb6c4; font-size: 3.6vmin; }
  .row input[type=range] { width: 100%; accent-color: var(--glow); }
  .hint { font-size: 3vmin; color: #4a6b78; line-height: 1.5; }
  .row .txt {
    width: 100%; padding: 2.2vmin 3vmin; border-radius: 4vmin; font-size: 3.8vmin;
    border: 1px solid rgba(110,231,255,.3); background: rgba(14,26,34,.85); color: #dff4ff;
  }
  .row .val { color: var(--glow); font-size: 3.4vmin; }
  .seg { display: flex; gap: 2vmin; }
  .seg button {
    flex: 1; padding: 2.4vmin 0; border-radius: 10vmin; font-size: 3.8vmin;
    border: 1px solid rgba(110,231,255,.3); background: transparent; color: #8fb6c4;
  }
  .seg button.on { background: var(--glow); color: #06222b; border-color: var(--glow); }
  .panel .close {
    margin-top: 2vmin; padding: 3vmin; border-radius: 12vmin; border: none;
    background: var(--glow); color: #06222b; font-size: 4.2vmin; font-weight: 600;
  }
  .say {
    position: fixed; left: 0; right: 0; bottom: 6vh; display: flex; gap: 2vmin;
    padding: 0 4vw; transition: opacity .4s ease;
  }
  .say input {
    flex: 1; min-width: 0; padding: 2.4vmin 3vmin; border-radius: 14vmin;
    border: 1px solid rgba(110,231,255,.35); background: rgba(14,26,34,.85);
    color: #dff4ff; font-size: 4.2vmin; outline: none;
  }
  .say input::placeholder { color: #4a6b78; }
  .say button {
    padding: 0 5vmin; border-radius: 14vmin; border: none; font-size: 4.2vmin;
    background: var(--glow); color: #06222b; font-weight: 600;
  }
  #mic {
    padding: 0 3.4vmin; background: rgba(14,26,34,.85);
    border: 1px solid rgba(110,231,255,.35); color: #dff4ff; font-size: 5vmin;
  }
  #mic.listening { background: var(--warm); color: #2a1c00; }
  body.happy .say input, body.happy .say button { opacity: .35; }
</style>
</head>
<body class="idle">
  <div class="head">
    <div class="eyes"><div class="eye"></div><div class="eye"></div></div>
    <div class="mouth" id="mouth"></div>
    <div class="dots"><i></i><i></i><i></i></div>
  </div>
  <div class="caption" id="cap"></div>
  <button id="gear" title="设置">⚙</button>
  <div class="panel" id="panel">
    <div class="ptitle">设置</div>
    <div class="row">
      <label>音高 <span class="val" id="pitchv">1.50</span></label>
      <input id="pitch" type="range" min="0.8" max="2" step="0.05" value="1.5">
    </div>
    <div class="row">
      <label>语速 <span class="val" id="ratev">0.95</span></label>
      <input id="rate" type="range" min="0.6" max="1.4" step="0.05" value="0.95">
    </div>
    <div class="row">
      <label>叫它什么（听到就会应答，逗号分隔）</label>
      <input id="wake" type="text" class="txt" placeholder="泡泡猫,泡泡毛,猫猫">
      <div class="hint" id="wakehint"></div>
    </div>
    <div class="row">
      <label>话多话少</label>
      <div class="seg">
        <button data-chatty="0">克制</button>
        <button data-chatty="1">正常</button>
        <button data-chatty="2">话痨</button>
      </div>
    </div>
    <button class="close" id="closepanel">好了</button>
  </div>
  <div class="say">
    <button id="mic" title="按住说话" style="display:none">🎤</button>
    <input id="sayin" type="text" placeholder="跟它说句话…" autocomplete="off">
    <button id="saygo">说</button>
  </div>
  <div class="foot" id="foot">泡泡猫</div>
<script>
  const cap = document.getElementById('cap');
  const foot = document.getElementById('foot');
  const mouth = document.getElementById('mouth');
  const MOODS = {
    surprised: '咦？！',
    sad: '唔…',
    shy: '诶嘿',
    sleepy: '困…',
    wink: '嗨',
  };
  const WORDS = { idle:'standby', notice:'looking', think:'thinking', talk:'speaking', quiet:'quiet', happy:'happy' };
  let last = '';
  let petUntil = 0;

  function syncMouth(text) {
    if (!text) { mouth.style.animationDuration = ''; return; }
    const syllables = Math.max(3, Math.min(30, text.length));
    const each = Math.max(90, Math.min(240, 1800 / syllables));
    mouth.style.animationDuration = each + 'ms';
  }

  // 情绪表情是短暂的：显示几秒就自己回到常态，免得一直挂着"难过"的脸
  const FLEETING = { surprised: 2600, sad: 4200, shy: 3400, sleepy: 5200, wink: 1800 };

  function paint(face, text) {
    if (face !== last) {
      document.body.className = face;
      last = face;
      foot.textContent = '泡泡猫 · ' + (MOODS[face] || WORDS[face] || face);
      if (FLEETING[face]) {
        const was = face;
        clearTimeout(paint._timer);
        paint._timer = setTimeout(() => {
          if (last === was && Date.now() >= petUntil) paint('idle', '');
        }, FLEETING[face]);
      }
    }
    if (text) { cap.textContent = text; cap.classList.add('on'); }
    else { cap.classList.remove('on'); }
  }

  async function tick() {
    if (Date.now() < petUntil) { setTimeout(tick, 200); return; }
    try {
      const res = await fetch('/state', { cache: 'no-store' });
      const st = await res.json();
      document.documentElement.style.setProperty('--gaze', st.gaze || 0);
      paint(st.face, st.text);
      if (st.face === 'talk') syncMouth(st.text);
      if (st.face === 'talk' && st.age > 6) paint('idle', '');
    } catch (e) {
      foot.textContent = '泡泡猫 · 断开了';
    }
    setTimeout(tick, 600);
  }

  async function send() {
    const input = document.getElementById('sayin');
    const text = input.value.trim();
    if (!text) return;
    input.value = '';
    paint('notice', text);
    try {
      await fetch('/say', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text }),
      });
    } catch (e) { foot.textContent = '泡泡猫 · 断开了'; }
  }
  document.getElementById('saygo').addEventListener('click', (event) => {
    event.stopPropagation();
    send();
  });
  document.getElementById('sayin').addEventListener('keydown', (event) => {
    if (event.key === 'Enter') { event.stopPropagation(); send(); }
    event.stopPropagation();
  });
  document.getElementById('sayin').addEventListener('click', (event) => event.stopPropagation());

  // 语音输入：用浏览器自带的识别（Web Speech API），不花钱、不要 key。
  //
  // 设计要点：点一次之后**一直听**，不是"点一次识别一句"。
  // 浏览器出于安全必须由用户手势启动第一次，但启动之后可以 continuous
  // 一直收音，断了自动重启——之后人说话就会被识别，不用再碰屏幕。
  // 不支持就把按钮藏起来，打字永远是保底。
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  const mic = document.getElementById('mic');
  let listening = false;
  let recognizer = null;
  let restartAt = 0;

  // ── 唤醒词 ────────────────────────────────────────────────
  // 一直听，但只有叫了名字才应答。否则屋子里的每句话它都要接一句。
  // 服务端会覆盖；这里放一份同样的默认，页面刚打开还没拿到设置时也能用
  let wakeWords = ['泡泡猫', '泡泡毛', '泡泡喵', '泡泡帽', '泡泡矛', '泡泡茅',
                   '跑跑猫', '抱抱猫', '胖胖猫', '泡泡猫猫', '猫猫'];
  let awakeFor = 60;
  let awakeUntil = 0;

  function stripPunct(text) {
    return String(text || '').replace(/[\s，。、！？,.!?~～「」“”"']/g, '');
  }

  function matchWake(text) {
    const bare = stripPunct(text);
    let best = null;
    for (const word of wakeWords) {
      const key = stripPunct(word);
      if (!key) continue;
      const at = bare.indexOf(key);
      if (at < 0) continue;
      // 名字后面剩下的才是真正要它做的事；取最长的那个匹配，剩下的才干净
      const rest = bare.slice(at + key.length);
      if (best === null || key.length > best.keyLength) {
        best = { rest: rest, keyLength: key.length };
      }
    }
    return best ? best.rest : null;
  }

  async function sendText(text) {
    const body = String(text || '').trim();
    if (!body) return;
    paint('notice', body);
    try {
      await fetch('/say', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: body }),
      });
    } catch (e) { foot.textContent = '泡泡猫 · 断开了'; }
  }

  function startListening() {
    if (!SR || listening) return;
    listening = true;
    mic.classList.add('listening');
    paint('notice', '（在听，直接说）');

    recognizer = new SR();
    recognizer.lang = 'zh-CN';
    recognizer.continuous = true;
    // 边说边显示：不等整句识别完，人一开口字幕就动起来
    recognizer.interimResults = true;
    recognizer.maxAlternatives = 1;
    recognizer.onresult = (event) => {
      for (let i = event.resultIndex; i < event.results.length; i += 1) {
        const piece = String(event.results[i][0].transcript || '').trim();
        if (!piece) continue;
        if (!event.results[i].isFinal) {
          // 还没说完：先把听到的显示出来，别让人对着黑屏猜
          paint('notice', '我在听：' + piece);
          continue;
        }
        const said = piece;
        const rest = matchWake(said);
        if (rest !== null) {
          // 叫了名字：这一刻起进入对话，之后的话都会送进去
          awakeUntil = Date.now() + awakeFor * 1000;
          foot.textContent = '泡泡猫 · 我在听';
          sendText(rest ? rest : '（叫了你一声）');
          continue;
        }
        if (Date.now() < awakeUntil) {
          // 刚被叫过，这句是接着说的
          awakeUntil = Date.now() + awakeFor * 1000;
          sendText(said);
        }
        // 没叫名字、也不在唤醒期：忽略。屋里的话不该被它每条都接。
      }
    };
    recognizer.onerror = (event) => {
      const why = event.error || 'error';
      // no-speech 是正常的（一直没人说话），不理它，继续听
      if (why === 'no-speech' || why === 'aborted') return;
      foot.textContent = '泡泡猫 · 没听清（' + why + '）';
    };
    recognizer.onend = () => {
      if (!listening) return;
      // 浏览器会自己停（静音超时/切后台），停完隔一会儿再开
      const wait = Math.max(300, restartAt - Date.now());
      restartAt = Date.now() + 1200;
      setTimeout(() => {
        if (!listening) return;
        try { recognizer.start(); } catch (e) { /* 已经在跑 */ }
      }, wait);
    };
    try { recognizer.start(); } catch (e) { listening = false; mic.classList.remove('listening'); }
  }

  function stopListening() {
    listening = false;
    mic.classList.remove('listening');
    if (recognizer) { try { recognizer.stop(); } catch (e) { /* 已经停了 */ } }
    paint('idle', '');
  }

  if (SR) {
    mic.style.display = 'block';
    mic.title = '点一下开始一直听（再点停止）';
    mic.addEventListener('click', (event) => {
      event.stopPropagation();
      if (listening) stopListening(); else startListening();
    });
  }

  // 点空白处 = 摸头 + 全屏；点到输入框这些就不算
  // ── 设置面板 ──────────────────────────────────────────────
  const panel = document.getElementById('panel');
  const pitch = document.getElementById('pitch');
  const rate = document.getElementById('rate');
  let chatty = 1;

  function paintSettings(st) {
    if (!st) return;
    if (st.wake_words) {
      wakeWords = String(st.wake_words).split(/[,，]/).map((w) => w.trim()).filter(Boolean);
    }
    if (st.awake_for) awakeFor = Number(st.awake_for);
    if (st.wake_words !== undefined) {
      document.getElementById('wake').value = st.wake_words;
      const list = String(st.wake_words).split(/[,，]/).filter(Boolean);
      document.getElementById('wakehint').textContent =
        '现在会应这 ' + list.length + ' 种叫法。识别不准时，把它听成的那个词加进来。';
    }
    if (st.pitch !== undefined) { pitch.value = st.pitch; document.getElementById('pitchv').textContent = Number(st.pitch).toFixed(2); }
    if (st.rate !== undefined) { rate.value = st.rate; document.getElementById('ratev').textContent = Number(st.rate).toFixed(2); }
    if (st.chatty !== undefined) {
      chatty = Number(st.chatty);
      document.querySelectorAll('.seg button').forEach((b) => {
        b.classList.toggle('on', Number(b.dataset.chatty) === chatty);
      });
    }
  }

  async function loadSettings() {
    try {
      const res = await fetch('/settings', { cache: 'no-store' });
      paintSettings(await res.json());
    } catch (e) { /* 读不到就用默认值 */ }
  }

  async function saveSettings(changes) {
    try {
      const res = await fetch('/settings', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(changes),
      });
      paintSettings(await res.json());
    } catch (e) { foot.textContent = '泡泡猫 · 没保存上'; }
  }

  document.getElementById('gear').addEventListener('click', (event) => {
    event.stopPropagation();
    panel.classList.add('on');
    document.body.classList.add('panel-open');
    loadSettings();
  });
  document.getElementById('closepanel').addEventListener('click', (event) => {
    event.stopPropagation();
    panel.classList.remove('on');
    document.body.classList.remove('panel-open');
    petUntil = Date.now() + 300;
  });
  panel.addEventListener('click', (event) => event.stopPropagation());
  pitch.addEventListener('input', () => {
    document.getElementById('pitchv').textContent = Number(pitch.value).toFixed(2);
  });
  pitch.addEventListener('change', () => saveSettings({ pitch: Number(pitch.value) }));
  rate.addEventListener('input', () => {
    document.getElementById('ratev').textContent = Number(rate.value).toFixed(2);
  });
  rate.addEventListener('change', () => saveSettings({ rate: Number(rate.value) }));
  const wakeInput = document.getElementById('wake');
  wakeInput.addEventListener('change', () => saveSettings({ wake_words: wakeInput.value }));
  wakeInput.addEventListener('click', (event) => event.stopPropagation());
  document.querySelectorAll('.seg button').forEach((button) => {
    button.addEventListener('click', (event) => {
      event.stopPropagation();
      saveSettings({ chatty: Number(button.dataset.chatty) });
    });
  });

  document.body.addEventListener('click', (event) => {
    if (event.target.closest('.say')) return;
    if (event.target.closest('.panel')) return;
    if (panel.classList.contains('on')) return;
    // 第一次点屏幕（通常是为了全屏）就顺手开始听，之后不用再碰麦克风
    if (SR && !listening) startListening();
    petUntil = Date.now() + 2500;
    paint('happy', '（蹭了一下）');
    const el = document.documentElement;
    if (el.requestFullscreen && !document.fullscreenElement) el.requestFullscreen().catch(() => {});
  });

  tick();

  // 直接打开设置：/  ?settings=1
  if (new URLSearchParams(location.search).has('settings')) {
    panel.classList.add('on');
    document.body.classList.add('panel-open');
    loadSettings();
  }
</script>
</body>
</html>
"""


class _Handler(BaseHTTPRequestHandler):
    face: Face  # set by the factory below

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        if self.path.split("?")[0] == "/state":
            body = json.dumps(self.face.snapshot(), ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?")[0] == "/log":
            body = self.face.log_tail(80).encode("utf-8", "replace")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?")[0] == "/settings":
            body = json.dumps(self.face.settings(), ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?")[0] == "/frame":
            frame = str(self.face.snapshot().get("frame") or "")
            try:
                data = Path(frame).read_bytes() if frame else b""
            except OSError:
                data = b""
            if not data:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path.split("?")[0] in ("/", "/index.html"):
            body = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        path = self.path.split("?")[0]
        if path == "/settings":
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(min(length, 4096)) if length else b""
            try:
                changes = json.loads(raw.decode("utf-8", "replace") or "{}")
            except ValueError:
                changes = {}
            body = json.dumps(
                self.face.update_settings(changes if isinstance(changes, dict) else {}),
                ensure_ascii=False,
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path != "/say":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(min(length, 4096)) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8", "replace") or "{}")
            text = str(payload.get("text") or "")
        except (ValueError, AttributeError):
            text = ""
        self.face.typed(text)
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:  # keep the terminal readable
        return


def serve(face: Face, port: int = 8790, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    """Start the face server in a background thread and return the server.

    Caller owns shutdown; `ppcat device` keeps it for the life of the process.
    """
    handler = type("FaceHandler", (_Handler,), {"face": face})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, name="ppcat-face", daemon=True)
    thread.start()
    return server
