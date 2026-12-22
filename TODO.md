# 待办

按价值排序，不是按难易。

## 1. 发布到 PyPI（包已就绪）

`ppcat-agent` 已构建、已校验（`twine check` 零警告、干净 venv 装得通），
只差一个 PyPI token。步骤见 [docs/RELEASING.md](docs/RELEASING.md)。

**为什么排第一**：GitHub 安装要三步，PyPI 只要一行。扩散成本差一个数量级。

## 2. 找第一个真实用户

给一个人这个仓库，看他卡在哪：文档看不懂？`init` 报错？插件写不出来？
还是根本想不出该做什么。**他卡的地方就是下一行代码该写的地方。**

## 2.4 第六轮审视（2026-12-11）已完成

批次①~⑥ 全部落地，记录见 [docs/audit-2026-12-11.md](docs/audit-2026-12-11.md)。
剩下的是审视里明确「不做」的：真隔离沙箱（等有第三方插件）、macOS/树莓派实测
（等有机器）、`ppcat learn`（知识回流）。

## 2.45 0.8.0（2026-12-17）接上社区

MCP 客户端（`--mcp NAME=COMMAND`）、AGENTS.md 注入、工具参数校验已落地，
记录见 [docs/开发周期-0.8.0-20261217.md](docs/开发周期-0.8.0-20261217.md)。
未做：MCP HTTP 传输、OTel GenAI 导出（等语义约定定稿）、子 agent。

## 2.46 0.9.0（2026-12-17）MCP Streamable HTTP

`--mcp "name=http(s)://..."` 走 Streamable HTTP（JSON/SSE 响应、会话头、过期重连）、
`ppcat tool <name> --mcp ...` 可直接试工具，公开服务 DeepWiki 真机验过。
记录见 [docs/开发周期-0.9.0-20261217.md](docs/开发周期-0.9.0-20261217.md)。
未做：MCP HTTP 授权（OAuth）、旧 HTTP+SSE、SSE 断流续传、OTel GenAI 导出（等 Stable）。

## 2.47 0.10.0（2026-12-20）成熟 agent 常规件

`grep`/`glob` 内置工具、`todo_write`、`.ppcat/commands/<名>.md` 自定义提示词命令、
`run --json` / `resume --last`、`ppcat commands`；记录见
[docs/开发周期-0.10.0-20261220.md](docs/开发周期-0.10.0-20261220.md)。
未做：检查点/回滚、子 agent、LSP 诊断、@文件引用、plan 预设、stream-json。

## 2.48 0.11.0（2026-12-20）检查点 / 回退

`write_file`/`edit` 写入前自动留底（`.ppcat/checkpoints/<会话>/`，每文件会话前一份 + sha256），
`ppcat restore [log|--last] [--dry-run] [--path]` 退回会话开始前（含删除会话新建文件）；
`--no-checkpoint` / `checkpoint = false` 可关。记录见
[docs/开发周期-0.11.0-20261220.md](docs/开发周期-0.11.0-20261220.md)。
未做：bash/MCP/插件工具写的文件、会话中间某步回退（无时间线）、检查点清理、对话历史回退。

## 2.49 0.12.0（2026-12-20）检查点时间线

每次写入前各留一版（`files/<seq>/`，manifest 带 `seq`），`ppcat restore --to K` 回到第 K 次写入之前、
`--list` 看时间线、`--purge` 清本会话快照；旧 manifest 按行号补序号；单会话快照总量上限 20MB，
超出记 skipped。记录见 [docs/开发周期-0.12.0-20261220.md](docs/开发周期-0.12.0-20261220.md)。
仍未做：bash/MCP/插件写入、自动保留策略、对话历史回退、按调用 id 定位。

## 2.50 0.13.0（2026-12-21）@文件引用

消息里 `@src/app.py` 在记录前展开：命中工作区内的已存在普通文件才读入，内容作为 `[referenced files]`
引用块附在消息后；`@user.message` 记 `references`；邮箱/代码里的 @ 不误触；目录/越界/二进制/超大保留
`@token` 并说明；限额 5 个 / 64KB / 200KB。记录见 [docs/开发周期-0.13.0-20261221.md](docs/开发周期-0.13.0-20261221.md)。
未做：行号范围（`@file:10-20`）、目录展开、Web 折叠展示、跨消息缓存。

## 2.51 0.14.0（2026-12-21）@行号范围 + --json-stream

