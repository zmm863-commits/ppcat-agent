# 手机版：把一部旧安卓手机做成桌面机器人

> 目标：手机会看、会说；加一个云台就会转头。总花费约 60-90 元（只买云台和单片机）。
> 电脑/树莓派请看 [robot-bom.md](robot-bom.md)。

## 一、手机这边要装什么

| 装什么 | 从哪装 | 为什么 |
|---|---|---|
| **Termux** | F-Droid（不要用应用商店的老版本） | 提供 Linux 环境和 Python |
| **Termux:API** | 同上，和 Termux 同一个来源 | 提供 `termux-camera-photo`、`termux-tts-speak`、`termux-wake-lock` |
| Python | `pkg install python` | 3.9 以上 |

**Termux:API 是一个独立 App，不是 Python 包。** 只装 `pkg install termux-api`（命令行包）
而没有那个 App，`termux-camera-photo` 会报 "command not found" 之外的错。
两个都要装，这是第一个坑。

```bash
pkg install python termux-api
termux-setup-storage        # 弹窗点允许，相机写文件要用
termux-wake-lock            # 防止息屏被杀
```

## 二、拉代码

```bash
pkg install git
git clone https://github.com/zmm863-commits/ppcat-agent
cd ppcat-agent
sh scripts/termux-setup.sh          # 只检查，不装东西
sh scripts/termux-setup.sh --install # 让它顺手装
```

脚本会逐项告诉你：Python 版本够不够、Termux:API 在不在、存储权限有没有、
唤醒锁能不能用，最后打印你该跑的那条命令。

## 三、跑起来

先不接任何硬件，确认链路：

```bash
python3 -m ppcat.cli device --interval 2 --cooldown 0 --turns 2
```

相机和喇叭都有了之后：

```bash
termux-wake-lock
python3 -m ppcat.cli device \
  --camera 'termux-camera-photo -c 0 {out}' \
  --speak  'termux-tts-speak {text}' \
  --interval 10 --cooldown 45
```

`--camera` / `--speak` 不传也行，`ppcat device` 会自己探测。

## 四、要转头：只能走 WiFi

**这是手机版最重要的一条。**

非 root 的 Termux **打不开 `/dev/ttyUSB0`**（SELinux 权限），所以"OTG 接串口控制舵机"
在安卓上走不通。网上很多教程是 root 机或者用了特殊 App 才能用。

可行方案：ESP32 开一个 TCP 服务，手机 socket 发一行角度。

```
手机 (Termux)  --WiFi-->  ESP32 (TCP 3333)  --PWM-->  两个舵机
```

1. 烧 `examples/robot-esp32/servo-wifi.ino`，改开头的 WiFi 名和密码
2. 串口监视器会打印 ESP32 拿到的 IP
3. 手机端验证：

```bash
python3 scripts/servo-tcp.py 30 --host 192.168.1.50
```

4. 接给 ppcat：

```bash
ppcat device --servo "python3 scripts/servo-tcp.py {angle} --host 192.168.1.50"
```

`{angle}` 是 -90..90（摄像头正前方是 0），脚本会加 90 映射成舵机的 0..180。

舵机没连上时脚本只打印一句、退出码 0——头没转过去是小事，进程退出是大事。

## 四点半、让它听得见

手机上同时有画面和声音，两个信号都能触发一轮：

```bash
ppcat device \
  --camera 'termux-camera-photo -c 0 {out}' \
  --speak  'termux-tts-speak {text}' \
  --mic    'termux-microphone-record -f {out} -l 2 -r 16000 -c' \
  --interval 10 --cooldown 45
```

`--loudness` 是"多响算有动静"（0 到 1，默认 0.05）。参考值：

| 声音 | 响度 |
|---|---|
| 风扇、空调 | 0.01 以下 |
| 房间正常说话 | 0.05-0.15 |
| 拍手、关门 | 0.3 以上 |

