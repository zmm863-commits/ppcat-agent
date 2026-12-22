# ppcat agent

**一个最小、零依赖、能跑在任何地方的 agent 内核。**

它现在是**毛坯房**：结构是好的，能住人，但没什么家具。

**家具由大家一起添。** 你加一个插件、修一个 bug、写一份文档，别人就能直接用上。

---

## 它现在是什么

内核四文件（事件/日志/循环/预算）**1,862 行**，整个包 **13,168 行**（`find ppcat -name '*.py' | xargs wc -l` 可复现），**只用 Python 标准库**，Python 3.9 起。

| 已经有 | 还没有（等你来加） |
|---|---|
| 读写文件、执行命令 | 内置联网搜索（可先接 MCP server） |
| 会话记录，能回放到任意一步，也能导出成一页 HTML 复盘 | 多 agent 协作 |
| Web 界面（浏览器里用），审批在浏览器里点 | 插件市场 |
| 插件系统（加工具/命令/界面） | 消息图表渲染 |
| 接 MCP 服务器（`--mcp NAME=COMMAND` 或 `NAME=URL`）：stdio 与 Streamable HTTP 都行，社区的搜索/数据库/浏览器/GitHub 工具直接可用 | 向量检索（同一个入口） |
| 读工作区根的 `AGENTS.md`（6 万+ 项目在用的项目约定格式） | 更多模型适配 |
| 审批门（危险操作要确认），终端和浏览器都能用 | 本地视觉识别（需联网多模态） |
| 外部副作用账本：续跑不重复打出去，未闭合的窗口如实报未知 | 沙箱（现在插件与 agent 同权限，只能靠审） |
| 装插件前能审：`permissions` 翻成人话、`ctx.add_tool` 登记用具名列出、出进程的动作点名 | 真正的隔离（bwrap/容器，跨平台分叉大） |
| 任务总账：每轮成本落进日志；`--max-cost` 或 `ppcat.toml` 的 `max_cost` 到点就停（CLI 和 Web 都吃） | 知识回流（执行产出的结论回到 skills） |
| 内置只读搜索：`glob`（按路径找文件）与 `grep`（正则搜内容，带上下文/大小写/include） | 识别固件自动切换（要手动烧 bin） |
| `todo_write`：多步任务先列清单，清单留在对话记录里 | |
| 自定义提示词命令：`.ppcat/commands/<名字>.md`，`/名字 参数` 展开后发给模型 | |
| `ppcat run --json` 输出一个结果对象、`--json-stream` 逐事件 NDJSON（最后一条是 `result`）；`ppcat resume --last` 续最近一个会话 | |
| 检查点/回退：`write_file`/`edit` 每次改前留一版，`ppcat restore` 退回会话开始前或第 K 次写入之前（`--to`），可 `--list` / `--purge` | |
| `@文件` 引用：`@src/app.py` 或行号范围 `@src/app.py:10-20` / `:10` / `:10-`，内容附在消息后面一起给模型（邮箱里的 `@` 不误触；目录/越界/二进制/超大跳过并说明） | |
| 只读子 agent：`delegate` 工具把「找东西 / 看代码」交给只读小循环，答案回父；子日志单独落盘、用量并入父账，失败也记账；`--delegate-persona` 换子提示、`--no-delegate` 关 | |
| plan 只读模式：`--plan` 只给只读工具（读/搜/清单/子 agent），写入、shell、插件、MCP 全被拒；先出计划不动手 | |
| 改完一条命令提交（`ppcat commit`） | 发布到 PyPI |
| 设备模式：相机触发 + 会说会转头（`ppcat device`） | |
| 接 XR-ESP32S3 视觉模块：板端识别（人脸/颜色/二维码）直接进提示词、车体能走能转（`ppcat/xr.py`） | |

它不做全能助手。它做的是一件事：**让你有一个读得完、改得动、改完能传回来的底座。**

能跑在：Linux、Windows、Android（Termux）——**这三条有证据**：Linux/Windows 在 CI 里跑
（两个 Python 版本 + Windows 的锁实现），Termux 有真机记录。macOS 与树莓派**目前没有
验证证据**，理论上应该能跑（纯标准库），但别把它当承诺：见 [docs/portability.md](docs/portability.md)。

