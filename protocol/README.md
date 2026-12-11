# agentlog protocol · v1

**agentlog** 是一个会话日志协议。一份会话日志是 **JSON Lines** 文件：每行一个事件，
`seq` 从 1 连续递增。内核的全部语义都在这份文件里；**任何语言只要能读出同一份规范，
就是合规实现。**

名字与产品无关：`ppcat` 是第一个实现，不是这份协议的所有者。

本目录住在产品仓库里（`ppcat-agent/protocol/`），但**规范、许可与版本都是独立的**：
Apache-2.0，与内核的 MIT 分开。实现者不需要用这个产品，也不需要 clone 这个仓库——
照规范写，用 `conformance.py` 验证即可。

- 版本：**v1.1.0**（`VERSION` 文件即真相；1.1.0 加了 `effect`，见第 1 节）
- 一致性测试：`conformance.py`
- 参考实现：`reference/agentlog_ref.py`（Python，零依赖，只按本规范写的）
- 其他实现：`implementations/node/`

```bash
git clone https://github.com/zmm863-commits/ppcat-agent.git
cd ppcat-agent/protocol
python3 conformance.py                                     # 参考实现自检
python3 conformance.py --cmd "node implementations/node/replay.js"   # 另一个实现
```

**这个仓库不依赖任何别的项目。** 有 Python 3.9+ 就能跑，不需要 pip install。

---

## 1. 事件

每行结构：`{"seq": int, "ts": str, "kind": str, "data": {...}}`

| kind | 何时写 | 关键字段 |
|---|---|---|
| `session.start` | 会话创建，第一条 | `system`（系统提示词）、`model` |
| `user.message` | 用户发话，或引擎注入（`origin` 非 `user`） | `text`、`origin` |
| `assistant.message` | 模型的一次完整输出 | `text`、`tool_calls[]`（`{id,name,arguments}`） |
| `tool.result` | 工具执行完 | `call_id`、`name`、`content`、`is_error`；可选 `replayed`、`effect_unknown` |
| `effect` | 外部副作用的两阶段窗口（1.1.0） | `call_id`、`name`、`phase`（`begin`/`done`）、`attempt`；`done` 还带 `result` |
| `loop.end` | 循环终止 | `reason`、`steps`、`prompt_tokens`、`completion_tokens`；可选 `cost_usd` |
| `compaction` | 上下文压缩发生 | `covered_prefix`、`summary_message` |
| `retry` | 一次可重试失败 | `attempt`、`delay_s`、`message` |
| `check.result` | 完成门跑了一次 | `passed`、`exit_code`、`output` |
| `error` | 会话级错误（未走到 `loop.end` 的失败） | `message` 等 |

**落盘顺序即真相**：必须先把意图（`assistant.message` 及其 `tool_calls`）写进去，
再执行工具，再把结果写成 `tool.result`。反过来会导致崩溃后重放未知。

### `effect`：已经打出去的东西不许再打一次（1.1.0）

`tool.result` 只说明「结果有没有回来」，不说明「事情有没有发生」。对一个把请求
发到外面去的工具（发消息、下单、部署），这两件事必须分开：

| 账本里有什么 | 含义 | 续跑时怎么办 |
|---|---|---|
| 没有 `effect` 事件 | 从未开始 | 可以执行 |
| 只有 `begin` | **可能已经发生** | **不重跑**，把未知状态如实报告 |
| `begin` + `done` | 已发生，且知道结果 | 回放 `result`，不碰外部世界 |

规则：

- `begin` 必须在工具执行**之前**落盘（和 `assistant.message` 一样，先写意图）。
- `done` 在返回后写，`result` 里放这次调用的 `{call_id,name,content,is_error}`。
- **只有 `begin` 的窗口不许补写成 `done`**：那会把「外面到底发生了什么」这个疑问
  永久划掉，之后连人工重试都无从判断。
- 读操作和幂等写操作不需要这个窗口，它们不写 `effect`。
- 重跑一个未知窗口是**显式决定**（带 `attempt: 2` 的第二个 `begin`），不是默认行为。

`tool.result` 上的两个可选字段用来把这件事告诉读者：`replayed`（内容来自 `done`，
没有再次执行）、`effect_unknown`（窗口未闭合，没有执行）。

---

## 2. 重建请求（`messages`）

给定事件序列，重建发给模型的 `messages`。规则固定，顺序固定：

1. 若有 `system`，第一条是 `{"role":"system","content":system}`。
2. `seq` 递增遍历：
   - `user.message` → `{"role":"user","content":text}`
   - `assistant.message` → 见第 3 条
   - 其它 kind → 跳过
3. 处理 `assistant.message`：
   - 收集它的 `tool_calls`，检查每个 `id` 是否有对应的 `tool.result`。
   - **只要有一个没有结果，整条 assistant 消息都不进 messages**（连 `text` 一起扣下）。
     原因：一个带 `tool_calls` 却没有对应 tool 消息的请求会被所有厂商拒绝；
     而且这轮本来就要续跑，扣下才不会让模型看到半截历史。
   - 全部有结果时：先输出 assistant 消息（`text` 可为空；有调用时带 `tool_calls`），
     紧接着按顺序输出每个 `{"role":"tool","tool_call_id":..,"content":..}`。

   `tool_calls[].function.arguments` 是一个 JSON 编码的字符串。**契约是它的语义，不是字节**：
   Python 的 `{"path": "."}` 和 JavaScript 的 `{"path":"."}` 都是合法载荷。
   一致性套件在比较前会把两边都解码，所以空格差异不算失败。
