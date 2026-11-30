# ppcat-plugins：插件仓库的规范（**尚未建立**）

> ⚠️ **现状**：`ppcat-plugins` 这个仓库还不存在（访问是 404）。
> 现在要贡献插件，请直接 PR 到主仓库的 `examples/plugins/` 下，
> 见 [CONTRIBUTING.md](../CONTRIBUTING.md) 第 5 节。
>
> 下面这份规范是**目标状态**，等插件数量真的多到主仓库放不下时再建。
> 保留它是因为审核标准比仓库本身更难想清楚。

---


一个 GitHub 仓库（`ppcat-plugins`），插件走 PR 审核后合入。这是**审核制**，不是自动发布。

## 仓库结构

```
ppcat-plugins/
├── README.md
├── index.json                  # 由 CI 生成，不要手改
└── plugins/
    └── wordcount/
        ├── plugin.toml         # 清单（必需）
        ├── plugin.py           # register(ctx)
        ├── readme.md           # 说明：做什么、要什么权限、为什么
        └── skills/             # 可选：随插件带的技能
```

## plugin.toml

```toml
[plugin]
name = "wordcount"          # 小写字母/数字/短横线，2-40 字符，与目录同名
version = "0.1.0"           # 语义化版本
description = "一句话说清它加什么能力"
author = "你的名字"
homepage = "https://github.com/you/thing"
entry = "plugin.py"         # 必须在包内
min_ppcat = "0.2.0"      # 低于这个版本拒绝安装

permissions = []            # 见下，只声明你确实需要的
```

## 权限：声明是知情同意，不是强制

安装时**无论声明什么**都会展示同一条基线警告（代码在本进程内运行、字段拦不住代码），
并对 `plugin.py` 做一次静态启发式扫描，把「实际会 import subprocess / os.system / socket」
这类行为直接列出来。零声明不再意味着更干净的安装体验——这是为了让声明诚实与
否不再影响安装摩擦，而不是为了拦住恶意代码（它拦不住）。

| 值 | 含义 |
|---|---|
| `fs:read` | 读取工作区之外的文件 |
| `fs:write` | 修改工作区之外的文件 |
| `net` | 发起网络请求 |
| `exec` | 执行系统命令 |

带 `fs:write` / `net` / `exec` 的插件，安装时会被要求显式 `--yes` 并逐条列出——
因为**这些声明拦不住代码**。插件与 agent 同进程运行，权限一样。审核的价值就在这：
用户装的时候看得到，审核者合的时候看得见。

## 审核清单（PR 合并前逐条过）

- [ ] `register(ctx)` 只做声明，不在导入期执行副作用（不联网、不写文件）
- [ ] `permissions` 与代码实际行为一致；多声明可以，少声明不行
- [ ] 不读环境变量里的凭据、不遍历 `~`、不写工作区之外的路径
- [ ] 工具返回有界（不把几 MB 内容塞回上下文）
- [ ] 工具失败返回错误结果，不抛异常（抛了 agent 会断）
- [ ] `readme.md` 说清了：加什么能力、要什么权限、为什么需要

## 安装方式

```bash
# 从仓库目录（开发时）
ppcat plugin add ./plugins/wordcount

# 从 zip（GitHub 下载）
ppcat plugin add ~/Downloads/wordcount.zip

# 按名字加载已安装的
ppcat run "..." --plugin wordcount
```

安装会记录每个文件的 sha256；之后任何改动（改、加、删）都会**拒绝加载**并说明改了哪个文件。
这条是审核制能成立的前提：**审过的包，不能装完之后被偷偷换掉。**

---

# 扩展点地图：一切都能被插件丰富

插件不是"加个工具"，而是**往每一个能扩展的地方贡献东西**。这是产品定位，也是评判一个插件包好不好用的标准。