---

## 它的特性：十三条，每条都能验证

不是功能清单，是**设计上的选择**。每一条你都可以自己跑一遍确认。

### 1. 日志是唯一真相

模型收到的每一个请求，都能从会话日志里重新拼出来。

```bash
ppcat replay <会话文件>        # 逐条看它每一步做了什么
```

很多框架在内存里维护对话历史，崩溃就没了。这里的日志是**唯一**数据源，所以能回放、能审计、能重算成本。

### 2. 崩溃能精确续跑，且不重复外部副作用

工具调用**先写进日志再执行**。断电之后，它知道哪个调用声明了但没结果，只重跑那一个，不重跑整轮。

重跑一个读操作是免费的，重跑一个写操作是无害的，**重跑一个已经打出去的动作是二次下单**。
所以工具分三档（`none` 只读 / `idempotent` 同参数同结果 / `external` **重跑不安全**——
既包括真的打出去了，也包括本地追加式写入这种「跑两次会多一份」的情况），
`external` 的调用会开一个两阶段的账本窗口：

| 账本里有什么 | 续跑时怎么办 |
|---|---|
| 什么都没有 | 没开始过，正常执行 |
| 只有 `begin` | 可能已经打出去了 → **不重跑**，把这个"状态未知"如实告诉模型 |
| `done` + 结果 | 已经发生过 → 直接回放当时的结果，不碰外部世界 |

窗口里的那一次崩溃，正是「我们可能重复了，而且我们知道自己可能重复了」和
「我们可能重复了，但没人知道」之间的区别。`--rerun-unknown` 是明确要求重跑时的口子，
只在你知道对方能去重时才用。`ppcat report` 会数出回放了几次、有几处状态未知。

### 3. 零依赖，跑得动在任何地方

内核只 import Python 标准库。**没有 requests、没有 pydantic、没有 openai SDK。**

- Python **3.9 起**（不是 3.11）
- Windows 可用，但 `bash` 工具走 `cmd.exe`：`grep`/`sed`/`find` 不存在，
  system prompt 会自动带上这条提醒。要 Unix 工具请用 WSL。
  文件搜索不用靠 shell：内置 `glob` / `grep` 是纯 Python，两个平台一个样
- 树莓派、Android/Termux、Windows、内网离线机器、没有 pip 的容器
- `ppcat doctor` 一条命令告诉你这台机器能跑什么

### 4. 内核不可变，其余皆插件

只有四个文件是"内核"：事件、日志、循环、预算。**其他一切都能被插件替换或扩展**：

| 插件能改 | 接口 |
|---|---|
| 加工具 | `ctx.add_tool()` |
| 加斜杠命令（不经过模型） | `ctx.add_command()` |
| 加界面面板 | `plugin.toml` 里的 `ui` |
| 改人设 | `ctx.add_persona_line()` |
| 拦截调用 | `ctx.add_before_tool()` |
| 改写结果（打码等） | `ctx.add_after_tool()` |

### 5. 对话中就能给自己加能力

你说"以后我说'记一下'就存到 notes/"，它当场写插件、装好、**同一轮对话里就能用**，不用重启。

```bash
ppcat run "做一个插件，把文本转成大写"
```

### 6. 有门锁

```bash
ppcat run "..." --deny-tool bash        # 这个工具彻底不许用
ppcat run "..." --block-dangerous       # 拦常见删除/格式化拼写（rm -rf、rd /s、Remove-Item -r …）
ppcat run "..." --trust-config          # 允许上级目录的配置执行 check / env_file / skills
ppcat run "..." --confirm-tool edit     # 用之前问一声（终端里是 [y/N]，浏览器里是弹窗）
ppcat run "..." --json                  # 结束时打印一个 JSON 对象（text/stop_reason/steps/cost/log），不流式输出
ppcat run "..." --json-stream           # 每个事件一行 NDJSON（text/tool_call/tool_result/…/result），适合管道消费
ppcat run "..." --plan                  # 只读 plan 模式：只读/搜/清单/子 agent，写入和 shell 全被拒
ppcat resume --last "按计划动手"          # 去掉 --plan 续跑，恢复写入
ppcat resume --last "继续"               # 续本工作区最近一个会话（不用手抄日志路径）
```