只有声音、画面没变也会触发；触发消息里会写明"是画面变了还是有声音"。

录出来的 wav 用标准库 `wave` + `array` 算 RMS，不需要任何解码库。

## 四点半、别把同一句话说两遍

每次触发时，提示里会附上**它最近说过的三句话**，并明确"没有新内容就别重复"。

历史是从日志里读回来的（不是内存变量），所以进程重启、手机重启之后它仍然记得上一句说过什么。

## 四点半多、把模型密钥放好

手机不会替你记住密钥，每次开新会话都要重新加载。写一个文件：

```bash
echo 'export AGNES_API_KEY=sk-你的key' > ~/ppcat-agent/.ppcat-key
source ~/ppcat-agent/.ppcat-key
```

**必须带 `export`**——只写 `AGNES_API_KEY=sk-...` 的话，`source` 之后 shell 里能
`echo` 出来，但 Python 子进程读不到，模型会报 `HTTP 401 未提供令牌`。这个坑很隐蔽：
变量看着是有的，只是没进环境。

密钥是明文的，介意就每次手动 `export` 一遍（不会落盘）。

## 四点九、看得见它（部分可用）

设备模式的输出全是终端日志，隔着屏幕分不清"在跑"和"跑挂了"。做了两个通道：

| 通道 | 状态 |
|---|---|
| 手机通知（`termux-notification`，触发与说话各弹一条） | ✅ 真机验证过 |
| 终端状态脸（`(◕‿◕)` / `(⊙_⊙)` / `(◕‿◕)♪` / `(－_－)`，同一行刷新） | 代码已加，会被日志顶掉，效果一般 |

通知实测能弹：

```
Termux:API · 现在
  ppcat  它有动静了：第 1 次 · 画面变了
  ppcat  它说：哟，你来了。
```

### 踩过的坑：`adb install` 说 Success，包其实不在

第一次装 Termux:API，`adb install -r` 返回 `Success`，但它是**真的没装上**：

```
$ pm path com.termux.api
（空）
$ pm list packages | grep termux
package:com.termux          ← 只有这一个
```

后果很隐蔽：`termux-notification` 命令不存在，`ppcat device` 探测不到通知通道，
一晚上都在查代码。相机和喇叭当时是好的，所以没人怀疑安装。

**判据不是 install 的输出，是 `pm path <分包名>`。** 装完立刻验一次：

```bash
adb shell pm path com.termux.api   # 必须打印出 base.apk 路径
```

重装之后通知立刻就好了。授予权限也是一步：

```bash
adb shell pm grant com.termux.api android.permission.POST_NOTIFICATIONS
adb shell pm grant com.termux.api android.permission.CAMERA
adb shell pm grant com.termux.api android.permission.RECORD_AUDIO
```

## 四点九五、给它一张脸

终端日志是给修程序的人看的。想跟它相处，屏幕得是一张脸。

```bash
python3 -m ppcat.cli device --face-port 8790
```

在 Termux 里跑这一条就行：它会**自己把浏览器打开到那张脸**，你不用输地址。
浏览器起来后点一下屏幕全屏，Termux 退到后台继续跑。

（不在手机上跑时，它会打印地址，自己用浏览器打开。）

### 摄像头用前置

`termux-camera-photo -c 1` 是前置，`-c 0` 是后置。默认用**前置**，
这样摄像头和屏幕在同一侧——"它看着你"这句话才成立。前置拍不到时自动退回后置。

怎么确认自己的机器：

```bash
termux-camera-info | grep -E '(id|facing).:'
#   "id": "0", "facing": "back",
#   "id": "1", "facing": "front"
```

