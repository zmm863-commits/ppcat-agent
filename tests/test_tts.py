"""MiMo TTS 的接口形状，和"没配好也不至于说不出话"。

这两件事必须钉住：
1. 请求体是 chat/completions 的形状（user 写"怎么读"，assistant 写"读什么"），
   回应的 audio.data 是 base64 的 wav。改坏了不会报错，只会没声音。
2. 没 key / 没播放器时 speak() 返回一句说明，绝不抛——设备不能因为嗓子没配好就停。
"""

import base64
import io
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from ppcat import tts


def _wav_bytes() -> bytes:
    """最小可用的 wav 头，16 采样点，静音。"""
    import struct

    frames = b"\x00\x00" * 16
    header = b"RIFF" + struct.pack("<I", 36 + len(frames)) + b"WAVEfmt "
    header += struct.pack("<IHHIIHH", 16, 1, 1, 8000, 16000, 2, 16)
    header += b"data" + struct.pack("<I", len(frames))
    return header + frames


class MiMoTTSRequestTest(unittest.TestCase):
    def setUp(self):
        self.wav = _wav_bytes()
        self.calls = []

    def _fake_urlopen(self, request, timeout=None):
        self.calls.append(request)
        payload = {
            "choices": [{"message": {"audio": {"data": base64.b64encode(self.wav).decode()}}}]
        }
        body = io.BytesIO(json.dumps(payload).encode("utf-8"))
        body.__enter__ = lambda: body  # noqa: ARG005
        body.__exit__ = lambda *a: False  # noqa: ARG005
        return body

    def test_synthesize_sends_chat_completions_shape(self):
        with mock.patch.dict(os.environ, {"MIMO_API_KEY": "k-123"}), mock.patch(
            "urllib.request.urlopen", self._fake_urlopen
        ):
            engine = tts.MiMoTTS(workdir=Path(self.tmpdir()))
            out = engine.synthesize("你好呀")

        self.assertTrue(out.is_file())
        self.assertEqual(out.read_bytes(), self.wav)

        sent = json.loads(self.calls[0].data.decode("utf-8"))
        self.assertEqual(sent["model"], "mimo-v2.5-tts")
        self.assertEqual(sent["audio"]["format"], "wav")
        self.assertEqual(sent["audio"]["voice"], "冰糖")
        roles = [m["role"] for m in sent["messages"]]
        self.assertEqual(roles, ["user", "assistant"])
        self.assertEqual(sent["messages"][1]["content"], "你好呀")
        self.assertIn("Bearer k-123", self.calls[0].headers["Authorization"])

    def test_second_identical_sentence_is_not_paid_twice(self):
        with mock.patch.dict(os.environ, {"MIMO_API_KEY": "k-123"}), mock.patch(
            "urllib.request.urlopen", self._fake_urlopen
        ):
            engine = tts.MiMoTTS(workdir=Path(self.tmpdir()))
            engine.synthesize("再来一次")
            engine.synthesize("再来一次")
        self.assertEqual(len(self.calls), 1)

    def tmpdir(self) -> str:
        import tempfile

        path = tempfile.mkdtemp(prefix="ppcat-tts-")
        self.addCleanup(lambda: __import__("shutil").rmtree(path, ignore_errors=True))
        return path


class MiMoTTSFailureTest(unittest.TestCase):
    def test_no_key_means_no_crash(self):
        with mock.patch.dict(os.environ, {"MIMO_API_KEY": ""}):
            engine = tts.MiMoTTS(player="true {file}")
            self.assertFalse(engine.available())
            self.assertIn("MIMO_API_KEY", engine.why_not())
            said = engine.speak("这句说不出来")
        self.assertTrue(said.startswith("没出声"))

    def test_null_tts_says_nothing_and_does_not_fail(self):
        self.assertEqual(tts.NullTTS().speak("x"), "")

    def test_bad_choice_is_rejected_loudly(self):
        with self.assertRaises(SystemExit):
            tts.from_args(type("A", (), {"tts": "coqui"})())


class VoiceFallbackTest(unittest.TestCase):
    """Voice.say：TTS 在就用 TTS，TTS 失灵要落回 --speak，别把话吞了。"""

    def _config(self, speaker, speak_cmd=""):
        import tempfile

        from ppcat.device import DeviceConfig

        root = Path(tempfile.mkdtemp(prefix="ppcat-voice-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        return DeviceConfig(
            workspace=root,
            frames_dir=root / "frames",
            speak_cmd=speak_cmd,
            tts=speaker,
        )

    def test_tts_wins_when_available(self):
        from ppcat.device import Voice

        class Speaker:
            def available(self):
                return True

            def speak(self, text):
                return f"说：{text}"

        voice = Voice(self._config(Speaker(), speak_cmd="echo {text}"))
        self.assertEqual(voice.say("你好"), "说：你好")

    def test_failure_falls_back_to_shell_speaker(self):
        from ppcat.device import Voice

        class Broken:
            def available(self):
                return True

            def speak(self, text):
                return "没出声：HTTP 401"

        voice = Voice(self._config(Broken(), speak_cmd="true {text}"))
        said = voice.say("你好")
        self.assertTrue(said.startswith("说：你好"))
        self.assertIn("HTTP 401", said)


if __name__ == "__main__":
    unittest.main()
