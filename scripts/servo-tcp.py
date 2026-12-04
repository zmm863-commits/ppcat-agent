#!/usr/bin/env python3
"""把 a 角度发给 ESP32 舵机板（TCP 一行文本）。

用法（`{angle}` 由 ppcat device 替换成 -90..90）：

    ppcat device --servo "python3 scripts/servo-tcp.py {angle} --host 192.168.1.50"

也可以直接用：

    python3 scripts/servo-tcp.py 30 --host 192.168.1.50

为什么手机版必须走 TCP：非 root 的 Termux 打不开 /dev/ttyUSB0，
OTG 串口这条路在安卓上走不通；WiFi 一条 socket 就够了，还是零依赖。

失败时的行为：打印一行原因，退出码 0。机器人不能因为舵机没连上就崩——
头没转过去是小事，进程退出是大事。
"""
from __future__ import annotations

import argparse
import os
import socket
import sys

DEFAULT_TIMEOUT = 1.5


def to_servo(angle: int) -> int:
    """-90..90（摄像头正前方为 0）映射到 0..180（舵机的机械行程）。"""
    return max(0, min(180, int(angle) + 90))


def send(host: str, port: int, payload: str, timeout: float = DEFAULT_TIMEOUT) -> str:
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(payload.encode("ascii") + b"\n")
        try:
            return sock.recv(64).decode("ascii", "replace").strip()
        except socket.timeout:
            return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把角度发给 ESP32 舵机板")
    parser.add_argument("angle", nargs="?", type=int, default=0, help="-90..90，0 是正前方")
    parser.add_argument("--host", default=os.environ.get("PPCAT_SERVO_HOST", ""), help="ESP32 的 IP")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PPCAT_SERVO_PORT", "3333")))
    parser.add_argument("--pitch", type=int, default=None, help="可选：同时给俯仰角")
    args = parser.parse_args(argv)

    if not args.host:
        print("没有舵机地址：--host <ESP32 IP> 或环境变量 PPCAT_SERVO_HOST", file=sys.stderr)
        return 0

    angle = to_servo(args.angle)
    payload = f"{angle},{to_servo(args.pitch)}" if args.pitch is not None else str(angle)
    try:
        reply = send(args.host, args.port, payload)
    except OSError as exc:
        # 舵机没连上是常态（还没接线、IP 变了、没开机），不值得让整轮失败
        print(f"舵机没连上（{args.host}:{args.port}）：{exc}", file=sys.stderr)
        return 0
    print(f"转到 {args.angle} 度（舵机 {angle}）{('，回复 ' + reply) if reply else ''}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
