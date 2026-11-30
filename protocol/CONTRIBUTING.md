# 贡献

> 这些命令都在 `protocol/` 目录里执行。

## 加一个实现

最欢迎的一种贡献。三件事：

1. 在 `implementations/<你的语言或项目名>/` 放你的实现
2. 它接受日志路径作为最后一个参数，往 stdout 打**一个** JSON 对象
3. 在本仓库跑通：`python3 conformance.py --cmd "<你的命令>"`

然后开 PR，把那行命令写进 PR 描述。

**你的实现不需要授权，也不需要你用 `ppcat`。** 实现这份规范和用不用某个产品是两件事。

## 改规范

改语义就是改版本号，没有例外：

- 加字段但不改语义 → `1.x.0`
- 改变现有语义 → `2.0.0`

流程：

1. 先改 `README.md`
2. 加一个能体现新规则的 fixture（`fixtures/NN_xxx.jsonl`）
3. `python3 scripts/freeze_fixtures.py` 重新冻结期望值
4. 在 `CHANGELOG.md` 里写清楚**为什么**
5. 改 `VERSION`

CI 会检查期望值是否与参考实现一致；忘了重新冻结会红。

## 报告规范里的歧义

**这是最有价值的反馈。** 如果你照规范实现，却和 fixture 对不上，问题多半在规范而不是你。

请开 issue 并附上：你的实现、哪条 fixture、期望和实际差在哪。
