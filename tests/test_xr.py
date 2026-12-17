"""XR-ESP32S3 视觉模块这条链路的测试：眼睛、判断、腿。

三个判断标准，对应三个决定：

1. 抓帧不靠真硬件——本地起一个 HTTP 服务冒充模块，MJPEG 流和单帧接口
   都要能切出 JPEG；连不上要报人话，不许崩。
2. 串口解析用厂商文档里的真实输出做样本——解析器错了，机器人就会把
   "读到二维码"说成"看到一个人"。
3. 车体协议是字节级契约（FF 00 指令 00 FF）——底盘固件按字节认命令，
   差一个字节就是"它听不懂还乱走"。
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from ppcat import xr

JPEG = b"\xff\xd8" + b"ppcat-fake-jpeg-payload" + b"\xff\xd9"


def _tmpdir() -> Path:
    return Path(tempfile.mkdtemp(prefix="ppcat-test-"))


class _Quiet(BaseHTTPRequestHandler):
    def log_message(self, *args):  # noqa: D102 - 测试不刷屏
        pass


class _CaptureHandler(_Quiet):
    """/capture：单帧 JPEG（固件出厂那套）。"""

    def do_GET(self) -> None:  # noqa: N802 - http.server 的命名
        if self.path.rstrip("/").endswith("/capture"):
            body = JPEG
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass
        else:
            self.send_response(404)
            self.end_headers()


class _StreamHandler(_Quiet):
    """:81/stream：MJPEG 多部分流（Web 图传那套）。"""

    def do_GET(self) -> None:  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.end_headers()
        try:
            for _ in range(3):
                self.wfile.write(
                    b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + JPEG + b"\r\n"
                )
        except OSError:
            pass                        # 客户端拿到第一帧就走了，正常


class _HtmlHandler(_Quiet):
    """连上了、但返回的不是图（比如热点门户页）。"""

    def do_GET(self) -> None:  # noqa: N802
        body = b"<html>captive portal</html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass


class _Server:
    """起一个临时 HTTP 服务，退出时一定关掉。"""

    def __init__(self, handler):
        self.server = HTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class TestFetchFrame(unittest.TestCase):
    """眼睛：从模块抠一帧。"""

    def test_single_frame_endpoint_returns_the_jpeg(self) -> None:
        server = _Server(_CaptureHandler)
        self.addCleanup(server.close)
        body = xr.fetch_frame(f"{server.url}/capture")
        self.assertEqual(body, JPEG)

    def test_stream_endpoint_is_cut_at_the_jpeg_boundaries(self) -> None:
        server = _Server(_StreamHandler)
        self.addCleanup(server.close)
        body = xr.fetch_frame(f"{server.url}/stream", timeout=3.0)
        self.assertEqual(body, JPEG, "MJPEG 流要按 SOI/EOI 切，不能整段读")
        self.assertTrue(body.startswith(b"\xff\xd8") and body.endswith(b"\xff\xd9"))

    def test_a_html_response_is_reported_not_crashed(self) -> None:
        server = _Server(_HtmlHandler)
        self.addCleanup(server.close)
        with self.assertRaises(xr.XRError) as caught:
            xr.fetch_frame(server.url)
        self.assertIn("不是 JPEG", str(caught.exception))

    def test_a_dead_module_says_what_is_wrong(self) -> None:
        # 关掉的服务 = 热点掉了/模块没上电
        server = _Server(_CaptureHandler)
        url = server.url
        server.close()
        with self.assertRaises(xr.XRError) as caught:
            xr.fetch_frame(url, timeout=1.0)
        self.assertIn("连不上", str(caught.exception))

    def test_probe_prefers_the_single_frame_endpoint(self) -> None:
        server = _Server(_CaptureHandler)
        self.addCleanup(server.close)
        found = xr.probe(server.url)
        self.assertTrue(found.endswith("/capture"), found)

    def test_probe_fails_when_nothing_answers(self) -> None:
        server = _Server(_CaptureHandler)
        url = server.url
        server.close()
        with self.assertRaises(xr.XRError) as caught:
            xr.probe(url, timeout=0.5)
        self.assertIn("没探到", str(caught.exception))

    def test_a_bare_host_gets_http_added(self) -> None:
        """用户写 192.168.4.1 而不是 http://192.168.4.1 也该能连。"""
        server = _Server(_CaptureHandler)
        self.addCleanup(server.close)
        host_port = server.url.removeprefix("http://")
        body = xr.fetch_frame(f"{host_port}/capture")
        self.assertEqual(body, JPEG)