| 状态 | 脸长什么样 |
|---|---|
| standby | 眼睛圆，嘴是笑弧，慢慢眨眼 |
| looking | 眼睛放大一圈，嘴变成小 O，**眼睛看向有动静的那一边** |
| thinking | 眼睛微微上抬、缩小，嘴不动 |
| speaking | 嘴一张一合（暖黄色），**节奏跟着字数走**，下面浮出它说的话 |
| quiet | 眼睛眯成两条缝，嘴是细线 |
| happy | 眼睛弯成两道暖黄的月牙，嘴咧开——点一下屏幕就是 |

### 眼睛怎么知道该看哪边

没有图像库，也没为了一个眼神引进一个。用的是**前后两帧 16×16 灰度的差异重心**：

- 人在左边动 → 差异集中在左边 → 眼睛往左
- 画面几乎没动（差异总和 < 600）→ 退回亮度重心，只表示"哪半边有东西"
- 算不出来 → 返回 None，眼睛不动。**乱瞟比不看更像坏了**

解码器用 ffmpeg（Termux 上装的那个）或 ImageMagick 的 convert（桌面常先有它），
都没有就自动关掉视线，其它功能照常。

### 嘴型为什么跟字数走

一句话 5 个字和 30 个字，嘴动得一样快会显得假。前端拿文本长度算音节数，
再把 CSS 动画周期调到 90-240ms 之间——长句子嘴张合得久一点。

### 摸头

点屏幕 → 眼睛弯成月牙、变暖色、字幕显示「（蹭了一下）」，2.5 秒后回到
它本来的状态。这期间不看后端状态，不然刚摸完就被覆盖回去了。

顺手也借用这个手势触发全屏（安卓浏览器要求全屏必须由用户手势发起）。

全在一个 HTML 文件里，纯 CSS 画，零依赖。想改颜色就改 `--glow`，
想加表情就往 `body.xxx` 里加一条规则——不用碰 Python。

点屏幕会请求全屏（安卓浏览器必须由用户手势触发，这是系统规定）。

## 四点九七、反应速度：慢在哪、调了什么

第一次用会觉得"它反应慢"。拆开看，延迟来自四段：

| 段 | 原来 | 现在 | 说明 |
|---|---|---|---|
| 看一次画面的间隔 | 8 秒 | **2 秒** | 最大的浪费——最坏要等一整轮才拍下一张 |
| 说话后冷却 | 30 秒 | **12 秒** | 冷却期间再怎么动都不回应 |
| 每轮录音 | 固定 2 秒 | **不录了**（画面变了就不听） | 画面已经变了，听声音没意义 |
| 图片大小 | 640 宽 | **480 宽** | 上传小一半，模型看得清就够 |
| 模型调用 | 3-4 秒 | 3-4 秒 | **这段改不动**，是云端 |

最要紧的是第一条：原来 `--interval 8` 意味着有人走过来，它可能要 8 秒后才看见。
现在默认 2 秒。

第二要紧的是录音：原来的循环每轮都录 2 秒再判断，而画面变化明明当场就知道。
现在顺序改成"先比画面，变了就直接处理；画面没动才去听声音"。

**模型那 3-4 秒是硬延迟**，除非换本地小模型或者更快的接口，否则"看见 → 说话"
最快也要 3 秒左右。想要更快的反馈，靠的是脸上立刻变表情——`LOOKING` 在调模型
之前就显示出来了，所以看起来不像卡住。

`--interval` 可以再往下调，代价是耗电和发热：

```bash
ppcat device --face-port 8790 --interval 1 --cooldown 6
```

跑完会打印**最慢一轮**用了几秒，方便判断到底是哪段慢：

```
[device] 看了 42 帧，触发 5 次，失败 0 次，最慢一轮 4.2s
```

## 四点九八、跟它说话

它不只能"看见变化就开口"，还能对话。两个入口，都在那张脸上：

| 入口 | 怎么用 | 依赖 |
|---|---|---|
| **打字** | 脸底部输入框，回车发送 | 无 |
| **说话** | 点 🎤，讲完自动识别成文字 | 浏览器自带的语音识别 |

