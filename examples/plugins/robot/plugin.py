"""示例插件：把一个 agent 变成桌面机器人的动作层。

三个动作，对应三个工具：

    speak("有人来了")   说一句
    look(30)            把头转到 30 度
    wait()              判断之后决定不出声

接上车体（XR-ESP32S3 视觉模块 + 小车底盘，环境变量 PPCAT_ESP32_CONTROL）后
多一个：

    move("forward")     走一下，seconds 秒后自动停

硬件不在这里驱动，而是由命令接进来（环境变量）：

    PPCAT_SPEAK_CMD="termux-tts-speak {text}"
    PPCAT_SERVO_CMD="python3 ~/servo.py {angle}"
    PPCAT_ESP32_CONTROL="192.168.4.1:2001"   # 车体，走 TCP 五字节帧

命令里用 {text} / {angle} 占位，其余部分原样执行。没配就走模拟：
说出来的是文字，转过去的是角度，都进日志——所以没有硬件也能把整条链路跑通。

为什么不做成 GPIO 驱动：树莓派 5 用 gpiochip 字符设备、老款用 sysfs、
安卓根本没有 GPIO，一份代码覆盖不了三种。把硬件抽象成"一条命令"，
是唯一能同时照顾这三种情况、又不给项目引入依赖的做法。
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
import time
from pathlib import Path

from ppcat.device import DeviceConfig, Neck, Voice

# 舵机从收到角度到转到位大约 0.15-0.3 秒。说早了会像"声音先到、头后到"。
def _same_sentence(a: str, b: str) -> bool:
    """两句话算不算"同一句"。

    只比完全相同太严——模型会把标点、语气词改一点再说一遍；
    比相似度又要引入算法。取前 8 个字已经够用：真正不同的两句话，
    前 8 个字很少撞在一起。
    """
    def bare(text: str) -> str:
        return "".join(ch for ch in text if ch not in "，。！？、,.!?~～ \t\n「」“”\"'")

    left, right = bare(a), bare(b)
    if not left or not right:
        return False
    if left == right:
        return True
    return len(left) >= 8 and len(right) >= 8 and left[:8] == right[:8]


SERVO_SETTLE = 0.25
# 同一轮里两次开口的最小间隔。一轮通常几秒，3 秒足够区分"又说了一句"和"再说一遍"。
SPEAK_DEBOUNCE = 3.0


def register(ctx) -> None:
    workspace = Path(ctx.workspace)
    config = DeviceConfig(
        workspace=workspace,
        frames_dir=workspace / ".ppcat" / "frames",
        speak_cmd=os.environ.get("PPCAT_SPEAK_CMD", ""),
        servo_cmd=os.environ.get("PPCAT_SERVO_CMD", ""),
        notify_cmd=os.environ.get("PPCAT_NOTIFY_CMD", ""),
        # 接了车体（XR-ESP32S3 视觉模块 + 小车底盘）时，look 的角度会翻成
        # 转向脉冲；没接就是原来的舵机/模拟。
        esp32_control=os.environ.get("PPCAT_ESP32_CONTROL", ""),
    )
    voice = Voice(config)
    neck = Neck(config)

    # 一段话说完之后，模型很容易再调一次工具"确认"，于是一轮用光所有步数。
    # 时间守卫是这里最简单有效的刹车：同一轮里重复开口只执行第一次。
    said_at = {"when": 0.0}
    # 隔了几分钟又对同一个画面说同一句，就是"这孩子一直在念同一句话"。
    # 提示词里已经写了"没新内容就别重复"，但它会重复；所以代码里再挡一道。
    recent: list[str] = []
    window = 6

    def speak_and_face(text: str, look_at: int | None = None) -> str:
        """转过去，再开口。

        Why one tool instead of two calls: the model reliably says something and
        unreliably remembers to turn first, so "说的同时看着人" kept coming out
        as "对着墙说话". Ordering is physical — the head arrives before the
        sentence starts, and a servo needs a moment to get there.

        `look_at` is optional and relative to the camera's forward direction
        (0 = straight ahead, negative = left). Without it the head stays where
        it is: turning back to 0 every time would spin the person out of frame.
        """
        now = time.monotonic()
        body = str(text).strip()

        # 先去重再防抖：同一句话被重复是最显眼的问题，报错也最具体。
        for previous in recent[-window:]:
            if _same_sentence(previous, body):
                return f"「{body}」刚说过了，这一轮不要再重复（本轮完成）"

        if now - said_at["when"] < SPEAK_DEBOUNCE:
            return "这一轮已经说过话了，不要再调用工具，直接结束本轮。"
        said_at["when"] = now
        recent.append(body)

        steps: list[str] = []
        if look_at is not None:
            steps.append(neck.look(int(look_at)))
            if config.servo_cmd:
                # The servo needs time to physically arrive; talking over the
                # whirr is the difference between a robot and a machine.
                time.sleep(SERVO_SETTLE)
        steps.append(voice.say(str(text)))
        return "；".join(steps) + "（本轮完成，不要再调用工具）"

    ctx.add_tool(
        name="speak",
        description=(
            "说一句简短的话。只在真的值得开口时调用；没有内容就不调。"
            "如果要看着某个方向说（比如人在画面左边），用 look_at 一次做完。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要说出口的那一句"},
                "look_at": {
                    "type": "integer",
                    "description": "说话前先把头转到这个角度（-90..90，0 是正前方，不填就不动）",
                },
            },
            "required": ["text"],
        },
        fn=speak_and_face,
        effect="external",  # 说出去了就是说出去了，重跑等于把同一句再说一遍
    )

    ctx.add_tool(
        name="look",
        description="把头转向一个角度（-90 到 90，0 是正前方）。只在需要看向某处时才用。",
        parameters={
            "type": "object",
            "properties": {"angle": {"type": "integer", "description": "目标角度，负数向左"}},
            "required": ["angle"],
        },
        fn=neck.look,
        effect="idempotent",  # 同一个角度转两次，结果一样
    )

    # 接了车体才有这个动作：底盘协议是 5 字节帧（FF 00 指令 00 FF），
    # 走出去了就是走出去了，重跑等于再走一遍——所以副作用档是 external。
    if config.esp32_control:
        from ppcat.xr import CarBody, parse_address

        body = CarBody(parse_address(config.esp32_control))

        def move(direction: str, seconds: float = 1.0) -> str:
            """走过去看：底盘动一下就停。模型说不清方向时它自己会试。"""
            try:
                outcome = body.move(str(direction), float(seconds))
            except Exception as exc:  # noqa: BLE001 - 车没电/热点掉了不该崩
                return f"车体没动：{exc}（本轮完成，不要再调用工具）"
            return outcome + "（本轮完成，不要再调用工具）"

        ctx.add_tool(
            name="move",
            description=(
                "让小车走一下：forward 前进、back 后退、left 左转、right 右转、"
                "stop 停车。走 seconds 秒后自动停。只在真的需要靠近或让开时用。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "enum": ["forward", "back", "left", "right", "stop"],
                        "description": "方向",
                    },
                    "seconds": {
                        "type": "number",
                        "description": "走几秒（默认 1，上限 30）",
                    },
                },
                "required": ["direction"],
            },
            fn=move,
            effect="external",  # 走出去了就是走出去了，重跑等于再走一遍
        )

    ctx.add_tool(
        name="wait",
        description="这次什么都不做：不出声、不转头。判断画面不值得反应时用它。",
        parameters={
            "type": "object",
            "properties": {"reason": {"type": "string", "description": "为什么保持安静，一句话"}},
            "required": [],
        },
        effect="none",  # 它什么都不做，重跑一次也还是什么都不做
        fn=lambda reason="": (
            "保持安静" + (f"（{reason}）" if reason else "") + "（本轮完成，不要再调用工具）"
        ),
    )

    ctx.add_skill(
        name="robot-manners",
        description="当这个 agent 在作为桌面机器人运行时使用。",
        body="# 机器人的分寸\n\n"
             "1. 一次只做一件事，然后停下。\n"
             "2. 不值得开口就说 wait，不要为了说话而说话。\n"
             "3. 不描述画面，不解释自己，只说该说的那一句。\n"
             "4. 要看着某个方向说话，用 speak 的 look_at 一次做完，"
             "不要先 look 再 speak——模型经常记得说、忘了转。\n"
             "5. 调用一次 speak 或 wait 之后，这一轮就结束了："
             "不要再调用任何工具，直接停下。\n",
    )
