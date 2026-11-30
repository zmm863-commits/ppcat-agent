# 贡献指南

这个项目最想要三种贡献：**一个插件**、**一份文档**、**一个 bug 报告**。
改内核也可以，但先看最后一条。

## 一、准备工作

```bash
git clone https://github.com/你的用户名/ppcat-agent.git
cd ppcat-agent
python3 -m unittest discover -s tests     # 先确认基线是绿的
```

不需要装任何依赖。这个项目零第三方依赖，测试也是。

## 二、加一个插件（最容易上手）

放在 `examples/plugins/<你的插件名>/`：

```
examples/plugins/my-tool/
├── plugin.toml
├── plugin.py
└── readme.md        # 说明它做什么、要什么权限、为什么
```

验证三步：

```bash
ppcat plugin add ./examples/plugins/my-tool
ppcat tools --plugin my-tool           # 你的工具应该出现在列表里
ppcat run "用 my-tool 做点什么" --plugin my-tool
```

格式细节见 [docs/plugin-registry.md](docs/plugin-registry.md)。

## 三、改代码

**必须做**：跑测试。

```bash
python3 -m unittest discover -s tests
```

加了新行为就加测试。**没有测试的功能不算完成**——CI 会跑三个 Python 版本
（3.9 / 3.11 / 3.12），你本地跑绿不代表 3.9 绿，尽量别用新语法糖。

**能做成插件，就不要改内核。** 内核只有四个文件（`events` / `log` / `loop` / `budget`），
改一次所有人的插件都可能坏。

## 四、改界面：请附截图

**这一条是硬要求。** 界面 bug 测试抓不到，只有眼睛能看见。

```bash
ppcat web --port 8899
# 浏览器打开 http://127.0.0.1:8899，改前截一张、改后截一张
```

PR 里贴两张图（改前 / 改后），或者把图放进 `docs/` 并在描述里引用。

**为什么这么较真**：有一次界面改了十几行，144 个测试全绿，
但用户发的消息在界面上**完全不显示**——因为渲染函数忽略了传入的文本参数。
这个 bug 存在了好几轮对话，最后是"截一张图看看"才发现的。

## 五、提交信息

```
feat: 加一个查天气的插件
fix: 用户消息在界面上不显示
docs: 补充 Web 界面的进入方式
```

第一行说清"做了什么"，正文说"为什么"。**为什么比做了什么重要。**

## 六、提 PR

1. Fork 本仓库
2. 开一个分支：`git checkout -b add-my-tool`
3. 改完跑测试
4. 提交、推送
5. 在 GitHub 上点 "Compare & pull request"

CI 会自动跑：144 个测试 × 三个 Python 版本、协议一致性、schema 校验。
红了会显示具体哪一条，照着改就行。

**提交 PR 即表示你同意以 MIT 授权你的贡献**，不需要单独签协议。

## 七、不要做的事

| 别做 | 为什么 |
|---|---|
| 一上来就重构内核 | 先开 issue 说清问题，讨论过再动手 |
| 引入第三方依赖 | 零依赖是这个项目的前提，加一个就废了 |
| 改界面不附截图 | 上面第四条 |
| 一次 PR 改十个文件 | 小 PR 才合得快，也才好回滚 |

## 八、发现规范歧义

如果你照 [agentlog 协议](protocol/README.md) 实现，却和 `protocol/fixtures/` 对不上，
**问题多半在规范，不在你**。开 issue 附上你的实现和差异，这比提 PR 更有价值。