**给 agent 改代码时，建议再加两个开关**：

```bash
ppcat run "..." --block-dangerous --require-changes
```

前者拦 `git checkout -- .` / `git reset --hard` 这类**会把它自己的工作撤掉**的命令，
后者在"本轮一个文件都没改"时直接判失败。详见 [docs/governance.md](docs/governance.md)、多人协作时的冲突治理见 [docs/collaboration.md](docs/collaboration.md)，不能从代码读出的决定记在 [docs/decisions/](docs/decisions/)。

插件也可以注册拦截规则。**策略在前，插件在后**——插件只能比策略更严，不能更松。

### 7. 改完能传回来

```bash
ppcat commit                    # 自动生成提交信息，只提交已跟踪文件
ppcat commit --all              # 连新文件一起
ppcat commit --dry              # 只预览，不动仓库
ppcat replay 会话.jsonl --html 复盘.html   # 这一轮花了多少、调了什么，一页看完
```

`commit` 不会 push——推不推是人决定的事。`replay --html` 生成的是单文件、
零依赖、能直接发给别人看的页面。

### 8. 协议是独立的，别人可以用任何语言实现

内核里真正与语言无关的部分（事件格式、日志读法、终止语义）被抽成了
[agentlog v1](protocol/README.md)，Apache-2.0 许可，与产品解耦。

已经有一份 **Node 实现**，跑同一套一致性测试。你写 Rust / C / MicroPython 的版本，欢迎提 PR。

### 9. 可以当一台小机器人跑

```bash
ppcat device --interval 5 --cooldown 30
# 没接相机时走模拟：每 5 秒生成一帧，画面变了就跑一轮，日志完整
ppcat device --camera 'termux-camera-photo -c 0 {out}' --speak 'termux-tts-speak {text}'
ppcat device --unit > /tmp/ppcat-device.service    # 生成 systemd unit，开机自启
```

相机、扬声器、舵机都是**命令**（用 `{out}` / `{text}` / `{angle}` 占位），不是驱动。
买什么、怎么接线见 [docs/robot-bom.md](docs/robot-bom.md)，
手机版步骤见 [docs/robot-termux.md](docs/robot-termux.md)，
搬到树莓派要换什么见 [docs/robot-porting.md](docs/robot-porting.md)，
舵机固件在 [examples/robot-esp32/](examples/robot-esp32/)（串口版 + WiFi 版）。
安卓（Termux）、树莓派、笔记本各用各的工具，不用为哪个平台写绑定。

**接上 XR-ESP32S3 视觉模块，它就有了眼睛、判断和腿**（[ppcat/xr.py](ppcat/xr.py)）：

```bash
# 眼睛：从模块的 MJPEG 流抓帧（auto = 自动探测 /capture 或 :81/stream）
# 判断：识别结果从串口进来，板端算好的事实直接写进提示词
# 腿：  小车底盘 TCP 2001 的五字节帧，look 的角度会翻成转向脉冲
ppcat device --esp32 auto \
             --esp32-serial /dev/ttyUSB0 \
             --esp32-control 192.168.4.1:2001
```

三个口各自独立，配哪个用哪个：只给 `--esp32` 就是"模块当摄像头"；再给
`--esp32-serial`，"读到二维码 xiaorgeek"这类板端识别结果会以**事实**身份
进提示词（模型不用再看图猜画面里有没有人）；再给 `--esp32-control`，动作层
多一个 `move` 工具，机器人能走过去看。识别结果自己也是触发源：人站着不动、
画面字节没变，"人脸从无到有"照样跑一轮。

画面变化时把图交给模型，模型决定说一句、转个头、还是什么都不做——
三种结果都进日志，事后能回放"它当时看到的是什么"。