4. 应用压缩（见第 3 节）。

**题外规则**：`text` 为空且没有调用时，不产生消息。

---

## 3. 压缩（`compaction`）

```json
{"covered_prefix": 2, "summary_message": {"role":"user","content":"[摘要] ..."}}
```

含义：把**非 system 消息**里的前 `covered_prefix` 条丢掉，换成一条 `summary_message`。
`covered_prefix` 不包含 system。没有 `summary_message` 时只丢不换。

会话里可能有多条压缩事件，**按 seq 顺序依次应用**。

这条规则必须在每次重建时重新应用，否则每轮都会重新买一次摘要，两次重放会得到两份不同的请求。

---

## 4. 未完成的调用（`pending`）

扫描全部 `assistant.message` 的 `tool_calls`，减去所有 `tool.result.call_id`，
剩下的就是"声明了但没落地"的调用。它们的顺序按声明顺序。

崩溃恢复靠它：有 pending 就重跑那些工具，而不是重跑整轮。

---

## 5. 终止（`terminal`）

最后一条 `loop.end` 的 `reason` 即终止原因。常见值：

| reason | 含义 |
|---|---|
| `stop` | 模型自然结束 |
| `verified` | 完成门通过 |
| `check_failed` | 完成门用尽轮次仍未通过 |
| `max_steps` | 步数耗尽 |
| `cancelled` | 用户取消 |
| `error` | 不可恢复错误 |

没有 `loop.end` 表示这一轮没跑完（崩溃或进行中）。

---

## 6. 前向兼容

**未知的 `kind` 必须被跳过，不能让读取失败。** 新版本内核会写新事件类型；
旧解析器若因为一个不认识的 kind 就打不开会话，日志的可移植性就没了。

跳过后 `seq` 按文件顺序重新编号（seq 是位置，不是 ID）。

但**损坏的行是错误**：JSON 解析失败（不是最后一行残尾）必须报错，不能猜。

---

## 7. 一致性测试

实现必须能产出同样的规范输出：

```
python3 protocol/conformance.py                      # 用参考实现自检
python3 protocol/conformance.py --cmd "my-replay"    # 测你的实现
```

被测实现契约：

- 最后一个参数是日志路径
- stdout 输出**一个** JSON 对象：`protocol`、`system`、`messages`、`pending`、`terminal`、`compactions`、`events`
- 成功时退出码 0

参考实现在 Python 里就一行：

```python
from ppcat.protocol import describe
describe("session.jsonl")
```

**语言无关性是被证明过的，不是声明的。** 仓库里有一份约 60 行的 Node 实现，
与 Python 内核零共享代码，跑同一套 fixture 全部通过。它写出来的过程还暴露了
规范漏掉的一条（`arguments` 的序列化），那条已经补进第 2 节。

`protocol/fixtures/` 里每个 `*.jsonl` 配一个 `*.expected.json`。
**这些期望值是从参考实现冻结下来的**，改参考实现就要重新冻结——这也是为什么它值得冻结。

---

## 8. 谁在实现

| 实现 | 语言 | 位置 | 状态 |
|---|---|---|---|
| agentlog_ref | Python | `reference/` | 参考实现，8/8 |
| replay.js | Node | `implementations/node/` | 独立实现，8/8 |

`ppcat`（`ppcat-agent`）是内核产品，它实现的也是这份协议；它住在同一个仓库的
根目录，但规范本身不依赖它：`python3 -m ppcat.protocol replay <log>` 也可以作为
被测实现跑同一套 fixture。

想加一行？开 PR。**实现不需要授权，也不需要你是这个项目的用户。**

## 9. 这份规范刻意没管的事

| 没管 | 为什么 |
|---|---|
| HTTP / 传输 | 内核只关心日志；怎么把请求发出去是实现自由 |
| 工具具体有哪些 | 工具集是宿主决定的，不是协议 |
| 预算与压缩策略 | 协议规定**怎么读**压缩结果，不规定**何时**压缩 |
| 并发与锁 | 属于存储层，见 `docs/portability.md` 的已知未处理 |

**协议只管"日志怎么读"，不管"运行时怎么做"。** 这是它能跨语言的原因：
一个 MCU 上的实现不需要 HTTP、不需要线程，只要能读这几十行规则。

## 许可证

**Apache License 2.0**（见 `LICENSE`）。

选它而不是 MIT，是因为协议会被别人拿去做自己的实现：Apache-2.0 带显式的
**专利授权**，贡献者不能拿专利去告实现方；同时它的商标条款允许别人实现协议，
但不允许用本项目的名字做背书。

### 关于实现与专利

任何语言、任何平台的实现都可以自由使用本规范，不需要授权、不需要通知。
如果你实现了并想列在这里，开个 PR 加一行即可。

提交 PR 即表示你同意以 Apache-2.0 授权你的贡献。