class TestObservationParsing(unittest.TestCase):
    """判断：固件串口输出 → 结构化观测。样本取自厂商课程文档。"""

    def test_face_box_becomes_a_gaze_direction(self) -> None:
        observation = xr.parse_line(
            "I (28691) detection_result: [ 0]: ( 94, 34, 230, 204)"
        )
        self.assertIsNotNone(observation)
        assert observation is not None
        self.assertEqual(observation.kind, "face")
        # 框中心 x = 162，画面宽 320 → 中心 160 → 几乎正中略偏右
        self.assertAlmostEqual(observation.gaze or 0.0, 0.01, places=2)
        self.assertEqual(observation.box, (94, 34, 230, 204))

    def test_a_face_on_the_left_looks_left(self) -> None:
        observation = xr.parse_line(
            "I (100) detection_result: [ 0]: ( 0, 30, 60, 200)"
        )
        assert observation is not None
        self.assertLess(observation.gaze or 0.0, -0.5)

    def test_landmarks_attach_to_the_face_that_came_before(self) -> None:
        observations = xr.parse_lines([
            "I (28691) detection_result: [ 0]: ( 94, 34, 230, 204)",
            "I (28691) detection_result:       left eye: (133, 86), right eye: (196, 94), "
            "nose: (162, 117), mouth left: (133, 155), mouth right: (180, 163)",
        ])
        self.assertEqual(len(observations), 1, "五官行不该单独成一条观测")
        self.assertIn("五官已定位", observations[0].text)

    def test_recognition_result_carries_the_name(self) -> None:
        observation = xr.parse_line(
            "[recognition result] id: 1, name: face1, similarity: 0.890897"
        )
        assert observation is not None
        self.assertEqual(observation.kind, "face-id")
        self.assertIn("face1", observation.text)
        self.assertIn("0.89", observation.text)

    def test_cat_face_is_its_own_kind(self) -> None:
        observation = xr.parse_line("[0] score: 1.967773, box: [19, -7, 229, 204]")
        assert observation is not None
        self.assertEqual(observation.kind, "cat")
        self.assertIn("猫脸", observation.text)

    def test_colour_recognition_is_translated_to_a_human_name(self) -> None:
        observation = xr.parse_line(
            "COLOR_RED 中心点: (101, 89), 宽度: 145, 高度: 149"
        )
        assert observation is not None
        self.assertEqual(observation.kind, "color")
        self.assertIn("红色", observation.text)

    def test_qrcode_content_is_kept_verbatim(self) -> None:
        observation = xr.parse_line("num_codes: 1 QR code: xiaorgeek")
        assert observation is not None
        self.assertEqual(observation.kind, "qr")
        self.assertIn("xiaorgeek", observation.text)

    def test_no_qrcode_means_no_observation(self) -> None:
        self.assertIsNone(xr.parse_line("num_codes: 0 "))

    def test_line_following_reports_the_deviation(self) -> None:
        observation = xr.parse_line("计算线中心偏差: x1=120, x2=135, 偏差=-32.50")
        assert observation is not None
        self.assertEqual(observation.kind, "line")
        self.assertIn("偏左", observation.text)

    def test_firmware_noise_is_not_an_observation(self) -> None:
        for line in (
            "",
            "I (674) main: Initializing SD card",
            "I (784) main: Filesystem mounted",
            "I (924) main: Read from file: '你好hello先生 SD64G!'",
        ):
            self.assertIsNone(xr.parse_line(line), line)

    def test_summarize_deduplicates_the_same_sighting(self) -> None:
        # 静止的人脸每帧打一行一模一样的输出，提示词里留一条就够
        line = "I (1) detection_result: [ 0]: ( 94, 34, 230, 204)"
        text = xr.summarize(xr.parse_lines([line, line, line]))
        self.assertEqual(text.count("检测到人脸"), 1)