语音用的是 **Chrome 的 Web Speech API**（`webkitSpeechRecognition`）——
不花钱、不要 key、不用装东西。浏览器不支持就把按钮藏起来，打字永远能兜底。

### 语音聊天还差什么：一个识别服务

"说话 → 它听懂 → 回答"里，前三步都有，缺的是**把录音变成文字**。

代码已经铺好了，三条路任选：

```bash
# 1. 云端（最准，要 key）
ppcat device --asr openai \
  --asr-base-url https://api.xxx.com/v1 --asr-model whisper-1 --asr-key-env MY_ASR_KEY

# 2. 本地命令（whisper.cpp 这种，stdout 是文字）
ppcat device --asr command --asr-cmd "whisper-cli -m models/ggml-tiny.bin -f {wav}"

# 3. 不接（默认）——行为跟以前完全一样，只算响度
ppcat device
```

接上之后，听到的话会进提示词：

```
有人说了句话，你听见的是：「你在看什么」。先回应这句话，再看画面。
```

识别失败、命令不存在、网络不通——一律返回空字符串，退回"只算响度"的
老行为，不会让设备停下来。

### 为什么"它不理我"：钥匙名字对不上

手机上折腾了几天的故障，最后定在这里：`.ppcat-key` 里写的是

```
export AGNES_API_KEY=sk-...
```

而启动命令要的是 `--api-key-env MIMO_API_KEY`。变量是空的 → 请求头里没有 key →
接口回 `401 invalid_key`。**它听懂了（`text` 有值），但一个字也说不出来（`spoke` 恒为 0）。**

这种故障和"麦克风没听见"在现象上完全一样，所以 `phone-check.sh` 现在会先把
`.ppcat-key` 里**实际声明了哪些变量**列出来，再逐把钥匙去试网关。

2026-12-07 用真实 key 把两个网关都试过：

| 网关 | 钥匙 | 聊天 | TTS |
|---|---|---|---|
| `token-plan-cn.xiaomimimo.com/v1` | `XIAOMI_TOKEN_PLAN_CN_API_KEY` | **通** | **通** |
| `api.xiaomimimo.com/v1` | `MIMO_API_KEY` | 402 余额不足 | **通** |

所以手机上只要一行：

```
echo 'export XIAOMI_TOKEN_PLAN_CN_API_KEY=你的key' >> ~/ppcat-agent/.ppcat-key
```

两把钥匙都有时，`phone-start.sh` 会自己分开用：脑子走 token-plan，嗓子走直连
（直连那扇门的 TTS 通，聊天才要钱）。

### 语音识别：MiMo 也有，但形状不一样

`mimo-v2.5-asr` 在两个网关的模型列表里都有，但它不是 OpenAI 的
`/audio/transcriptions` 形状（是把音频当 `input_audio` 塞进消息里），
所以现在的 `--asr openai` 直接指过去不能用，得单独写一条适配。
在那之前，`--asr command` 或别的识别服务照旧可用。


### 后端怎么处理你说的话

打字比"画面变了"优先。设备循环每轮先看一眼有没有排队的话：

```
你说：你在看什么
[device] 你说：你在看什么
（它回一句）
```

这时不拍照、不比对画面——就是一句普通的对话。它照样有工具（speak / look / wait），
所以回你话的时候也可以顺带转头。

## 四点九九、声音和性格（屏幕右上角那个齿轮）

点右上角 ⚙ 打开设置面板：

| 项 | 范围 | 默认 | 说明 |
|---|---|---|---|
| 音高 | 0.8–2.0 | **1.5** | 1.0 是原声；1.4-1.6 像小孩，再高就像快进 |
| 语速 | 0.6–1.4 | **0.95** | 小孩说话比大人稍慢 |
| 话多话少 | 克制 / 正常 / 话痨 | 正常 | 改的是提示词，不是代码 |

改完立刻生效，不用重启——每次开口前都会重读一遍设置文件。文件在
`<工作区>/.ppcat/device.json`，删掉就回到默认。

