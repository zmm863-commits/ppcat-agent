# 舵机协处理器（ESP32-C3）

桌面机器人的"脖子"。一块十几块钱的 ESP32-C3，用串口收角度，输出两路 PWM。

## 为什么不让树莓派自己驱动舵机

| 做法 | 问题 |
|---|---|
| 树莓派 + Python GPIO 库 | 要装第三方依赖（wgpi/GPIO Zero/pigpio），项目的零依赖承诺就破了 |
| 树莓派 + sysfs 文件写 PWM | 树莓派 5 已经移除 sysfs GPIO；而且软件 PWM 抖动大，舵机会"唱歌" |
| **树莓派 + 串口 + ESP32** | 树莓派只需要 `echo "30,90" > /dev/ttyACM0`，零依赖，PWM 由硬件产生 |

## 接线

```
ESP32-C3 GPIO4  ──→ 左右舵机信号线（橙）
ESP32-C3 GPIO5  ──→ 俯仰舵机信号线（橙）
舵机红线        ──→ 5V（单独供电，别从板子取）
舵机棕线        ──→ GND（和 ESP32 共地）
ESP32 USB       ──→ 主机（树莓派 / 手机 OTG）
```

SG90 堵转电流约 700 mA，两个一起动建议 5V 2A 以上的独立电源；
从树莓派的 5V 脚取电会让树莓派掉压重启，这是最常见的翻车点。

## 烧录

1. Arduino IDE 装 ESP32 支持（开发板管理器搜 esp32）
2. 开发板选 **ESP32C3 Dev Module**，端口选 `/dev/ttyACM0`（或 Windows 的 COMx）
3. 打开 `servo.ino`，上传
4. 串口监视器 115200，发一行 `30,90`，舵机应该转过去并回 `ok 30,90`

## 接到 ppcat

```bash
# 树莓派上：把角度写进串口
cat > ~/look.sh <<'SH'
#!/bin/sh
# {angle} 会被 ppcat 替换成 -90..90，这里映射到 0..180
printf '%d\n' "$(( ($1 + 90) ))" > /dev/ttyACM0
SH
chmod +x ~/look.sh

ppcat device --servo "$HOME/look.sh {angle}"
```

`ppcat device` 里的 `look(angle)` 工具收到 -90..90，脚本加 90 映射成舵机的 0..180。

## 没有 ESP32 的替代

- 只用一块板子：树莓派 4 及以下可以用 `pigpio`/`sysfs`，但要装依赖
- 完全不动：不接 `--servo`，`look()` 会返回模拟结果并写进日志
