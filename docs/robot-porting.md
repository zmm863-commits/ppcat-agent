# 从手机搬到树莓派：要换什么、不用换什么

> 现在跑在旧安卓手机（Termux）上。将来要搬到树莓派。
> 这份清单说明哪些是平台绑定的、哪些是通用的，以及搬之前该验什么。

## 一句话

**内核、日志、脸、对话协议都不动**；只有"跟硬件打交道的那三条命令"和"语音识别"要换。

## 逐项对照

| 能力 | 手机上（Termux） | 树莓派上 | 谁负责切换 |
|---|---|---|---|
| 拍照 | `termux-camera-photo -c 1` | `rpicam-still` / `libcamera-still` | 自动探测 |
| 说话 | `termux-tts-speak` | `espeak-ng` | 自动探测 |
| 听声音 | `termux-microphone-record` | `arecord`（alsa-utils） | 自动探测 |
| 通知 | `termux-notification` | 没有对应物 → 跳过 | 自动降级 |
| 屏幕上的脸 | 手机浏览器 | Chromium | 不用改 |
| 语音识别 | 浏览器自带 | **Chromium 没有 Google 语音服务，不可用** | 见下 |
| 舵机 | WiFi（TCP） | USB 串口或 WiFi | 两条路都写了 |
| 内核/日志/插件 | — | 完全一样 | 不用改 |

探测逻辑在 `ppcat/device.py` 的 `CAMERA_CANDIDATES` / `SPEAK_CANDIDATES` /
`MIC_CANDIDATES`，按顺序找第一个存在的命令。找不到就用模拟。

## 已经用假命令预演过一遍

没有树莓派硬件，也可以用假的 `rpicam-still` / `espeak-ng` / `arecord` 把整条链路跑通：

```sh
# 三个壳脚本放进 PATH，产出的必须是真的 JPEG 和 WAV
PATH=/tmp/pi/bin:$PATH ppcat device --workspace /tmp/pi/ws --turns 2 --interval 0.4
```

结果（两条触发路径都走到了）：

```
[device] 第 1 次触发：frame-00001.jpg （5552 字节）
[device]    信号：画面变了
[device] 第 2 次触发：frame-00002.jpg （5552 字节）
[device]    信号：有声音（0.13）
[device] 看了 2 帧，触发 2 次，失败 0 次
```

第一帧是画面变化触发的，第二帧画面没动、由 `arecord` 录到声音触发。

**这一遍抓到一个真 bug**：`backend.mic` 探测到了却没有赋给 `args.mic`，
所以日志里一直显示"听声音 arecord …"，实际上一次都没录过。手机上也一样。
已修，并加了防回归的断言。

## 搬之前必须验的四件事

**1. 相机能不能拍**

```bash
rpicam-still -o /tmp/test.jpg --width 640 --height 480 -t 200 --nopreview
pkg-config --exists libcamera-apps && echo ok
```

Raspberry Pi OS **Bookworm 之后**把 `libcamera-still` 改名成 `rpicam-still`，
两个都写了候选，但老系统上可能只有前者。

**2. 麦克风能不能录音**

```bash
arecord -q -f S16_LE -r 16000 -c 1 -d 1 /tmp/test.wav && ls -l /tmp/test.wav
```

USB 声卡要先确认 `arecord -l` 看得到设备；树莓派板载没有麦克风输入，
必须插 USB 声卡或 USB 麦克风。

**3. 扬声器能不能出声**

```bash
espeak-ng "测试一下" 
# 或
aplay /usr/share/sounds/alsa/Front_Center.wav
```

`espeak-ng` 的中文很机械（只能算"能听懂"）。要自然的声音得换
`piper`（本地神经网络 TTS）或者接云端。这不在当前范围内。

**4. 屏幕上的脸能不能开**

```bash
chromium-browser --kiosk http://127.0.0.1:8790/
```

树莓派接 HDMI 显示器时这样最省事。**没有屏幕时**（更常见），让手机或电脑连过来：

```bash
ppcat device --face-port 8790 --face-host 0.0.0.0
# 然后手机浏览器打开 http://<树莓派IP>:8790/
```

监听 `0.0.0.0` 时它会打印一行警告：**同一 WiFi 下任何人都能看它的脸、也能对它说话，
没有密码**。只在自己家的网络里这么用。

## 语音识别：手机上能用，树莓派上不能用

手机上那张脸的 🎤 按钮用的是 Chrome 的 Web Speech API。树莓派上的
Chromium 通常**没有**这个能力（依赖 Google 的在线识别服务）。

三条替代路，按省事排序：

| 方案 | 要做什么 | 代价 |
|---|---|---|
| 打字 | 什么都不用做，输入框一直在 | 没有语音 |
| 接入云端 ASR | 注册阿里云/讯飞/OpenAI，拿到文字后 POST 到 `/say` | 要 key、要联网、按量计费 |
| 本地 whisper.cpp | 树莓派 4/5 上跑 tiny/base 模型 | 慢（一句话 2-5 秒），占 CPU |

**建议先打字**。语音识别是"锦上添花"，不是机器人能不能用的前提。

## 一个必须提前决定的：电源

手机靠电池，插着电就行。树莓派要考虑：

| 件 | 现状 | 树莓派上 |
|---|---|---|
| 主板 | 手机自带 | 5V 3A（Zero 2 W 约 1.5A 峰值） |
| 舵机 | 单独供电 | **也单独供电**，别从板子取 |
| 断电 | 电池撑着 | 直接关机 → 日志可能截断 |

日志是"唯一真相"，断电截断会丢最后几行。真要长期跑，建议加个
UPS 模块（几十块）或者至少用 `sync` 定时落盘。

## 移植顺序（建议）

1. 先只搬"能看能说"：`ppcat device --camera ... --speak ...`，不加舵机
2. 确认日志在树莓派上正常落盘（`~/.ppcat/sessions/`）
3. 接舵机（USB 串口比 WiFi 稳，树莓派有真串口）
4. 最后再接语音输入

每一步都能单独回滚，不要一次全搬过去。