class TestSerialEye(unittest.TestCase):
    """串口：非阻塞、按行、坏了不崩。"""

    def test_reading_before_opening_returns_nothing(self) -> None:
        eye = xr.SerialEye("/dev/ttyFAKE")
        self.assertEqual(eye.read(), [])

    def test_opening_a_missing_port_is_a_report(self) -> None:
        eye = xr.SerialEye("/dev/ttyFAKE-that-does-not-exist")
        with self.assertRaises(xr.XRError) as caught:
            eye.open_port()
        # Windows 没有 termios，走的是「当前系统不支持」这条更早的分支；
        # 两个分支都要变成人话报告，不能漏出 raw OSError。
        if os.name == "posix":
            self.assertIn("打不开", str(caught.exception))
        else:
            self.assertIn("当前系统", str(caught.exception))

    @unittest.skipUnless(os.name == "posix", "串口只在 POSIX 上")
    def test_lines_out_of_a_pipe_become_observations(self) -> None:
        """用管道冒充串口：读到的字节流要能按行解析成观测。"""
        read_fd, write_fd = os.pipe()
        eye = xr.SerialEye("/dev/pipe")
        eye.fd = read_fd
        self.addCleanup(eye.close)
        os.write(
            write_fd,
            b"I (1) detection_result: [ 0]: ( 94, 34, 230, 204)\r\n"
            b"num_codes: 1 QR code: hello\r\n",
        )
        observations = eye.read()
        self.assertEqual([item.kind for item in observations], ["face", "qr"])
        self.assertEqual(eye.read(), [], "没有新数据时要立刻返回，不许阻塞取帧")
        os.close(write_fd)

    @unittest.skipUnless(os.name == "posix", "串口只在 POSIX 上")
    def test_a_partial_line_waits_for_its_newline(self) -> None:
        read_fd, write_fd = os.pipe()
        eye = xr.SerialEye("/dev/pipe")
        eye.fd = read_fd
        self.addCleanup(eye.close)
        os.write(write_fd, b"num_codes: 1 QR code: par")
        self.assertEqual(eye.read(), [], "半行不算观测，等换行")
        os.write(write_fd, b"tial\r\n")
        observations = eye.read()
        self.assertEqual(len(observations), 1)
        self.assertIn("partial", observations[0].text)
        os.close(write_fd)


class _FakeSock:
    def __init__(self) -> None:
        self.sent: list[bytes] = []

    def sendall(self, payload: bytes) -> None:
        self.sent.append(payload)

    def close(self) -> None:
        pass


class TestCarBody(unittest.TestCase):
    """腿：五字节帧是和底盘固件的契约，字节级验证。"""

    def test_every_direction_uses_the_documented_frame(self) -> None:
        self.assertEqual(xr.CarBody.frame("stop"), b"\xff\x00\x00\x00\xff")
        self.assertEqual(xr.CarBody.frame("forward"), b"\xff\x00\x01\x00\xff")
        self.assertEqual(xr.CarBody.frame("back"), b"\xff\x00\x02\x00\xff")
        self.assertEqual(xr.CarBody.frame("right"), b"\xff\x00\x03\x00\xff")
        self.assertEqual(xr.CarBody.frame("left"), b"\xff\x00\x04\x00\xff")

    def test_an_unknown_direction_stops_instead_of_wandering(self) -> None:
        self.assertEqual(xr.CarBody.frame("diagonal"), xr.CarBody.frame("stop"))

    def test_move_sends_the_direction_then_a_stop(self) -> None:
        body = xr.CarBody("127.0.0.1:1")
        body.sock = _FakeSock()
        outcome = body.move("forward", seconds=0.01)
        self.assertEqual(
            body.sock.sent,
            [xr.CarBody.frame("forward"), xr.CarBody.frame("stop")],
            "走完必须自己停车，否则底盘会一直开到撞墙",
        )
        self.assertIn("前进", outcome)

    def test_a_stop_move_only_sends_stop(self) -> None:
        body = xr.CarBody("127.0.0.1:1")
        body.sock = _FakeSock()
        body.move("stop")
        self.assertEqual(body.sock.sent, [xr.CarBody.frame("stop")])

    def test_pulse_maps_angle_sign_to_direction(self) -> None:
        body = xr.CarBody("127.0.0.1:1")
        body.sock = _FakeSock()
        body.pulse(45)
        self.assertEqual(
            body.sock.sent, [xr.CarBody.frame("right"), xr.CarBody.frame("stop")]
        )
        body.sock.sent.clear()
        body.pulse(-45)
        self.assertEqual(
            body.sock.sent, [xr.CarBody.frame("left"), xr.CarBody.frame("stop")]
        )
        body.sock.sent.clear()
        body.pulse(0)
        self.assertEqual(body.sock.sent, [xr.CarBody.frame("stop")], "0 度 = 停在原地")

    def test_pulse_clamps_an_absurd_angle(self) -> None:
        body = xr.CarBody("127.0.0.1:1")
        body.sock = _FakeSock()
        body.pulse(9999)                 # 越界不许变成 60 秒的长走
        self.assertEqual(body.sock.sent[0], xr.CarBody.frame("right"))

    def test_a_dead_chassis_is_reported_not_raised(self) -> None:
        body = xr.CarBody("127.0.0.1:1", timeout=0.5)
        with self.assertRaises(xr.XRError) as caught:
            body.send("forward")
        self.assertIn("连不上", str(caught.exception))

    def test_address_spellings_all_normalize(self) -> None:
        self.assertEqual(xr.parse_address("192.168.4.1"), "192.168.4.1:2001")
        self.assertEqual(xr.parse_address("192.168.4.1:1234"), "192.168.4.1:1234")
        self.assertEqual(xr.parse_address("http://10.0.0.2:8080"), "10.0.0.2:8080")
        self.assertEqual(xr.parse_address(""), "")