`@src/app.py:10-20` / `:10` / `:10-` 行号范围引用（头写实际范围、结束行夹到文件长度、越界说明、
4MB 扫描上限、畸形范围原样保留）；`run`/`resume --json-stream` 逐事件 NDJSON（type/data，最后一条
`{"type":"result"}`，与 `--json` 互斥退 2）。记录见 [docs/开发周期-0.14.0-20261221.md](docs/开发周期-0.14.0-20261221.md)。
未做：多段/列范围、目录展开、Web 折叠展示、跨消息缓存、流的 type 非协议事件。

## 2.52 0.15.0（2026-12-21）只读子 agent（delegate）

`delegate` 工具把探索交给只读子循环（read_file/list_dir/glob/grep，不递归、不写、不跑 shell、不用插件/MCP）；
子日志 `.ppcat/sessions/<父>.delegates/NNN.jsonl`（普通会话格式），父日志记调用+答案+子日志路径；子用父
provider/cancel/剩余 max_cost/同价格，完成后的 token、工具调用数与 cost 并入父账、`--max-cost` 与 report
覆盖两个循环；`--no-delegate` / `delegate=false` 可关。记录见
[docs/开发周期-0.15.0-20261221.md](docs/开发周期-0.15.0-20261221.md)。
已知边界：子抛错时已花 token 可能未入父账；子不能写/跑 bash/用插件；子提示不可定制；无并发 delegate 专项测试。

## 2.53 0.16.0（2026-12-21）子 agent 收尾

`delegate`：失败也记账（子 `Agent.run` 抛错时从子日志取已花用量与 cost 入父账再 re-raise）；子提示可配
（`--delegate-persona` / `delegate_persona` / `Hub(delegate_persona=…)`，只换提示不换只读工具集）；同批并发
两个 delegate（子日志 001/002 用锁内 O_EXCL 原子占位、父计数加锁 `Agent._record_delegated`）；子事件以 `subagent` kind 转发到父
事件流（`--json-stream` 可见，普通终端静默、Web 忽略）。记录见
[docs/开发周期-0.16.0-20261221.md](docs/开发周期-0.16.0-20261221.md)。
仍未做：子 agent 不能写/跑 bash/用插件、工具集不可配、子步数固定 8、子无独立模型/价格、子事件不进日志。

## 2.54 0.17.0（2026-12-22）plan 只读模式

`ppcat run --plan` / `resume --plan`：只读工具白名单（read_file/list_dir/glob/grep/todo_write/
load_tools/load_skill/list_plugins/delegate）；write_file/edit/bash、插件与 MCP 工具一律被 Policy
allow-list 拦（`BLOCKED: 不在允许列表`）；用户消息记 `plan: true`，并追加一条 `origin: engine:plan`
的持久引擎提示；`resume` 不带 `--plan` 即解除、恢复写入。记录见
[docs/开发周期-0.17.0-20261222.md](docs/开发周期-0.17.0-20261222.md)。
边界：Web 端无每轮开关、MCP 只读工具不在白名单、无计划确认交互/计划文件。

## 2.5 外部审计留下的问题

四轮外部审计都已核实并处理，记录见 [docs/audit-2026-11-30.md](docs/audit-2026-11-30.md)
和 [docs/audit-2026-12-01.md](docs/audit-2026-12-01.md)（第五轮，21 项）。
Web token 进 URL query 那条已在第四轮修掉，不再列在这里。剩下的在下面第 3 节。

## 3. 已知未处理

| 项 | 影响 |
|---|---|
| 知识回流 `ppcat learn` | 执行产出的结论还回不到 skills（规则已定，见 0.6.0 周期文档） |
| 沙箱第二刀 | `bash` 的工作区边界：越界现在是静默放行，应该变成事件 |
| 沙箱第三刀 | 真隔离（bwrap/容器）；插件目前与 agent 同权限，只能靠 `plugin audit` 审 |
| Windows 路径长度上限 | 深层目录可能失败，需要 `\\?\` 前缀 |
| 消息渲染器 | 插件产出只能是纯文本 |
| 子 agent / handoff | 长任务拆不下去 |

## 3.5 每个改界面的 PR 都要截图

已写进 [CONTRIBUTING.md](CONTRIBUTING.md) 和 README 的共建约定。

理由：界面 bug 测试抓不到。有一次改了十几行 UI，全部测试都绿，
但用户消息在界面上完全不显示，存在了好几轮才被发现。

**截图不是文档装饰，是验收证据。**

## 4. 可以不做的

- 多 agent 编排（已有 DSH 在用，重复造轮子意义不大）
- 插件市场（审核制已经够用，市场是运营问题不是技术问题）
- 图形化配置（设置页够用）