**嗓子可以换成带语气的那种。** 系统自带的 `termux-tts-speak` 是一句一句平着念；
MiMo-V2.5-TTS 是**指令式**的——先写"该怎么读"，再给要读的那句：

```bash
export MIMO_API_KEY=...
ppcat device --tts mimo --tts-voice 冰糖 \
  --tts-style '自然、亲切、口语化，语速偏慢，别像在朗读'
```

同一句话会缓存，不会重复花钱。**TTS 没配好时自动落回 `--speak`**——
嗓子配不上不该让机器人失声，那句话也不能被吞掉。

### 10. 成本是可见的

```bash
ppcat report .ppcat/sessions     # 每轮多少 token、哪一步最贵、有没有压缩
```

token 估算是按中英文分别标定的（中文 0.595 token/字，ASCII 0.226 token/字符），不是拍脑袋。

### 11. 改坏了能退回去（检查点）

```bash
ppcat run "重构 src 目录"        # write_file / edit 每次改文件前留一版
ppcat restore --last --list      # 看这次会话的快照时间线（seq / 文件 / 写入前状态）
ppcat restore --last --dry-run   # 先看会做什么（不动文件）
ppcat restore --last             # 退回这次会话开始前
ppcat restore --last --to 3      # 退回第 3 次文件写入之前（会话中间的某一步）
ppcat restore <会话日志> --path src/app.py   # 只恢复一个文件
ppcat restore --last --purge     # 删掉这次会话的快照目录
```

- 快照在 `.ppcat/checkpoints/<会话>/files/<seq>/`：**每次写入前各留一版**，manifest 一行一条
  （`seq` / 文件 / 写入前是否存在 / 备份 / sha256），带校验，校验不过就拒绝覆盖、如实报错。
  不带 `--to` 时每个文件回到会话开始前（会话新建的文件删掉）；`--to K` 是「回到第 K 次写入之前」——
  对每个文件撤销它在第 K 次及之后的第一次写入，第 K 次之后没被碰过的文件不动。
- 范围写清楚：只覆盖**声明了写入路径**的工具（内置 `write_file` / `edit`）。`bash`、MCP 与插件工具
  改过的文件不在快照里；单文件超过 2MB、或单会话快照总量超过 20MB 记成 skipped 不复制，`restore`
  会逐条说明哪些没带回来。
- 默认开启；`--no-checkpoint` 或 `ppcat.toml` 里 `checkpoint = false` 关掉。会话日志放在
  `<工作区>/.ppcat/sessions/` 时 `restore` 会从日志位置推出工作区；隔离会话（`isolate_sessions`）
  也会自动用它的隔离目录。旧版（0.11.0）检查点只有每文件会话前一份，仍能恢复、序号按行序补。

### 12. 先让只读小助手去找，再自己动手

```bash
ppcat run "这个项目里配置是在哪解析的？先找清楚再改"   # 模型可自行把探索交给 delegate
ppcat run "..." --no-delegate                          # 关掉子 agent
```

- `delegate` 是**只读**子任务：子 agent 只有 `read_file` / `list_dir` / `glob` / `grep` 四件工具，
  不能改文件、不能跑 shell、不能用插件/MCP、也不能再派子 agent（不递归）。
- 它有自己的日志（`.ppcat/sessions/<父会话>.delegates/001.jsonl`，普通会话格式）和独立上下文，
  只拿到你给的那一个问题；父日志记下调用、答案与子日志路径。子 agent 的事件会以 `subagent` 事件
  转到父的事件流（`--json-stream` 里是 `{"type": "subagent", "data": {"task", "event", "data", "log"}}`；
  普通终端静默、Web 忽略未知 kind），细节在子日志。
- **同一份预算**：子用父的 provider、取消令牌、剩余 `max_cost` 与同一套价格；子完成后的 token 数、
  工具调用数与花费都并进父的总账，`--max-cost` 与 `ppcat report` 覆盖两个循环。**失败也记账**：
  子中途出错时，子日志 `loop.end` 里已记下花掉的 token，父先收下这笔再把错误交给模型。
