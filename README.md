# ppcat agent

**一个最小、零依赖、能跑在任何地方的 agent 内核。**

它现在是**毛坯房**：结构是好的，能住人，但没什么家具。

**家具由大家一起添。** 你加一个插件、修一个 bug、写一份文档，别人就能直接用上。

---

## 它现在是什么

约 2,000 行内核，**只用 Python 标准库**，Python 3.9 起。

| 已经有 | 还没有（等你来加） |
|---|---|
| 读写文件、执行命令 | 联网搜索 |
| 会话记录，能回放到任意一步 | 多 agent 协作 |
| Web 界面（浏览器里用） | 插件市场 |
| 插件系统（加工具/命令/界面） | 消息图表渲染 |
| 审批门（危险操作要确认） | 更多模型适配 |

它不做全能助手。它做的是一件事：**让你有一个读得完、改得动、改完能传回来的底座。**

能跑在：Linux、macOS、Windows、树莓派、Android（Termux）、任何装了 Python 3.9+ 的机器。

---

## 一、安装

### 方式 A：从源码直接跑（不安装，最快）

```bash
git clone https://github.com/zmm863-commits/ppcat-agent.git
cd ppcat-agent
python3 -m ppcat.cli run "看看这个目录"
```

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
ppcat web --port 8899              # 浏览器里用
```

---

## 二、改它

三种改法，从易到难。**建议从第 2 种开始**——那是这个项目最想要的那种贡献。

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
ppcat tools --plugin my-tool           # 应该能看到 hello 出现在列表里
ppcat run "用 hello 工具跟小明打招呼" --plugin my-tool
```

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

### 改法 3：改内核

内核只有四个文件，改之前请先读：

| 文件 | 管什么 |
|---|---|
| `ppcat/events.py` | 事件格式（8 种） |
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

- **CI 会自动跑**：133 个测试 + 协议一致性 + 三个 Python 版本。红了我这边能看到，会告诉你哪里错了。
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

完整的待办和已知问题见 [TODO.md](TODO.md)。

---

## 目录

```
ppcat/          内核（事件、日志、循环、预算）+ 壳（CLI、Web）
protocol/       agentlog 协议 v1：规范 + 一致性套件 + 两份实现
examples/       示例插件和技能
docs/           插件规范、审批门、可移植性、发布流程
tests/          133 个测试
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
