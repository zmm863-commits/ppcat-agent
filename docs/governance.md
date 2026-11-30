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
