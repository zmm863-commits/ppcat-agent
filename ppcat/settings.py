"""它的设置：声音、话多话少、看多勤。

存在工作区的 `.ppcat/device.json` 里，人在屏幕上就能改（脸页面右上角那个齿轮），
不用回来敲命令。三个决定：

1. **文件是唯一真相，不是内存。** 改完立刻写盘，`Voice.say` 每次开口前读一遍。
   这样"在手机上改了音高"和"重启之后还是那个音高"是同一件事，不用两套逻辑。

2. **只存人改过的东西。** 文件里没有的键用默认值，删掉文件就回到出厂状态。
   配置膨胀的根源就是"把探测结果也写进配置"，那样换台机器全是脏值。

3. **写坏了不能让它起不来。** 读不出来就用默认值，并且不覆盖——用户还能去看那个文件。
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

SETTINGS_NAME = "device.json"

DEFAULTS: dict[str, Any] = {
    # 音高 1.0 是原声。1.4-1.6 听起来像小孩；再高就像快进。
    "pitch": 1.5,
    # 语速。小孩说话比他小声一点，稍慢更像小孩。
    "rate": 0.95,
    # 0 克制（不值得说就闭嘴）／1 正常／2 话痨（看到什么都想说一句）
    "chatty": 1,
    # 每隔几秒看一眼画面
    "interval": 2.0,
    # 说完一句之后静默多久
    "cooldown": 12.0,
    # 叫它这个名字就是在叫它。
    # 语音识别几乎不可能每次都对："泡泡猫"会被听成泡泡毛、泡泡帽、跑跑猫……
    # 同音近音都收进来（识别错了也叫得应），叠字小名放最后（顺口、误触发也少）。
    # 故意不收单字"猫"——日常说话里出现得太频繁，会把每句话都当叫它。
    "wake_words": (
        "泡泡猫,泡泡毛,泡泡喵,泡泡帽,泡泡矛,泡泡茅,"
        "跑跑猫,抱抱猫,胖胖猫,泡泡猫猫,猫猫"
    ),
    # 叫醒之后多久内不用再叫（秒）
    "awake_for": 60.0,
}

# 这几项是文字，不做数值夹取
TEXT_KEYS = ("wake_words",)

LIMITS: dict[str, tuple[float, float]] = {
    "pitch": (0.6, 2.0),
    "rate": (0.5, 1.5),
    "chatty": (0, 2),
    "interval": (0.5, 30.0),
    "cooldown": (0.0, 300.0),
}


def clamp(key: str, value: Any) -> Any:
    """把用户输入夹到能用的范围里。改坏了不该让设备行为变得莫名其妙。"""
    low, high = LIMITS.get(key, (None, None))
    if key in TEXT_KEYS:
        text = str(value or "").strip()
        return text[:120] or DEFAULTS.get(key, "")
    if key == "chatty":
        try:
            return max(int(low), min(int(high), int(value)))
        except (TypeError, ValueError):
            return DEFAULTS["chatty"]
    try:
        number = float(value)
    except (TypeError, ValueError):
        return DEFAULTS.get(key)
    if low is not None:
        number = max(float(low), min(float(high), number))
    return round(number, 2)


def load(path: Path) -> dict[str, Any]:
    """读设置。读不到、读坏了，都回默认值。"""
    settings = dict(DEFAULTS)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return settings
    if not isinstance(raw, dict):
        return settings
    for key, value in raw.items():
        if key in DEFAULTS:
            settings[key] = clamp(key, value)
    return settings


def save(path: Path, changes: dict[str, Any]) -> dict[str, Any]:
    """把改动并进文件，返回合并后的完整设置。"""
    current = load(path)
    for key, value in changes.items():
        if key in DEFAULTS:
            current[key] = clamp(key, value)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # 原子写：脸的 HTTP 服务是多线程的，两个 POST 同时改音高时，
        # 直接 write_text 会让读者读到半截 JSON（然后静默回默认值）。
        text = json.dumps(current, ensure_ascii=False, indent=2) + "\n"
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass
    return current


def voice_command(base: str, settings: dict[str, Any]) -> str:
    """把音高语速拼进 TTS 命令。

    文字不走命令行：`-p 1.5 -r 0.95` 这些是 ASCII 参数，正文用 stdin 传进去。
    中文进了命令行，Windows 的 cmd.exe 和某些 shell 都会出岔子。
    """
    if "termux-tts-speak" in base:
        return base.replace(
            " {text}", ""
        ).replace(
            "{text}", ""
        ).rstrip() + f" -p {settings['pitch']} -r {settings['rate']}"
    if "espeak" in base:
        # espeak 的音高单位是 0-99，1.0 对应 50
        pitch = int(50 * float(settings["pitch"]))
        speed = int(175 * float(settings["rate"]))
        return base.replace(" {text}", "").replace("{text}", "").rstrip() + \
            f" -p {max(0, min(99, pitch))} -s {max(80, min(450, speed))}"
    if "say" in base:
        return base.replace(" {text}", "").replace("{text}", "").rstrip() + \
            f" -r {int(180 * float(settings['rate']))}"
    return base
