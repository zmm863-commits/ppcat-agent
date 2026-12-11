# agentlog 变更记录

格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [1.1.0] — 2026-12-10

### 内容

- 10 种事件：`session.start`、`user.message`、`assistant.message`、`tool.result`、
  `effect`、`loop.end`、`compaction`、`retry`、`check.result`、`error`
- `effect` 事件：两阶段副作用窗口。`phase: begin` 在工具执行**之前**写入，
  `phase: done` 在返回之后写入并携带 `result`。两者之间崩溃，读者能看见这个窗口。
  由此得到三种可区分状态：没有记录（从未开始）、只有 `begin`（可能已发生）、
  `done`（已发生且知道结果）。这是「续跑不重复外部副作用」的判定依据。
- `tool.result` 新增两个**可选**字段：`replayed`（内容来自账本回放，未重新执行）、
  `effect_unknown`（窗口未闭合，未重新执行）。旧读者忽略它们即可。
- `loop.end` 新增可选的 `cost_usd`（按步 usage 估算的单轮成本）。
- 一致性套件新增两个 fixture：`07_effect_begin_only`（窗口未闭合——待续跑调用仍为
  pending，`effects` 里只有 `begin`）与 `08_effect_done`（窗口已闭合，结果可回放）。
  参考实现、Node 实现与 ppcat 内核三方跑同一套，8/8。
- `conformance.py` 现在同时校验 fixture 是否符合 `event.schema.json`：
  schema 是别人读规范的第一入口，允许它和 fixture 脱节等于允许规范自相矛盾。

### 兼容性

- 前向兼容规则不变：读者遇到未知 `kind` 照旧跳过并重编号，所以 1.0.0 的读者能读
  带 `effect` 的日志（会跳过），1.1.0 的读者能读 1.0.0 的日志（没有账本记录，
  视同「从未开始」）。

## [1.0.0] — 2026-11-29

首个冻结版本。

### 内容

- 首个冻结的事件集合（九种，见 1.1.0 起的完整列表）：`session.start`、
  `user.message`、`assistant.message`、`tool.result`、`loop.end`、`compaction`、
  `retry`、`check.result`、`error`
- 请求重建规则（`messages`）：system 前置、未完成的工具轮整轮扣下、tool 结果紧随调用
- 压缩规则（`compaction`）：按 `covered_prefix` 折叠非 system 前缀，换入 `summary_message`
- 未完成调用（`pending`）：声明减去已落地
- 终止语义（`terminal`）：最后一条 `loop.end` 的 `reason`
- 前向兼容：未知 `kind` 跳过并按位置重编号；损坏的行仍然报错
- 一致性标识：`agentlog/1`

### 已知边角

- `gen_ai.*` 语义约定（OpenTelemetry）未对接
- 多会话并行写同一文件的行为未定义（属存储层）

### 首次发布时明确的选择

- **名字与产品解耦**：协议叫 agentlog，`ppcat` 只是第一个实现
- **比较语义而非字节**：`tool_calls[].function.arguments` 是 JSON 字符串，
  序列化空格不算差异（套件比较前会解码）
