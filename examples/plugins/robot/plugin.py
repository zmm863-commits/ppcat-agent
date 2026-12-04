"""示例插件：把一个 agent 变成桌面机器人的动作层。

三个动作，对应三个工具：

    speak("有人来了")   说一句
    look(30)            把头转到 30 度
    wait()              判断之后决定不出声

硬件不在这里驱动，而是由三条命令接进来（环境变量）：

    PPCAT_SPEAK_CMD="termux-tts-speak {text}"
    PPCAT_SERVO_CMD="python3 ~/servo.py {angle}"

命令里用 {text} / {angle} 占位，其余部分原样执行。没配就走模拟：
说出来的是文字，转过去的是角度，都进日志——所以没有硬件也能把整条链路跑通。

为什么不做成 GPIO 驱动：树莓派 5 用 gpiochip 字符设备、老款用 sysfs、
安卓根本没有 GPIO，一份代码覆盖不了三种。把硬件抽象成"一条命令"，
是唯一能同时照顾这三种情况、又不给项目引入依赖的做法。
"""
# SPDX-License-Identifier: MIT

import os
from pathlib import Path

from ppcat.device import DeviceConfig, Neck, Voice


def register(ctx) -> None:
    workspace = Path(ctx.workspace)
    config = DeviceConfig(
        workspace=workspace,
        frames_dir=workspace / ".ppcat" / "frames",
        speak_cmd=os.environ.get("PPCAT_SPEAK_CMD", ""),
        servo_cmd=os.environ.get("PPCAT_SERVO_CMD", ""),
    )
    voice = Voice(config)
    neck = Neck(config)

    ctx.add_tool(
        name="speak",
        description="说一句简短的话。只在真的值得开口时调用；没有内容就不调。",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string", "description": "要说出口的那一句"}},
            "required": ["text"],
        },
        fn=voice.say,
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
    )

    ctx.add_tool(
        name="wait",
        description="这次什么都不做：不出声、不转头。判断画面不值得反应时用它。",
        parameters={
            "type": "object",
            "properties": {"reason": {"type": "string", "description": "为什么保持安静，一句话"}},
            "required": [],
        },
        fn=lambda reason="": "保持安静" + (f"（{reason}）" if reason else ""),
    )

    ctx.add_skill(
        name="robot-manners",
        description="当这个 agent 在作为桌面机器人运行时使用。",
        body="# 机器人的分寸\n\n"
             "1. 一次只做一件事，然后停下。\n"
             "2. 不值得开口就说 wait，不要为了说话而说话。\n"
             "3. 不描述画面，不解释自己，只说该说的那一句。\n",
    )
