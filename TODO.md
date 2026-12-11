# 待办

按价值排序，不是按难易。

## 1. 发布到 PyPI（包已就绪）

`ppcat-agent` 已构建、已校验（`twine check` 零警告、干净 venv 装得通），
只差一个 PyPI token。步骤见 [docs/RELEASING.md](docs/RELEASING.md)。

**为什么排第一**：GitHub 安装要三步，PyPI 只要一行。扩散成本差一个数量级。

## 2. 找第一个真实用户

给一个人这个仓库，看他卡在哪：文档看不懂？`init` 报错？插件写不出来？
还是根本想不出该做什么。**他卡的地方就是下一行代码该写的地方。**

## 2.4 第六轮审视（2026-12-11）剩余批次

批次①（Web 三 P0 + 治理列表写坏）已修完，记录见
[docs/audit-2026-12-11.md](docs/audit-2026-12-11.md)。剩下：

| 批次 | 内容 |
|---|---|
| ② | 协议同步：VERSION/schema/README 补齐 1.1.0，effect 两 fixture 冻结进套件，Node 过套件 |
| ③ | 成本对账：include_usage 默认开 + 降级记录；usage→cost_usd 端到端；replayhtml 显示账本 |
| ④ | 测试补强：run/resume 冒烟、/plugin-ui 三件套、危险清单穷举守卫 |
| ⑤ | 文档口径 + PyPI 发布面 + CI 打包门 |
| ⑥ | 设备栈：相机熔断、统一 _kill_tree、frames 滚动清理 |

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
