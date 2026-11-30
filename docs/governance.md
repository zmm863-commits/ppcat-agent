# 审批门：让 agent 有门锁

插件能**加**能力之后，还缺一件事：**拦**能力。没有拦截，就没有治理——
不能审计、不能脱敏、不能"删东西之前问一句"。

## 一个钩子，三种规则

门禁实现在 `ppcat/hooks.py`，挂在工具执行之前（`ToolRegistry._run_one`）。
规则按顺序判，第一条反对就生效：

```python
Policy(
    deny=["bash"],                # 这个工具彻底不许用
    allow=["list_dir", "read_file"],  # 白名单：只允许这些
    ask=["edit"],                 # 用之前问一声（终端）
    dangerous=True,               # 拦截破坏性命令
    approver=stdin_approver,      # 谁来回答"问一声"
)
```

## 危险模式清单

不是沙箱，是**减速带**——拦住三种最常见的"把机器搞坏"。

| 模式 | 拦什么 |
|---|---|
| `rm -rf` | 递归强删 |
| `mkfs.*` / `dd of=/dev/` | 格式化、直写块设备 |
| `:(){ :\|:& };:` | fork 炸弹 |
| `curl ... \| sh` | 把网上下载的脚本直接执行 |
| `shutdown` / `reboot` | 关机 |
| `git push --force` | 强推覆盖远端 |

**它拦不住有意为之的模型**，这点必须说清楚：Python 进程无法把自己关进沙箱。
它的价值是拦住误伤和"一句话没说清就动手"。

## 三种使用方式

```bash
# 命令行
ppcat run "..." --deny-tool bash
ppcat run "..." --block-dangerous
ppcat run "..." --confirm-tool edit     # 终端里逐次询问
```

```toml
# ppcat.toml
deny_tools = ["bash"]
confirm_tools = ["edit"]
block_dangerous = true
```

设置页里也有三项：禁止工具、需批准、拦截危险命令。

## 拦截之后发生了什么

工具返回给模型的是一条明确的结果，不是一个静默失败：

```
BLOCKED: 命令命中危险模式（rm -rf），已拦截。如果确实要执行，请用户明确要求。
```

模型会把它当成事实转述给用户（实测：它会说"被安全机制拦截了，要我确认吗"），
而不会假装命令执行成功。同时拦截记录进 `GET /api/policy`，界面上能看到。

## 没有交互通道时

`ask` 在 Web 里没有终端可以弹问——这时门禁**默认拒绝**并告诉模型：
"请先把要执行的内容告诉用户，让用户确认后再调用"。
**宁可挡住，也不假装问过了。**

---

## 两道护栏：防止 agent 把自己的工作撤了

实测发生过一次：agent 写好了修复，然后执行 `git checkout -- .` 把改动全撤了，
因为代码回到干净状态、测试当然是绿的，**完成门报了 `verified`**。

完成门证明"测试通过"，证明不了"工作还在"。所以补了两道护栏。

### 护栏一：破坏性 git 命令进入危险模式

`--block-dangerous` 现在会拦这些（它们毁的不是机器，是**正在进行的工作**）：

| 命令 | 后果 |
|---|---|
| `git checkout -- <路径>` / `git checkout .` | 丢弃工作区改动 |
| `git reset --hard` | 丢弃提交 |
| `git clean -fd` | 删除未跟踪文件 |
| `git restore`（非 `--staged`） | 丢弃工作区改动 |
| `git stash drop` / `clear` | 删除暂存 |

不拦的：`git status`、`git diff`、`git log`、`git checkout <分支>`、`git restore --staged`。

```bash
ppcat run "..." --block-dangerous
```

### 护栏二：变更审计

每轮结束打印它到底改了什么：

```
[audit] 3 个文件变更，+42 −7
        ppcat/modelsettings.py
        tests/test_agentkit.py
```

加 `--require-changes` 之后，**零变更会直接判失败**（退出码 3）：

```
[audit] 本轮没有任何文件变更，但要求有变更。
        常见原因：agent 把改动撤销了（例如 git checkout -- .），
        或它只是在讨论而没有动手。
```

注意：agent 自己写的会话日志（`.ppcat/`、`.agentkit/`、`__pycache__/`）不算变更——
否则审计永远为真，等于没有。

不是 git 仓库时审计自动跳过，不会报错。
