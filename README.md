# ppcat agent

[![protocol: agentlog v1](https://img.shields.io/badge/protocol-agentlog%20v1-blue)](https://github.com/zmm863-commits/agentlog)

**内核仓库**：[zmm863-commits/ppcat-agent](https://github.com/zmm863-commits/ppcat-agent)
**协议仓库**：[zmm863-commits/agentlog](https://github.com/zmm863-commits/agentlog)（Apache-2.0，与产品解耦）

> 原名 agentkit，2026-11 改名。**旧名字继续兼容**：`agentkit.toml` 仍会被读取，
> `AGENTKIT_HOME` 仍会被识别，已有的 `.agentkit/sessions` 继续使用（不会迁移、不会分叉）。
> 新项目一律用 `ppcat.toml` 和 `.ppcat/`。

一个零依赖的 Agent 内核：日志优先、技能按需加载、四级压缩、随时能停、崩溃能续。
内核 2,011 行，**只 import Python 标准库** —— 同一份代码跑在笔记本、内网服务器、没有 pip 的容器里。两个壳（CLI、Web）复用它，一行内核代码都不改。

## 协议：把内核变成可移植的资产

内核真正与语言无关的东西只有三样：**事件格式、日志读法、终止语义**。
它们被抽成了 **agentlog 协议**（[protocol/](protocol/README.md)，v1 冻结）。
名字与产品解耦——`ppcat` 只是第一个实现，不是协议的所有者。

```
protocol/
├── README.md                 规范：8 种事件、重建规则、压缩、前向兼容
├── event.schema.json         机器可读的 schema
├── conformance.py            一致性套件（跑参考实现或任何实现）
├── fixtures/                 6 份日志 + 冻结的期望输出
└── implementations/node/     80 行 Node 实现，零共享代码
```

```bash
python3 protocol/conformance.py                          # 自检
python3 protocol/conformance.py --cmd "node replay.js"   # 测别的实现
```

`--cmd` 的实现只要读一份日志、输出一个 JSON 对象就能被验证。
**这就是"覆盖任意硬件"的路**：MCU 上的 C 实现不需要 Python、不需要 HTTP，
只要能读这几十行规则。

## 它能跑在哪

```bash
ppcat doctor        # 这台机器能不能跑、缺什么，一句话说清
```

Python **3.9 起**（不必 3.11）：

| 平台 | 状态 |
|---|---|
| Linux / macOS | 完整 |
| Windows | 可用；`bash` 工具走 `cmd.exe`，system prompt 会自动带上这条提醒 |
| 树莓派 / ARM64 SBC | 可用（3.9/3.10 走内置的 TOML 子集解析） |
| Android / Termux | 可用 |
| MCU（ESP32 等） | **不可用**——没有 Python 运行时。要覆盖这类硬件，得实现同一套事件协议，而不是移植这份代码 |

三条平台差异已经在代码里处理掉了，不再静默失败：

- `time.strftime("%z")` 在部分平台返回空 → 时间戳改用固定格式
- `os.chmod(0600)` 在 Windows 只影响只读位 → 改用 `icacls`，失败时**明说没保护住**
- `shell=True` 在 Windows 落到 `cmd.exe` → 显式选解释器，并把差异写进 system prompt

## 五分钟上手

```bash
pip install ppcat_harness-0.2.0-py3-none-any.whl   # 或者 pip install .
mkdir my-agent && cd my-agent
ppcat init .                    # 生成 ppcat.toml + 一个示例技能
ppcat run "看看这个项目是干什么的"   # 内置脚本模型，不需要任何 key
ppcat report .ppcat/sessions  # 这一轮花了多少
```

`ppcat init` 之后，改 `ppcat.toml` 里的 `[agent]` 就能接真模型：

```toml
[agent]
provider = "openai"
model    = "agnes-2.5-flash"
base_url = "https://api.agnes-ai.cn/v1"
api_key_env = "AGNES_API_KEY"     # 从哪个环境变量读 key
env_file    = "~/.env"            # 或者从一个 KEY=VALUE 文件读
persona     = "你是一个只说验证过的事实的工程助手。"
check       = "python3 -m unittest discover"   # 完成门：退出 0 才算完成
```

优先级：**命令行 > 配置文件 > 内置默认值**。`ppcat run "..." --max-steps 2` 会覆盖配置里的值。

不装包也能跑（源码目录里）：

```bash
cd /root/办公/ppcat
python3 -m ppcat.cli run "..."
python3 -m unittest discover -s tests        # 33 个测试，守不变量而不是功能
python3 bench/token_bench.py                 # 技能按需加载省多少 token
python3 bench/calibrate.py ...               # 用真模型校准 token 估算
python3 bench/validate_estimator.py <log>    # 逐请求核对估算准不准
python3 scripts/build_wheel.py               # 纯标准库打 wheel（本机没有 wheel 包）

python3 -m ppcat.cli run "看看这个工作区"   # 不需要 API Key（脚本 provider）
python3 -m ppcat.cli replay <log.jsonl>    # 把一轮对话完整还原
python3 -m ppcat.cli web --port 8791       # 第二个壳，浏览器打开
python3 -m ppcat.cli report <会话目录>      # 把日志变成使用记录
```

---

## 为什么是这几块

写 Agent 框架，循环只占 5%，剩下 95% 是状态和预算。顺序按"改错了还能不能翻盘"排，不是按"写起来顺不顺"排。

| 顺序 | 模块 | 文件 | 它负责的真相 |
|---|---|---|---|
| 1 | 会话日志 | `log.py` | 唯一真相；每个请求都能从日志重建；逐请求可审计 |
| 2 | 模型适配器 | `provider.py` | 厂商无关；一次流必须以 `Done` 结束 |
| 3 | 工具层 | `tools.py` | schema 与执行分离；结果封顶；失败是结果不是异常 |
| 4 | 循环 | `loop.py` | 调模型→跑工具→再调；终止条件显式 |
| 5 | 上下文预算 | `budget.py` | 四级压缩阶梯 A/B/S/C，每一步留痕且可回放 |
| 6 | 持久化 / 续跑 | `log.py` + `loop.py` | 意图先落盘再执行；崩了只重跑"没结果的调用" |
| 7 | 权限沙箱 | `tools.py` | 路径不能逃出工作区（最小实现，接口已留） |
| + | 重试 | `retry.py` | 包在适配器外面，不写进适配器里 |
| + | 技能 | `skills.py` | 目录进提示，正文进工具结果（差异化的那块） |

---

## 三条不变量

违反这三条不是"有 bug"，是"框架坏掉了"。每一条都有对应测试。

**① 请求只有一个来源。** `SessionLog.messages()` 是唯一的请求装配路径；实跑和回放走同一个函数，所以回放不会和真实行为分叉。历史不完整时（某次工具调用还没结果），整个 assistant 轮次被**扣住不发**，而不是改写成"只有文本"的版本。

**② 意图先落盘，执行在后。** 模型说"要调 `list_dir`"的瞬间，`assistant.message` 就 fsync 落盘，然后才执行。崩溃之后 `pending_tool_calls()` 给出的正是"该重跑什么"，精确不多不少。

**③ 一个流只有一个终点。** `provider.stream()` 必须 yield 恰好一个 `Done`。少一个就是 `ProviderError`，写成 `error` 事件。这条排除了"流断了我不知道是完成了还是断了"这类最贵的排查。

---

## 压缩：四级阶梯，全部可回放

| 级 | 做什么 | 代价 | 触发条件 |
|---|---|---|---|
| A | 旧工具结果截成头尾 | 几乎为零 | 超预算时先试 |
| B | 旧工具结果换成一句占位符 | 丢细节保结构 | A 不够时 |
| **S** | **让模型把最早的几组历史压成一段摘要** | 一次额外模型调用 | B 不够时 |
| C | 丢掉最早的完整轮次 | 丢历史保形状 | S 不够时 |

两条硬规则：

- **system 提示和最后一个用户消息永远不动。** 那才是当前这一轮依赖的东西。压完还超预算就写一条 `WARNING` 事件，而不是偷偷丢掉最关键的一条。
- **压缩结果是持久化的。** 摘要写进 `compaction` 事件（含覆盖了多少条、摘要全文），`messages()` 之后每次都把摘要折回去。所以后续请求不会**重复花钱**再总结一遍，两次回放同一个会话也不会得到两个不同的请求。这一条有专门测试盯着。

---

## 技能按需加载：差异化的那一块

40 份手册塞进系统提示，每轮都要付。改成：提示里只放**目录**（一行一个名字 + 一句话），正文由 `load_skill(name)` 取。

`bench/token_bench.py` 用真实内核实测（40 技能 × 约 3000 字，连续 10 轮）：

| | 全量注入 | 目录 + 按需 | 省 |
|---|---:|---:|---:|
| 系统提示词（每轮都付） | 76,646 | 827 | **99%** |
| 第 1 轮请求 | 154,552 | 8,914 | 94% |
| 第 10 轮（稳定态） | 155,488 | 8,170 | 95% |
| **10 轮累计 prompt** | **1,550,200** | **78,700** | **95%** |

目录 2,851 字符，正文 123,138 字符 —— **2.3%**。能力没少，只是把"读全文"从每轮必付改成用到了才付。

提示里那句不能省：

> This list is a catalog, not the content: a one-line summary is never enough to perform the procedure correctly.

少了它，模型会以为看了一行摘要就懂了流程。

---

## 接真模型 + 把估算校准准

`provider.py` 里没有网络例外，任何 `/chat/completions` + SSE 都能接：

```bash
python3 -m ppcat.cli run --provider openai --model agnes-2.5-flash \
  --base-url https://api.agnes-ai.cn/v1 --api-key-env AGNES_API_KEY \
  --env-file /dsh/.env --retries 5 --skills examples/skills "读一下 README 并总结"
```

真实跑出来的一轮（agnes-2.5-flash，2 步，2 次工具调用，1.40s，prompt 1777 / completion 48）：

```
·· read_file({'path': 'README.md'})
这是一个名为 "demo workspace" 的最小示例项目，内容仅有一行说明 "hello harness"。
[stop=stop steps=2 tools=1 in=1777 out=48 1.40s]
```

**校准不是拍脑袋，是量出来的。** 原来的 `chars/3.4` 是按英文假设的，对中文偏差 -70%（中文是 1.7 字符/token，不是 3.4）。用两点法（同一内容两种长度，把固定开销消掉）测得：

| 类别 | token/字符 |
|---|---|
| 中文 | 0.595 |
| 英文 / 代码 / JSON | 0.226 |
| 固定开销 | 46 token/请求 |
| 工具模式框架 | +200 / 请求，+15 / 每个工具 |

最后两项是分开的账：工具 schema 的**文本**是一笔，provider 给函数调用加的**框架**是另一笔。只算文本会漏掉一半，实测一个 5 工具请求真实 599 token，其中 275 是框架。

三个独立样本上的平均绝对偏差：**32.3% → 2.5%**。真实多工具请求上偏差 -17%，所以再加了一个 **1.15 的安全系数**——因为误差不对称：估高了只是压缩早一点，估低了是压缩永不触发、上下文直接溢出。

核对结果（`bench/validate_estimator.py`，逐请求对比 provider 返回的真实 usage）：

| 真实请求 | 实际 | 估算 | 偏差 |
|---|---:|---:|---:|
| 单步提问 | 652 | 723 | +10.9% |
| 多步 · 第 1 步 | 858 | 821 | -4.3% |
| 多步 · 第 2 步 | 919 | 863 | -6.1% |

要做到逐请求核对，日志里必须记每步用量 —— 所以 `assistant.message` 现在带 `usage`，`SessionLog.messages_at(seq)` 能重建"当时那一刻的请求"。没有这两样，你只知道整轮花了多少，不知道哪一步贵。

---

## 第二个壳：Web

```bash
python3 -m ppcat.cli web --port 8791 --skills examples/skills
# 或接真模型
python3 -m ppcat.cli web --port 8791 --provider openai --model agnes-2.5-flash \
  --base-url https://api.agnes-ai.cn/v1 --api-key-env AGNES_API_KEY --env-file /dsh/.env
```

`web.py` 只有 240 行，纯标准库（`http.server` + SSE）。打开这个文件去找 agent 逻辑：**找不到**。没有 prompt 装配、没有消息列表、没有重试、没有压缩。它只做三件事：

1. `POST /api/turn` 的 `message` → `user.message`
2. `on_event` 回调 → SSE 帧 → 浏览器 DOM
3. 浏览器断开或点停止 → `cancel.set()`

这就是"一份内核、多个壳"的具体含义。验证过的行为（`tests/` 里跑真 HTTP）：

- `GET /` 返回 200，页面 8,256 字节
- `POST /api/sessions` → 会话 id，日志落到 `.ppcat/sessions/`
- `POST /api/turn` → SSE 帧序列 `tool_call → tool_result → text → done`
- `POST /api/cancel` → 下一个步边界停止
- `GET /api/replay?id=` → 纯文本还原整轮

页面渲染只做了静态校验（HTML 的 id 与 JS 引用一一对应、`node --check` 通过脚本语法）：当前这个 DSH 预设没有浏览器能力，`browser-cdp` 明确禁止另起浏览器 host，所以**没有做视觉验证**，这一点不掩饰。

---

## 使用记录：把日志变成"哪里在花钱"

`report` 只读日志，不加任何埋点。它回答四个问题：哪一步最贵、压缩触发了没有、哪个工具在失败、重试藏了多少成本。

一次真实使用（agnes-2.5-flash，3 个会话，Web 壳驱动，`bench/usage_report.txt` 是完整输出）：

| 指标 | 数值 |
|---|---|
| 轮次 / 步 / 工具调用 | 8 / 17 / 10 |
| 失败 / 压缩 / 重试 | 0 / 8 / 5 |
| prompt / completion | 16,828 / 768 |
| 成本 | $0.0056 |
| 最贵的一步 | 1,352 tokens |

这份报告当场暴露了两个真问题，都不是"功能缺陷"，是**设计约束没被看见**：

**① 工具 schema 吃掉了预算的大头。** 5 到 6 个工具的固定开销是 **601 token/请求**，而我在测试时把 `token_limit` 设成 700 —— 光工具就占了 85%，压缩再怎么压也不可能满足。之前的表现是每一步都写一条 `WARNING`，像噪声一样把真正的原因藏起来。

修法不是调大数字，而是**在会话开头就说一次**：预算小于固定开销属于配置错误，直接写一条 `[budget]` 错误事件并告诉你要调到多少（`fixed + 600` 起）。报告里现在能看到这一行。

**② 429 是被掩盖的成本。** 免费额度限流时，重试把 5 次失败吞掉，用户只感觉"这次好慢"。所以重试现在是一条日志事件，报告里单独一行统计 —— 看不见的等待，等于没优化。

顺带一个真实副作用：第 2 轮 agent 真的把 `calc.py` 里的 `a - b` 改成了 `a + b`。这是唯一一次"用真工具改真文件"的证据。

---

## 工具也能按需加载吗？量出来的答案是「看规模」

技能目录化省 95%，很自然会想：工具也照做。机制已经实现（`--lazy-tools`）：工具默认休眠，schema 不发出去，模型调 `load_tools([...])` 挂载，挂载后才出现在请求里。

但我在真模型上做了同一任务的 A/B，结果是**懒加载更贵**：

| 同一任务、同一模型 | 步数 | prompt token | 耗时 |
|---|---:|---:|---:|
| 全部常驻（2 步） | 2 | **1,309** | 6.04s |
| 按需挂载（3 步） | 3 | **1,961** | 15.68s |

拆开看每一步就明白了：

```
按需挂载  458(load_tools) → 706(read_file) → 797(answer)   = 1,961
全部常驻  609(read_file)                    → 700(answer)   = 1,309
```

第一轮确实省了 **151**（458 vs 609，正好是少发的 schema）。但模型必须先花一次往返去挂载，那次往返 **706**；而且第三步的历史里多了「挂载」这段对话，又贵了 97。**省 151，花 803。**

所以问题不是「懒加载对不对」，而是「工具多到什么程度它才开始划算」。按真实形态（任务 2 步 + 多一次往返）算：

| 工具数 | 全量·2 步 | 懒加载·2 步 | 省 |
|---:|---:|---:|---:|
| 4 | 1,382 | 1,639 | -19% |
| 6 | 1,884 | 1,708 | 9% |
| 12 | 3,226 | 1,909 | 41% |
| 24 | 5,990 | 2,311 | 61% |
| 48 | 11,522 | 3,115 | 73% |

（`bench/tool_lazy_bench.py` 可复现）

于是 `--lazy-tools auto` 的规则是：**工具数 ≥ 8 才开**，否则保持常驻。这个项目只有 4 到 6 个工具，所以默认是关的 —— 承认"这个优化在这里不划算"，比硬上它更有价值。

另外一个必须验证的行为问题：模型会不会根本不去挂载就直接瞎答？实测不会 —— 我在 `load_tools` 的描述里写死了「未挂载就不能调用」，真模型的第一步就是：

```
·· load_tools({'names': ['read_file', 'list_dir']})
·· read_file({'path': '待办.md'})
```

一次挂两个，然后正常读文件。所以这条路在行为上是通的，只是**当前规模上经济性不成立**。

---

## 往返次数：已经是最优，所以这次的工作是「别让它退化」

上一条建议是省往返（并行工具调用）。做了基线测量之后，结论是**这条路没有空间**——模型本来就会自己批量化：

| 任务 | 步数 | 工具调用 | 每步调用数 |
|---|---:|---:|---:|
| 读 2 个文件，各总结一句 | 2 | 2 | 1.00（两个 read 同一步） |
| 读 3 个文件 + 跑 1 条命令，一次性总结 | 2 | 4 | **2.00**（四个调用全在一步） |
| 读 1 个文件，回答 | 2 | 1 | 0.50 |

一个 4 调用任务只花了 2 步：第 1 步并行发 4 个调用，第 2 步拿结果作答。**这已经是这个任务形态的下限**——工具结果必须回给模型，它才能继续。

所以这次没有实现"优化器"，而做了三件更值得做的事：

**① 证明并行调用是真的并行执行**（不只是同时发出去）
工具层用线程池执行同一批调用。测试里三个各睡 0.3s 的工具，总耗时必须 < 0.6s（串行会是 0.9s）。这条测试存在的原因很实际：把注册表写成串行执行，token 指标一点不变，只有延迟会变——不测就发现不了。

**② 证明一口气发两个调用能被正确解析**
适配器按 `index` 累积参数。测试里两个调用的 JSON 参数被故意切碎在多个 chunk 里，断言两个都能完整还原。这是"模型想并行"和"框架能并行"之间的那根线。

**③ 把并行度变成报告里的一行**
`report` 现在会说「平均每步 1.36 个调用；3 步是并行的；单步最多 4 个」。真实数据里老会话的并行步是 0，新会话是 1 —— 这种退化如果不进报告，就只能靠感觉。

**为什么我上一条判断错了**：我假设"模型一步只做一个动作"，那是训练数据里早期 agent 的样子。现在的模型会主动把无依赖的调用打包。**在假设之前先测一次，成本很低；按假设做优化的成本很高。**

---

## 完成门：模型说「做完了」不算数

`--check "node verify.js index.html"` 让引擎在模型停止发言后自己跑一条命令，退出码 0 才算完成：

```
模型不说话了
   → 引擎跑 check
   → 通过：stop_reason = verified
   → 不通过：把输出原文喂回模型（标注「由引擎运行，不是用户说的话」），最多修 N 轮
   → 轮数用完：stop_reason = check_failed
   → 步数用完：也跑一次 check，给出判决而不是一句 max_steps
```

**同一道题（2048 单文件游戏）、同一个模型，各跑 3 次**：

| arm | 门禁 | 得分 | 结束方式 | 耗时 | 成本 |
|---|---|---|---|---|---|
| A | 无 | 23/23 · 23/23 · 23/23 | `stop`（模型自己停） | 50-71s | ≈$0.014 |
| B | 有（自己写验证器） | 23/23 · 23/23 · 23/23 | `verified` · `max_steps` · `verified` | 151-383s | ≈$0.14 |

**结论和我的预期相反，必须直说：**

1. **得分一样。** 3:3，门禁一次也没能提高分数。上一轮我拿单次结果说「87% → 100%」，那是 n=1 的运气，被这 3 次重复推翻了。
2. **成本差 10 倍。** 写一份 53 项的验证器要输出两万多 token；有门禁的那一跑里，最贵的一次烧到 796,362 输入 token，还因为步数上限**根本没走到门禁**。
3. **门禁的价值不是分数，是结论的性质。** A 结束于 `stop`——模型不再说话了。B 结束于 `verified`——一条命令真的退出 0 了。分数相同时，这两份「完成」的可信度不一样。
4. **修复回路一次都没触发。** 三次里模型自己写的验证器第一次就全过。所以真正起作用的是「逼它写检查」这个动作，不是「失败了重试」那个回路。

这就是把它做成可开关的、带测量数字的功能而不是默认行为的原因：**小任务上它是纯开销，只有当你需要「这份完成是可验证的」时，那 10 倍才值得付。**

---

## 模型设置页（Web）

浏览器里点右上角 **⚙ 设置**，可以直接改模型、base_url、key、超参和人设：

- **测试连接**：用当前填的值真发一次请求，回来告诉你毫秒数和回复
- **保存**：写回 `ppcat.toml`，**保留所有注释**；下一轮对话就用新模型，不用重启
- **会话隔离**：打开后，每个会话的工具根目录是 `.ppcat/isolation/<会话>/`，
  新会话看不到工作区里别的会话留下的文件；关掉则所有会话共享工作区（默认）
- **API key 不回显**：页面只显示「已设置 · 环境变量 AGNES_API_KEY」这种来源说明。
  要换就重新填；填进去的 key 写到 `~/.ppcat/secrets.env`（权限 0600），
  而不是塞进 `ppcat.toml`

## 门锁：审批门

插件能加能力，审批门负责拦住能力。

```bash
ppcat run "..." --deny-tool bash              # 这个工具彻底不许用
ppcat run "..." --block-dangerous             # 拦 rm -rf / mkfs / dd / shutdown
ppcat run "..." --confirm-tool edit           # 终端里逐次询问
```

实测：让 agent "用 bash 执行 rm -rf keep"，开启拦截后它会回答
"命令被安全机制拦截了（命中 rm -rf），要我确认吗"——目录还在。

**这不是沙箱**：Python 进程无法把自己关进沙箱。它拦的是误伤，不是决心。
详见 [docs/governance.md](docs/governance.md)。

## 插件：可校验的包，不是裸 .py 文件

插件生态要成立，第一件事不是"能装"，而是**装完之后不能被换掉**。

```bash
ppcat plugin add ./plugins/wordcount     # 目录
ppcat plugin add ~/Downloads/wordcount.zip   # GitHub 下载的 zip
ppcat plugin list
ppcat plugin info wordcount
ppcat plugin remove wordcount --yes
ppcat run "..." --plugin wordcount       # 按名字加载已安装的
```

一个插件是一个目录：

```
wordcount/
├── plugin.toml      # name / version / entry / permissions / min_ppcat
├── plugin.py        # def register(ctx): ...
├── readme.md
└── skills/          # 可选
```

`register(ctx)` 能拿到四样东西：`add_tool()`、`add_skill()`、`add_persona_line()`、`get()`。
完整规范见 [docs/plugin-registry.md](docs/plugin-registry.md)。

**在对话里装修（`make_plugin`）**：内核对插件提供两个工具——`make_plugin` 写包、校验、
安装、热加载一步做完，`list_plugins` 看清单。新工具在**同一个回合**就能用：

```
你：做一个插件统计字符数和行数
   [make_plugin wordstat] → 已生效，新增 wc_stats
   [wc_stats "你好世界\n第二行"] → {"char_count": 8, "line_count": 2}
```

装之前会先在临时注册表里真跑一次 `register()`：抛异常就不装、空插件拒收，
**绝不出现「已安装」但其实没生效**。

**插件可以贡献什么**（详见 [docs/plugin-registry.md](docs/plugin-registry.md#扩展点地图一切都能被插件丰富)）：

| 扩展点 | 状态 |
|---|---|
| 工具 / 技能 / 人设 | ✅ |
| 界面面板（`plugin.toml` 里写 `ui = "panel.html"`，沙箱 iframe） | ✅ |
| 斜杠命令（`ctx.add_command`，不经过模型） | ✅ |
| 工具前/后钩子（`add_before_tool` / `add_after_tool`，可拦截、可改写结果） | ✅ |
| 消息渲染器 / 事件钩子 / 模型提供方 / 主题 | ⬜ 计划 |

界面插件跑在 sandbox iframe 里（无 `allow-same-origin`），拿不到 cookie，只能通过 postMessage 请宿主代跑请求。

**三道防线，都实测过：**

| 防线 | 行为 |
|---|---|
| 安装时列出权限 | `fs:write` / `net` / `exec` 必须 `--yes`，逐条中文说明 |
| 装完记录每个文件的 sha256 | 之后改一行、加一个文件、删一个文件，加载时**拒绝**并说明改了什么 |
| 坏插件不影响运行 | 语法错误 / register 抛异常 / 文件不存在，只报错，其余插件照常加载 |

**权限不是强制，这一点必须说清楚**：插件与 agent 同进程、同权限。`permissions = []`
拦不住 `open('/etc/passwd')`。实测一个探测插件能读 `/dsh/.env`、列 `/root/.ssh`、
以 root 执行命令、任意联网。所以审核制是必须的，声明只是让你在安装时知道自己在装什么。

---

## 目录

```
ppcat/
├── ppcat/
│   ├── events.py      事件词汇（7 种）
│   ├── log.py         追加式日志 + 唯一请求装配 + 逐请求重建
│   ├── provider.py    Provider 协议 + 演示/mock + OpenAI 兼容实现
│   ├── tools.py       注册表、并行执行、结果封顶、工作区沙箱
│   ├── budget.py      两分类 token 估算 + A/B/S/C 四级压缩
│   ├── skills.py      技能注册表：目录与正文分离
│   ├── loop.py        循环、续跑、唯一 id 保护、模型摘要
│   ├── retry.py       重试包在适配器外面
│   ├── cli.py         第一个壳（唯一允许 print 的地方）
│   ├── web.py         第二个壳（HTTP + SSE，无 agent 逻辑）
│   └── webui.html     Web 界面
├── tests/             70 个测试，含"内核只许标准库"的 AST 守卫
│   ├── report.py      日志 → 使用记录（压缩/最贵步/工具失败/重试/成本）
├── bench/             token_bench / calibrate / validate_estimator / tool_lazy_bench / usage_report
└── examples/skills/   两个真实技能，可直接 --skills 试
```

---

## 可移植性怎么守

`tests/test_ppcat.py::TestKernelPortability` 用 AST 扫内核八个文件的全部 import，出现任何非标准库名字直接失败。

这是"能部署到所有平台"唯一诚实的实现方式：不依赖自觉，依赖 CI。想加 `requests`、`rich`、`pydantic`，先问问这条测试。

---

## 诚实清单

- **沙箱是最小实现**：路径越界会拒绝，但没有进程级隔离、没有出网控制。给不可信模型用要换容器或 seccomp。
- **多 Agent 编排不在内核里**。按这个架构它属于支架层（每个子 agent 是另一个循环实例），塞进内核会毁掉可移植性。
- **摘要压缩的摘要本身没有上限保护**：模型如果回了一大段，S 级可能不够反而多花一次。真实产品要在提示里硬性限制字数。
- **Web 壳没有鉴权**，默认绑 `127.0.0.1`。要对外必须加认证和 CSRF 防护。
- **重试只在"一个字都还没吐出去"时生效**（否则会重复可见文本）。这是刻意的取舍，不是遗漏。
- **估算仍是估算**。真实产品应该优先用 provider 返回的 `usage`，估算只用于"发出去之前"的决策。
- **`report` 只统计单个目录**，没有跨会话的时间趋势。要"用一周看趋势"还得自己聚合 `--json` 输出。
- **预算不可行只在会话开头报一次**。如果你在会话中途加了工具，这个检查不会重跑。
- **按需挂载的临界值来自合成基准**（工具描述长度分布是造出来的），真实产品的临界值会随描述长度浮动，用 `tool_lazy_bench.py` 换成自己的工具集再定。
- **`load_tools` 一次可以挂多个，但模型可能多挂**（实测把不需要的 `list_dir` 也挂上了），这部分浪费没有约束机制。

## 许可证与贡献

**MIT。** 拿去用、改、商用、闭源都行，保留版权声明即可。

提交 PR 即表示你同意以 MIT 授权你的贡献（不需要单独签 CLA）。
如果你不同意，请不要提交代码，改为开 issue 描述需求。