### 声音怎么变"小女孩"

手机上的 TTS 是系统引擎，音色由它决定。我们能做的是：

```bash
termux-tts-speak -p 1.5 -r 0.95      # 音高 +50%，语速稍慢
```

想要更自然的童声，得换 TTS 引擎——系统设置里装一个中文 TTS（讯飞、火山、
Google TTS 都行），Termux 用 `-e <引擎包名>` 指定。**这件事在界面上做不了**，
因为 Termux:API 没有"列出声色"的接口。

### 话痨是怎么实现的

不是加快触发频率，是改它判断"值不值得说话"的标准：

- **克制**：只有人、新东西、明显动静才开口
- **正常**：同上，但话里带点自己的看法
- **话痨**：除非真什么都没发生，都可以说一句

第三代那行提示词是：
> 除非真的什么都没发生，否则都可以说一句；看到什么、想到什么都可以讲

### 中文走 stdin，不走命令行

原来 `termux-tts-speak {text}` 把话塞进命令行，中文标点在 shell 里会打架。
现在参数（`-p` `-r`）放命令行，正文从 stdin 进——和通知那条路的做法一致。

## 五、手机版的三个真相

**1. 息屏后相机可能不可用。** 看机型：有的系统允许后台调用 Camera2，有的直接拒绝。
两个办法：

- 设置里开「充电时屏幕常亮」，把亮度调到最低
- 接受它只在亮屏时看（当个"白天的小机器人"）

**2. 发烫是正常的。** 相机 + 常驻 Python 进程，一小时就温热，两三个小时会烫。
配个手机散热背夹（二三十块），或者每跑两小时歇一会儿。电池长期满电高温会鼓包，
夏天尤其要注意。

**3. 会被系统杀掉。** `termux-wake-lock` 只是申请 CPU 唤醒锁，还要在系统设置里
给 Termux 关掉「电池优化」，否则熄屏一段时间照样被清掉。被杀了就重跑。

## 六、故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| `termux-camera-photo: not found` | 没装 Termux:API App | 去 F-Droid 装那个 App，再 `pkg install termux-api` |
| 拍出来的图是黑的 | 相机被别的 App 占用，或权限被拒 | 关掉其他相机 App；在系统设置里给 Termux 相机权限 |
| 说话没声音 | `termux-tts-speak` 没装/系统 TTS 引擎缺失 | 系统设置里装一个中文 TTS 引擎 |
| 跑一会儿就没反应了 | 被系统杀后台 | `termux-wake-lock` + 关电池优化 |
| `ppcat: command not found` | 没有装，或用的是 `python3 -m ppcat.cli` | 用完整命令 |
| 舵机不动 | IP 变了、ESP32 没通电、不在同一个 WiFi | `python3 scripts/servo-tcp.py 30 --host <IP>` 单独试 |
| 手机重启后要重来 | 唤醒锁和进程都不在了 | 把启动命令写进 `~/.bashrc`，或装 Termux:Boot（同样来自 F-Droid） |
| `HTTP 401 未提供令牌` | `.ppcat-key` 里少了 `export` | 改成 `export AGNES_API_KEY=...`，重新 `source` |
| `ffmpeg: cannot locate symbol` | Termux 包版本不一致 | `pkg upgrade -y libc++`（遇到配置冲突一路按 N 保留你改过的源） |

## 七、和树莓派版的差别

| | 手机版 | 树莓派版 |
|---|---|---|
| 摄像头/喇叭/屏幕 | 自带 | 都要买 |
| 常开 | 会烫、会被杀 | 1-2 W，常温 |
| 舵机 | 只能 WiFi | 可以 USB 串口 |
| 成本 | 60-90 元 | 350-450 元 |
| 适合 | 先验证 | 长期摆着 |

先用手机版确认"这东西有意思"，再决定要不要为"常开不烫"花那 400 块。