- 同一批工具调用里可以并发两个 `delegate`：各自子日志按 `001`、`002` 编号，父的计数用锁保护。
- 子任务最多 8 步、不做自动摘要；子提示默认是「只读探索：给出简洁答案并引用文件/行号」。
  `--delegate-persona TEXT` 或 `ppcat.toml` 的 `delegate_persona = "…"` 可换成你自己的（子工具集不变，仍是只读四件）。
- `--no-delegate` 或 `ppcat.toml` 里的 `delegate = false` 可全局关掉。

### 13. 先只看不动手（plan 模式）

```bash
ppcat run "这个项目要怎么改？先给个计划" --plan   # 只读探索，产出分步计划
ppcat resume --last "按计划动手"                  # 去掉 --plan 续跑，恢复写入
```

- `--plan` 装的是**只读工具白名单**：`read_file` / `list_dir` / `glob` / `grep` / `todo_write` /
  `load_tools` / `load_skill` / `list_plugins` / `delegate`。`write_file` / `edit` / `bash`、
  插件工具与 MCP 工具都会得到 `BLOCKED: 工具 … 不在允许列表里`。白名单是穷举式的，所以后来
  注册的插件/MCP 工具默认也被拒绝，不会因为漏项而放行。
- 本次运行的日志会多一条 `origin: "engine:plan"` 的引擎提示（告诉模型"只查不改、先给分步计划"），
  用户消息带 `plan: true`——重放时能看到模型当时确实知道这是只读运行。
- 与你已有的 `--deny-tool` / `--confirm-tool` / `--block-dangerous` 叠加：deny 优先；`--plan`
  只作用于 `run` / `resume`，`ppcat resume` 不带 `--plan` 就解除只读，正常动手。
- 边界：Web 端（`ppcat web`）没有每轮的 plan 开关；MCP 的只读服务器、插件的只读工具也不在白名单里
  （安全优先，真要用可先不开 `--plan`）。

---

## 它刻意不做什么

说清楚边界，省得你装了才发现不对：

- **不做全能助手** —— 没有联网搜索、没有代码执行沙箱、没有内置知识库
- **不做多 agent 编排** —— 没有跨会话协作 / 角色编排；只有一个只读的 `delegate` 子任务（默认开，`--no-delegate` 关）
- **不做插件市场** —— 插件是 GitHub 上的 PR，审核制，不搞自动发布
- **不做图形化配置** —— 一个 `ppcat.toml` 加一个设置页，够了

**它做的是底座。** 上面那些应该由插件和贡献者来做——这正是这个项目想让大家一起干的事。

---

## 一、安装

### 方式 A：从源码直接跑（不安装，最快）

```bash
git clone https://github.com/zmm863-commits/ppcat-agent.git
cd ppcat-agent
python3 -m ppcat.cli run "看看这个目录"
```

> 在**信任的目录**里跑。`ppcat.toml` 里的 `check` 会在工作结束时执行一条 shell 命令，
> 而配置文件是从当前目录往上找的——别人仓库里的那份也在其中。
> 上级目录里的配置不会执行 `check / env_file / skills`，要用就加 `--trust-config`。

不需要 pip、不需要联网装依赖。

### 方式 B：用 pip 从 GitHub 安装

```bash
pip install git+https://github.com/zmm863-commits/ppcat-agent.git
ppcat --version
```

### 方式 C：克隆后本地安装

```bash
git clone https://github.com/zmm863-commits/ppcat-agent.git
cd ppcat-agent
pip install .
ppcat --version
```

### 装完先跑这三步

```bash
mkdir my-agent && cd my-agent
ppcat init .                        # 生成 ppcat.toml 和一个示例技能
ppcat run "看看这个项目是干什么的"    # 内置演示模型，不需要任何 API key
ppcat doctor                        # 这台机器能跑什么，一句话说清
```

**第一次不用配置任何东西。** 想接真模型时改 `ppcat.toml`，或者浏览器里点右上角 ⚙。

```bash
ppcat web                          # 浏览器里用，默认 8791
```

---

## 两个入口：终端和浏览器

同一个内核，两个壳。用哪个都行。

### 终端