| 扩展点 | 状态 | 插件怎么写 | 宿主怎么接 |
|---|---|---|---|
| 工具 | ✅ 已有 | `ctx.add_tool(name, description, parameters, fn)` | 进工具注册表，模型可直接调用 |
| 技能 | ✅ 已有 | `ctx.add_skill(name, description, body)` | 进技能目录，模型按需 `load_skill` |
| 人设 | ✅ 已有 | `ctx.add_persona_line("...")` | 追加到 system prompt，不覆盖原有 |
| 界面面板 | ✅ 已有 | `plugin.toml` 写 `ui = "panel.html"` | 沙箱 iframe 嵌入，走 postMessage 桥 |
| 斜杠命令 | ✅ 已有 | `ctx.add_command("/note", fn)` | 输入框识别命令，直接执行 |
| 工具前钩子 | ✅ 已有 | `ctx.add_before_tool(fn)` | 能拒绝一次调用（返回字符串或 Verdict） |
| 工具后钩子 | ✅ 已有 | `ctx.add_after_tool(fn)` | 能改写结果：打码、截断、加注 |
| 消息渲染器 | ⬜ 计划 | `ctx.add_renderer(".chart", fn)` | 前端把某种消息画成图表/组件 |
| 事件钩子（模型/循环层） | ⬜ 计划 | `ctx.on("model.end", fn)` | 审计、通知、成本统计 |
| 模型提供方 | ⬜ 计划 | `ctx.add_provider("x", factory)` | `--provider x` 可选中 |
| 主题/样式 | ⬜ 计划 | `ui.css` | 覆盖 CSS 变量 |

## 钩子：插件能"拦"和"改"

插件不止能加能力，还能拦截：

```python
def register(ctx):
    # 前钩子：返回字符串就是拒绝理由，返回 None 表示放行
    ctx.add_before_tool(lambda call: "不许改生产配置" if "prod" in str(call.arguments) else None)

    # 后钩子：返回新结果，或改完返回；返回 None 表示不动
    def redact(result):
        cleaned = re.sub(r"(sk-\w{8})\w+", r"\1…[已打码]", result.content)
        if cleaned == result.content:
            return None
        result.content = cleaned
        return result
    ctx.add_after_tool(redact)
```

**顺序是固定的：策略 → 插件前钩子 → 执行 → 插件后钩子。**

策略在前有两个原因：一是运营者的规则不能被插件削弱（插件可以比策略更严，不能更松）；
二是策略由宿主持有，而钩子可能来自第三方包。

钩子抛异常时**跳过该钩子并继续**——一个坏插件不该让整个 agent 停摆。

实机验证：装了带打码钩子的 quicknote 之后，agent 读一个含 `sk-abcdefghSECRET` 的文件，
它看到的是 `sk-abcdefgh…[已打码]`，全程没有拿到明文。

## 界面插件：权限边界在哪

插件界面跑在 **sandbox iframe 且不给 `allow-same-origin`** 里。这意味着：

- 拿不到主界面的 cookie，**直接调 `/api/*` 会被 401**
- 所有请求必须通过 `postMessage` 求宿主代劳
- 宿主只代劳它认得的方法和路径，且只会附加 `X-Filename` 这一个自定义头

桥的协议（写在 `panel.html` 里就能用）：

```js
parent.postMessage({ type: 'ppcat.hello' }, '*');           // 连接
// 宿主回 { type: 'ppcat.init', workspace, session }

parent.postMessage({ type: 'ppcat.call', id: 1,
  path: '/api/upload', method: 'POST',
  headers: { 'X-Filename': 'note.md' },
  raw: '# 标题\n\n正文\n' }, '*');                              // 请求
// 宿主回 { type: 'ppcat.result', id: 1, ok, status, data }

parent.postMessage({ type: 'ppcat.insert', text: 'notes/a.md' }, '*');  // 写进输入框
```

**这不是限制插件的能力，是限制插件越权的可能。** 一个合格的界面插件只需要「显示东西」和「让宿主替它跑请求」两件事。

---

# 斜杠命令：让插件可以被**直接调用**

工具要靠模型决定用不用；命令不用。用户在输入框打 `/note 标题 | 正文`，
宿主直接执行插件的函数，**不经过模型、不花 token、毫秒级返回**。

```python
def register(ctx):
    ctx.add_command(
        name="note",
        description="把速记存成 Markdown",
        handler=lambda args: save_note(*args.split("|", 1)),
        args_hint="标题 | 正文",
    )
```

规则：

- 名字只允许字母、数字、短横线和下划线；写成 `/note` 也接受，会被规范化
- `handler(args)` 收到 `/note` 之后的原始字符串，返回字符串（或 `{"text": ...}`）
- 抛异常不会断页面：错误信息会作为结果返回
- `/help` 由宿主提供，列出所有已加载命令

命令和工具的区别，一句话：**工具是给模型用的，命令是给人用的。**