class TestDeviceWithTheModule(unittest.TestCase):
    """接上模块之后，device 循环的三个变化。"""

    def _config(self, root: Path, **kw):
        from ppcat.device import DeviceConfig

        options = dict(
            workspace=root, frames_dir=root / "frames", interval=0.0,
            cooldown=0.0, turns=1, sleep=lambda _: None,
        )
        options.update(kw)
        return DeviceConfig(**options)

    def test_camera_prefers_the_module_over_a_shell_command(self) -> None:
        from ppcat.device import Camera

        server = _Server(_CaptureHandler)
        self.addCleanup(server.close)
        root = _tmpdir()
        camera = Camera(self._config(root, esp32_url=f"{server.url}/capture"))
        frame = camera.capture()
        self.assertFalse(frame.simulated, "模块在手就要用模块")
        self.assertEqual(frame.path.read_bytes(), JPEG)
        self.assertTrue(frame.path.name.endswith(".jpg"))

    def test_a_dead_module_falls_back_to_a_synthetic_frame(self) -> None:
        from ppcat.device import Camera

        server = _Server(_CaptureHandler)
        url = server.url
        server.close()
        root = _tmpdir()
        camera = Camera(self._config(root, esp32_url=url))
        frame = camera.capture()
        self.assertTrue(frame.simulated)
        self.assertIn("模块没出图", frame.source)
        self.assertEqual(camera.failures, 1, "断图要计数，够三次就进只听模式")

    def test_the_trigger_message_carries_the_observations(self) -> None:
        from ppcat.device import Frame, trigger_message

        frame = Frame(path=Path("frame.jpg"), size=10, digest="x")
        text = trigger_message(
            frame, observations="- 读到二维码，内容：xiaorgeek"
        )
        self.assertIn("板端的识别结果", text)
        self.assertIn("xiaorgeek", text)
        self.assertIn("直接采信", text)

    def test_a_new_recognition_triggers_even_when_the_picture_is_still(self) -> None:
        """站着不动的人：画面字节没变，但"人脸从无到有"必须触发一轮。"""
        from ppcat.device import run_device
        from ppcat.xr import Observation

        root = _tmpdir()
        seen: list[str] = []
        reads = {"n": 0}

        class FakeEye:
            def __init__(self, path, baud=115200):
                self.path = path

            def open_port(self):
                return None

            def read(self):
                reads["n"] += 1
                if reads["n"] == 1:
                    return [Observation("qr", "读到二维码，内容：FIRST")]
                if reads["n"] == 2:
                    return [Observation("qr", "读到二维码，内容：SECOND")]
                return []

            def close(self):
                return None

        class FakeAgent:
            def __init__(self):
                from ppcat.log import SessionLog

                self.log = SessionLog.create(root / "dev.jsonl", "sys", "demo")

            def run(self, message=None):
                last = [e for e in self.log.events if e.kind == "user.message"][-1]
                seen.append(str(last.data.get("text") or ""))
                return None

        server = _Server(_CaptureHandler)     # 每次都给同一张图 → 画面不变
        self.addCleanup(server.close)

        import ppcat.xr as xr_module

        original = xr_module.SerialEye
        xr_module.SerialEye = FakeEye
        self.addCleanup(setattr, xr_module, "SerialEye", original)

        config = self._config(
            root, esp32_serial="/dev/fake", esp32_url=f"{server.url}/capture",
            turns=2, cooldown=0.0,
        )
        run_device(FakeAgent(), config)
        self.assertEqual(len(seen), 2, "第二次是识别结果更新触发的，画面并没变")
        self.assertIn("FIRST", seen[0])
        self.assertIn("SECOND", seen[1])
        self.assertIn("识别结果有更新", seen[1], "第二次触发要说清是识别结果更新了")

    def test_neck_without_servo_uses_the_chassis(self) -> None:
        from ppcat.device import Neck

        root = _tmpdir()
        config = self._config(root, esp32_control="127.0.0.1:1")
        outcome = Neck(config).look(30)
        # 没有舵机 → 车体；车体连不上 → 人话报错，不许崩
        self.assertTrue(
            "车体" in outcome or "转到" in outcome, outcome
        )

    def test_neck_prefers_a_real_servo_when_both_are_configured(self) -> None:
        import sys

        from ppcat.device import Neck

        root = _tmpdir()
        script = root / "servo.py"
        script.write_text("import sys\n", encoding="utf-8")
        config = self._config(
            root, servo_cmd=f'"{sys.executable}" "{script}" {{angle}}',
            esp32_control="127.0.0.1:1",
        )
        self.assertEqual(Neck(config).look(30), "转到 30 度")