![终端](https://raw.githubusercontent.com/zmm863-commits/ppcat-agent/main/docs/screenshot-cli.png)

```bash
ppcat doctor                          # 这台机器能跑什么
ppcat run "看看这个项目是干什么的"     # 跑一轮
ppcat run "讲讲 @src/app.py"           # @文件引用：把文件内容附在消息后面（最多 5 个、单文件 64KB、总 200KB）
ppcat run "看看 @src/app.py:10-20"     # @行号范围：:10 单行、:10-20 几行、:10- 到末尾（大于 4MB 的文件不扫范围）
ppcat replay <会话文件>                # 回放它每一步
```

### 浏览器

```bash
ppcat web
```

然后打开 **<http://127.0.0.1:8791>** 就能用（默认端口 8791，改端口加 `--port`）。

![Web 界面](https://raw.githubusercontent.com/zmm863-commits/ppcat-agent/main/docs/screenshot-web.png)

界面上有什么：

| 位置 | 作用 |
|---|---|
| 中间 | 对话。它每次调工具都会显示成一条记录 |
| 右上 `⚙ 设置` | 换模型、填 API key、开关审批门 |
| 右侧 `产物` | 它写过的文件，点一下就能预览 |
| 右侧 `插件` | 已装的插件，带界面的点开就用 |
| 右侧 `会话` | 历史会话，点一条接着聊 |
| 输入框左边回形针 | 上传文件（也可以直接把文件拖进来） |
| 输入 `/help` | 看有哪些命令 |

**默认只监听本机**（`127.0.0.1`），别人打不开。

想让局域网里的同事也能用：

```bash
ppcat web --host 0.0.0.0 --token 你的口令
```

它会打印一个带口令的地址，例如 `http://192.168.1.20:8791/#t=你的口令`，把整条发给对方即可。
口令放在 `#` 之后（fragment），**浏览器不会把它发给服务器**，所以不会进访问日志；
页面打开后会立即换成一个 HttpOnly cookie，并从地址栏抹掉。
**不给 `--token` 时会自动生成一个并打印出来**——绑到外网地址时这是强制的，因为没有口令等于把这台机器的 shell 交出去。

换端口：`ppcat web --port 9000`。

## 二、改它

三种改法，从易到难。**建议从第 2 种开始**——那是这个项目最想要的那种贡献。

### 改法 0：写一份 AGENTS.md（不写代码）

在工作区根目录放一个 `AGENTS.md`——社区里六万多个项目用它告诉**任何** coding agent
这个项目怎么干活：装依赖的命令、跑测试的命令、代码风格、什么别动。
ppcat 在**创建会话时**把它注入系统提示；改它只影响下一个会话（旧会话的提示词是当时的事实）。
嫌约定太长就拆成 skills（按需加载，不占每次请求）。

### 改法 0.5：写一条自定义命令（不写代码）

在 `.ppcat/commands/<名字>.md` 写一个提示词模板；运行 `ppcat run "/名字 参数"` 时，
`$ARGUMENTS` 会替换成参数、`$1`…`$9` 是空白分隔的词，展开后的内容作为用户消息发给模型
（写入日志时还记了 `command` 字段）。它只是文本——**不会**执行任何代码；
要直接执行的命令请写插件（`ctx.add_command`）。

```markdown
---
description: 审查一段改动
argument-hint: <path or pattern>
---
先看 correctness 再看风格。只报发现的问题，不要总结。目标：$ARGUMENTS
```

`ppcat commands` 列出当前工作区的自定义命令。

### 改法 1：改配置（不写代码）

打开 `ppcat.toml`：

```toml
[agent]
provider = "openai"
model    = "你的模型"
base_url = "https://..."
api_key_env = "你的环境变量名"
persona  = "你希望它是什么样的人"
```

### 改法 2：写一个插件（推荐，10 分钟）

插件就是一个文件夹，里面两个文件。

**第一步**，建目录：

```bash
mkdir -p plugins/my-tool
```

**第二步**，写 `plugins/my-tool/plugin.toml`：

```toml
[plugin]
name = "my-tool"
version = "0.1.0"
description = "我的第一个插件"
entry = "plugin.py"
permissions = []
```

**第三步**，写 `plugins/my-tool/plugin.py`：

```python
def register(ctx):
    def hello(name="世界"):
        return f"你好，{name}！"

    ctx.add_tool(
        name="hello",
        description="跟人打个招呼",
        parameters={
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": [],
        },
        fn=hello,
    )
```

**第四步**，装上并验证：

```bash
ppcat plugin add ./plugins/my-tool     # 安装
ppcat tools --plugin my-tool           # 工具是否注册成功：应该能看到 hello
ppcat tool hello --plugin my-tool --args '{}'   # 真的跑一次，看返回值
```

**装之前先审一遍。** 插件和 agent 在同一个进程里跑，没有沙箱替你挡——所以看的不该是
它"声明"了什么，而是它到底注册了什么：

```bash
ppcat plugin audit ./plugins/my-tool   # 实际注册的工具/命令/钩子 + 一句「等同什么」
ppcat tools --plugin my-tool           # 每个工具的副作用档：none / idempotent / external
```

`audit` 只加载、不安装、不调用任何工具。工具没声明副作用档时一律按 `external`
处理（崩溃续跑时不会被重跑）——默认值选最保守的那个，因为它错了要花你的钱。

插件还能做更多：

| 你想要的 | 用什么 |
|---|---|
| 加一个工具 | `ctx.add_tool(...)` |
| 加一个 `/命令`（不经过模型） | `ctx.add_command(...)` |
| 加一个界面面板 | `plugin.toml` 里写 `ui = "panel.html"` |
| 加一条人设 | `ctx.add_persona_line(...)` |
| 拦截危险操作 | `ctx.add_before_tool(...)` |
| 改写工具结果（打码等） | `ctx.add_after_tool(...)` |

完整说明见 [docs/plugin-registry.md](docs/plugin-registry.md)。
现成的例子在 [examples/plugins/](examples/plugins/)。

### 改法 2.5：接一个 MCP 服务器（不写代码）

社区的工具现在大多以 **MCP server** 的形式发布——搜索、数据库、浏览器、GitHub、笔记……
ppcat 自带一个**零依赖**的 stdio 客户端（JSON-RPC 2.0，协议 `2025-11-25`）：

```bash
ppcat tools --mcp "fetch=uvx mcp-server-fetch"     # 先看它给了什么工具（名字带 mcp_ 前缀）
ppcat run "..." --mcp "fetch=uvx mcp-server-fetch"
```

也可以写进 `ppcat.toml`，每条 `"名字=命令"`：

```toml
mcp = ["fetch=uvx mcp-server-fetch"]
```

- 工具以 `mcp_<服务器>_<工具>` 出现，**一律按 `external`（重跑不安全）处理**：
  崩溃续跑时不会被默默重跑；审批门、`deny_tools` 一样管得住它。
- 服务器起不来只会打印一行 `[mcp] ...` 然后跳过，不会让 `ppcat run` 跑不起来。
- 两种传输都支持：`名字=命令`（stdio，本地子进程）或 `名字=http(s)://...`（Streamable HTTP，
  响应可以是 JSON 或 SSE、`Mcp-Session-Id` 会话、过期自动重新握手重试一次）。
  `ppcat tool mcp_<服务器>_<工具> --mcp ... --args '{}'` 可以不走模型直接试一个 MCP 工具。

### 改法 3：改内核

内核只有四个文件，改之前请先读：

| 文件 | 管什么 |
|---|---|
| `ppcat/events.py` | 事件格式（10 种） |
| `ppcat/log.py` | 从日志重建模型请求 |
| `ppcat/loop.py` | 循环：模型 → 工具 → 模型 |
| `ppcat/budget.py` | token 估算与压缩 |

**能做成插件，就不要改内核。** 这是这个项目最重要的一条约定，理由见下面"共建约定"。

---

## 三、把改动传回来

你的改动怎么让所有人用上？两种方式。

### 方式 A：网页上直接改（最简单，适合改文档、加插件）

1. 打开 <https://github.com/zmm863-commits/ppcat-agent>
2. 点右上角 **Fork**（在你自己的账号下复制一份）
3. 在你的仓库里点 **Add file → Create new file**
4. 文件名填 `examples/plugins/my-tool/plugin.py`，粘贴内容
5. 点 **Commit changes**
6. 回到原仓库，点 **Pull requests → New pull request**，选择你的仓库，提交

### 方式 B：命令行（适合改代码）

```bash
# 1. 先 fork（网页上点 Fork），然后克隆你自己的那份
git clone https://github.com/你的用户名/ppcat-agent.git
cd ppcat-agent

# 2. 开一个分支
git checkout -b add-my-tool

# 3. 改代码 / 加插件
#    ...

# 4. 本地跑测试，确保没弄坏
python3 -m unittest discover -s tests

# 5. 提交并推送
git add .
git commit -m "feat: 加一个 hello 工具插件"
git push origin add-my-tool

# 6. 到 GitHub 上点 "Compare & pull request"
```

### 提交之后会怎样

- **CI 会自动跑**：512 个测试 + 协议一致性 + 三个 Python 版本。红了我这边能看到，会告诉你哪里错了。
- 我看过之后合并。小改动通常很快。
- **不需要签任何协议**：提交 PR 就表示你同意以 MIT 授权你的贡献。

---

## 共建约定

**1. 能做成插件，就别改内核。**

内核改一次，所有人的插件都可能坏。插件加一万个，谁都不受影响。这条是整个项目能持续的前提。

**2. 一个小 PR 比一个大 PR 好合并。**

"加一个天气查询插件" 比 "重构了整个工具系统" 更容易被接受，也更容易被验证。

**3. 测试要过。**

CI 会自动跑。本地先跑一遍 `python3 -m unittest discover -s tests`，省一轮来回。

**4. 说清楚为什么。**

PR 描述里写"这个改动解决什么问题"，比写"改了哪些文件"有用得多。

**5. 改界面必须附截图。**

界面 bug 测试抓不到。曾经改了几行 UI，全部测试都绿，但用户发的消息在界面上
完全不显示——最后靠"截一张图看看"才发现。改前一张、改后一张。

完整流程见 [CONTRIBUTING.md](CONTRIBUTING.md)。

---

## 可以从这里开始

不知道该做什么？这些是真实需要、难度递增的：

| 想法 | 难度 | 改哪里 |
|---|---|---|
| 加一个查天气的插件 | ⭐ | `examples/plugins/` |
| 加一个 SQL 查询插件 | ⭐⭐ | 同上 |
| 给 Web 界面加暗色/亮色切换 | ⭐⭐ | `ppcat/webui.html` |
| 用 Rust 实现一份 agentlog 协议 | ⭐⭐⭐ | `protocol/implementations/` |
| 加一个消息图表渲染器 | ⭐⭐⭐⭐ | 需要先设计接口 |
| 给 Windows 补文件锁 | ⭐⭐⭐⭐ | `ppcat/log.py` |

完整的待办和已知问题见 [TODO.md](TODO.md)，外部审计的核实记录见 [docs/audit-2026-11-30.md](docs/audit-2026-11-30.md)。

---

## 目录

```
ppcat/          内核（事件、日志、循环、预算）+ 壳（CLI、Web）
protocol/       agentlog 协议 v1：规范 + 一致性套件 + 两份实现
examples/       示例插件和技能
docs/           插件规范、审批门、可移植性、发布流程
tests/          512 个测试
bench/          性能基准
```

## 协议：内核之外的另一半

内核里真正与语言无关的东西——**事件格式、日志读法、终止语义**——被抽成了一份独立规范：
[agentlog v1](protocol/README.md)（Apache-2.0）。

意思是：**你可以不用 Python，用任何语言实现同样的内核。** 已经有一份 Node 实现在里面。
如果你写了 Rust / C / MicroPython 的版本，欢迎提 PR。

## 许可

内核 **MIT**：拿去用、改、商用、闭源都行，保留版权声明即可。
协议 **Apache-2.0**：带专利授权，保护实现方。