## 插件在 Web 里是活的

`ppcat web --plugin <名字或路径>`（可重复）之后：

- 插件的工具进 agent 的工具表，模型在浏览器里就能调用
- 插件的技能进技能目录
- 插件的人设补充进 system prompt
- 插件的命令出现在 `/help` 和输入框的 `/` 补全
- 插件声明的 `ui` 面板出现在侧栏「插件」页签

不传 `--plugin` 时，已安装的插件**不会**自动加载——这是刻意的：
装了什么插件应该是一个显式决定，而不是装上就等于生效。


---

# Web 端接口一览

设置页、插件面板、命令都走这些接口（全部要 `?t=<token>` 或 cookie）：

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/config` | 读模型设置（**不含 key**，只有 `has_key` / `key_source`） |
| POST | `/api/config` | 保存设置，写回 `ppcat.toml` 并立即生效 |
| POST | `/api/config/test` | 用当前设置真发一次请求 |
| GET | `/api/workspaces` | 工作区列表 + 各自会话数 |
| GET | `/api/sessions?ws=N` | 某工作区的会话列表 |
| POST | `/api/sessions/open` | 载入历史会话，后续对话接着它 |
| GET | `/api/commands` | 已加载的斜杠命令 |
| POST | `/api/command` | 直接执行命令（不经过模型） |
| GET | `/api/plugins` | 已装插件 + 完整性状态 |
| GET | `/plugin-ui/<name>/` | 插件的沙箱界面 |
| POST | `/api/upload` | 上传文件（raw body + `X-Filename`） |
| GET | `/api/files` · `/api/file` | 产物列表与预览 |
| POST | `/api/turn` | 发一轮对话（SSE） |

---

# 会话隔离：共享工作区是设计，不是 bug

默认所有会话共享一个工作区。这意味着**会话的对话记忆是隔离的，但磁盘是共享的**：
你在上一个会话里存下的笔记，下一个会话的 agent 会自己翻到。

实测证据：新会话问「我刚才让你记住什么」，它的 prompt 是 634 token（只有本轮），
但如果 agent 主动 `list_dir` + `read_file` 去翻 `notes/`，它就能把上个会话写下的东西读回来。
这不是上下文串了，是**它有文件系统权限**。

两种处理：

| 想要 | 怎么做 |
|---|---|
| 共享（默认） | 什么都不用做。产物、笔记跨会话可见——这正是「工作区」的意义 |
| 隔离 | 设置页打开「会话隔离」。每个会话的根目录变成 `.ppcat/isolation/<会话>/`，看不到其他文件 |

界面上每个工具调用都会显示成一个小标签（`read_file notes/x.md`），
所以你随时能看到它读了什么——**看不见的行为才会让人觉得诡异**。

---

# 在对话里装修：make_plugin

内核是毛坯，其余都是装修。装修必须是**在聊天里就能做完**的，否则用户拿到的还是一个死房子。

agent 自带两个工具，不需要任何额外配置：

| 工具 | 作用 |
|---|---|
| `make_plugin(name, description, code, ui?)` | 写包 → 校验 → 安装 → 热加载，一步到位 |
| `list_plugins()` | 看已经装了什么 |

因为 `make_plugin` 会**原地**把新工具注册进正在运行的注册表，所以同一个回合里就能用上：

```
你：做一个插件，统计文本字符数和行数
   [make_plugin wordstat]
   ✓ 插件 wordstat 0.1.0 已安装并生效。新增能力：wc_stats
   [wc_stats "你好世界\n第二行"]
   → {"char_count": 8, "line_count": 2}
agent：插件已生效，结果是 8 个字符、2 行。
```

**四道关卡**，都是为了让"装修"不会把房子装坏：

1. **注册前先试跑**：代码在临时注册表里 `register()` 一遍。抛异常就不装，把原始错误还给模型。
2. **空插件拒收**：一个什么都没加（工具/技能/命令/人设）的 register 会被拒绝，不会留下空壳。
3. **照旧记录哈希**：装进插件库后仍受 sha256 保护，事后改动会被发现。
4. **命名与入口校验**：名字、entry 路径、manifest 字段。

**给插件作者的便利**：`add_tool` 和 `add_command` 都同时接受 `fn=` 和 `handler=`。
模型第一次写插件时几乎必然猜 `handler=`，与其让它读第二遍签名，不如两个都收。