class TestRobotPluginMove(unittest.TestCase):
    """动作层：配了车体才有 move，没配就不给它一个走不了的工具。"""

    def _tools(self, control: str):
        import importlib.util

        import os as _os

        if control:
            _os.environ["PPCAT_ESP32_CONTROL"] = control
            self.addCleanup(_os.environ.pop, "PPCAT_ESP32_CONTROL", None)
        path = (
            Path(__file__).resolve().parents[1]
            / "examples" / "plugins" / "robot" / "plugin.py"
        )
        spec = importlib.util.spec_from_file_location("ppcat_test_robot_xr", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        from ppcat.plugins import PluginContext
        from ppcat.skills import SkillRegistry
        from ppcat.tools import ToolRegistry

        ctx = PluginContext(tools=ToolRegistry(), skills=SkillRegistry(), workspace=_tmpdir())
        module.register(ctx)
        return ctx.tools

    def test_move_exists_only_when_a_chassis_is_configured(self) -> None:
        tools = self._tools("")
        self.assertNotIn("move", tools.names(), "没接车体就不该有 move")

    def test_move_is_offered_with_the_documented_directions(self) -> None:
        tools = self._tools("127.0.0.1:1")
        self.assertIn("move", tools.names())
        tool = tools.get("move")
        self.assertIsNotNone(tool)
        direction = tool.schema()["function"]["parameters"]["properties"]["direction"]  # type: ignore[union-attr]
        self.assertEqual(
            direction["enum"], ["forward", "back", "left", "right", "stop"]
        )

    def test_move_reports_a_dead_chassis_in_words(self) -> None:
        tools = self._tools("127.0.0.1:1")
        out = tools.run([{"id": "1", "name": "move",
                          "arguments": {"direction": "forward", "seconds": 0.01}}])[0]
        self.assertFalse(out.is_error, out.content)
        self.assertIn("车体没动", out.content)

    def test_move_tool_declares_its_side_effect(self) -> None:
        tools = self._tools("127.0.0.1:1")
        tool = tools.get("move")
        self.assertEqual(tool.effect, "external", "走出去了就是走出去了，重跑等于再走一遍")


class TestDeviceCliWithModule(unittest.TestCase):
    """CLI 的模块分支要真的执行一次——没接硬件也要能跑通并说人话。"""

    def test_device_runs_with_a_module_url_and_a_missing_serial(self) -> None:
        import subprocess

        server = _Server(_CaptureHandler)
        root = _tmpdir()
        env = dict(
            os.environ,
            PPCAT_HOME=str(root / "home"),
            PYTHONPATH=str(Path(__file__).resolve().parents[1]),
        )
        done = subprocess.run(
            [sys.executable, "-m", "ppcat.cli", "device",
             "--workspace", str(root), "--provider", "mock",
             "--esp32", f"{server.url}/capture",
             "--esp32-serial", "/dev/ttyFAKE-not-here",
             "--esp32-control", "127.0.0.1:1",
             "--turns", "1", "--interval", "0.1", "--cooldown", "0"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, env=env,
        )
        server.close()
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        self.assertIn("视觉模块", done.stderr + done.stdout)
        self.assertIn("板端识别串口打不开", done.stderr, "串口缺失要说人话，不能崩")
        self.assertIn("车体 127.0.0.1:1", done.stderr)


if __name__ == "__main__":
    unittest.main()
