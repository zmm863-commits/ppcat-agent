# agentlog 变更记录

格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [1.0.0] — 2026-11-29

首个冻结版本。

### 内容

- 9 种事件：`session.start`、`user.message`、`assistant.message`、`tool.result`、
  `loop.end`、`compaction`、`retry`、`check.result`、`error`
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
