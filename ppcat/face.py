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
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class Face:
    """What the face is doing right now. One writer (the device loop), many readers."""

    #: idle    等着，没人也没事
    #: notice  看到变化，正在看
    #: think   在想（调模型那一小会儿）
    #: talk    正在说话
    #: quiet   看过了，决定不说
    FACES = ("idle", "notice", "think", "talk", "quiet")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {
            "face": "idle",
            "text": "",
            "seen": 0,
            "spoke": 0,
            "since": 0.0,
        }

    def show(self, face: str | None = None, text: str | None = None, **counters: int) -> None:
        with self._lock:
            if face in self.FACES:
                self._state["face"] = face
            if text is not None:
                self._state["text"] = text[:200]
            for key, value in counters.items():
                if key in ("seen", "spoke"):
                    self._state[key] = int(value)
            self._state["since"] = time.time()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            data = dict(self._state)
        data["age"] = round(time.time() - data["since"], 1)
        return data


PAGE = """<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>ppcat</title>
<style>
  :root { --ink: #0b0f14; --glow: #6ee7ff; --warm: #ffd166; }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  html, body { height: 100%; background: var(--ink); overflow: hidden; }
  body {
    display: flex; flex-direction: column; align-items: center; justify-content: center;
    font-family: -apple-system, "PingFang SC", "Noto Sans CJK SC", sans-serif;
    -webkit-tap-highlight-color: transparent; transition: background .6s ease;
  }
  body.talk { background: #0d1418; }
  body.quiet { background: #0a0c10; }

  .head {
    position: relative; width: 62vmin; height: 52vmin; border-radius: 18vmin;
    background: radial-gradient(120% 120% at 50% 0%, #16313d 0%, #0e1a22 60%, #0a1218 100%);
    box-shadow: 0 0 18vmin rgba(110, 231, 255, .10), inset 0 0 6vmin rgba(110, 231, 255, .07);
    display: flex; flex-direction: column; align-items: center; justify-content: center;
    gap: 5vmin; transition: transform .4s cubic-bezier(.2, .9, .3, 1.4), box-shadow .4s ease;
  }
  body.notice .head { transform: scale(1.04); box-shadow: 0 0 26vmin rgba(110, 231, 255, .22), inset 0 0 6vmin rgba(110, 231, 255, .12); }

  .eyes { display: flex; gap: 12vmin; }
  .eye {
    width: 11vmin; height: 11vmin; border-radius: 50%;
    background: var(--glow); box-shadow: 0 0 4vmin rgba(110, 231, 255, .55);
    transition: all .28s cubic-bezier(.2, .9, .3, 1.3);
    animation: blink 5.2s infinite;
  }
  @keyframes blink {
    0%, 92%, 100% { transform: scaleY(1); }
    95% { transform: scaleY(.08); }
  }
  body.notice .eye { width: 13vmin; height: 13vmin; animation: none; }
  body.quiet .eye { height: 2.4vmin; border-radius: 2vmin; animation: none; }
  body.think .eye { animation: none; transform: translateY(-.8vmin) scale(.85); }

  .mouth {
    width: 10vmin; height: 3.2vmin; border-radius: 0 0 10vmin 10vmin;
    background: var(--glow); opacity: .75; transition: all .25s ease;
  }
  body.notice .mouth { width: 4.6vmin; height: 4.6vmin; border-radius: 50%; opacity: .9; }
  body.quiet .mouth { width: 7vmin; height: 1.1vmin; border-radius: 1vmin; opacity: .45; }
  body.talk .mouth {
    width: 7.6vmin; background: var(--warm);
    animation: talk .34s infinite alternate ease-in-out;
  }
  @keyframes talk { from { height: 1.6vmin; } to { height: 6.4vmin; } }

  .caption {
    margin-top: 7vmin; min-height: 8vmin; max-width: 84vw; padding: 0 3vw;
    color: #cfe9f2; font-size: 5.2vmin; line-height: 1.45; text-align: center;
    opacity: 0; transform: translateY(1.2vmin); transition: all .35s ease;
  }
  .caption.on { opacity: 1; transform: translateY(0); }

  .foot {
    position: fixed; bottom: 3vh; font-size: 2.8vmin; letter-spacing: .18em;
    color: #2f4a55; text-transform: uppercase;
  }
</style>
</head>
<body class="idle">
  <div class="head">
    <div class="eyes"><div class="eye"></div><div class="eye"></div></div>
    <div class="mouth"></div>
  </div>
  <div class="caption" id="cap"></div>
  <div class="foot" id="foot">ppcat</div>
<script>
  const cap = document.getElementById('cap');
  const foot = document.getElementById('foot');
  let last = '';
  const WORDS = { idle: 'standby', notice: 'looking', think: 'thinking', talk: 'speaking', quiet: 'quiet' };

  async function tick() {
    try {
      const r = await fetch('/state', { cache: 'no-store' });
      const s = await r.json();
      if (s.face !== last) {
        document.body.className = s.face;
        last = s.face;
        foot.textContent = 'ppcat · ' + (WORDS[s.face] || s.face);
      }
      if (s.text) {
        cap.textContent = s.text;
        cap.classList.add('on');
      } else {
        cap.classList.remove('on');
      }
      // 说完话 6 秒后把字幕收起来，脸回到 standby
      if (s.face === 'talk' && s.age > 6) { document.body.className = 'idle'; last = 'idle'; }
    } catch (e) {
      foot.textContent = 'ppcat · offline';
    }
    setTimeout(tick, 700);
  }
  tick();
  // 点一下屏幕全屏（安卓浏览器需要用户手势）
  document.body.addEventListener('click', () => {
    const el = document.documentElement;
    if (el.requestFullscreen) el.requestFullscreen();
  });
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
