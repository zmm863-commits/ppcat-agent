# 可移植性：已经处理掉的差异

内核的目标是「拿到手就能在任意一台机器上跑」。大部分是白送的（标准库一样），
少数几处会**静默变形**——这类才需要显式处理。

## 1. Python 版本下限

| 依赖 | 谁需要 | 处理 |
|---|---|---|
| `tomllib` | Python 3.11+ | `ppcat/tomlfx.py`：原生可用就用原生，否则用子集解析器 |
| PEP 604 注解（`Path \| None`） | 3.10+ 运行时求值 | 每个模块 `from __future__ import annotations` |
| `dataclass(slots=True)` / `match` | 3.10+ | 不使用（有测试守着） |

`ppcat.tomlfx` 的子集支持：`[section]`、字符串、数字、布尔、数组、注释。
**不支持**点号键、内联表、多行字符串、日期——遇到会明确报错，不会猜。

测试里有三条守卫：

- 所有源码用 `ast.parse(feature_version=(3, 9))` 能解析
- 每个模块都有 `from __future__ import annotations`
- 没有 `match` / `isinstance(x, A | B)` / `slots=True`

## 2. Shell 语义

`subprocess.run(cmd, shell=True)` 在 Windows 上落到 `cmd.exe`，
`grep`/`sed`/`find` 都不存在。`ppcat/plat.py` 把解释器选择显式化：

```python
shell_argv("ls")     # POSIX -> ["/bin/sh", "-c", "ls"]
                     # Windows -> ["cmd.exe", "/c", "ls"]
```

并且 `shell_hint()` 会把这条差异写进 system prompt，让模型自己换写法，
而不是等它调用失败三次才反应过来。

## 3. 时间戳

```python
# 之前
time.strftime("%Y-%m-%dT%H:%M:%S%z")
# Windows 上 %z 可能为空，格式随平台变化
```

现在统一走 `plat.utc_timestamp()`，固定 `2026-11-29T00:18:52+0000`。
日志格式是内核的对外契约，不能随平台漂移。

## 4. 密钥文件权限

`os.chmod(path, 0o600)` 在 Windows 只切换只读位，文件仍然对同机用户可读。
`plat.set_private_perms()` 在 Windows 上补一次 `icacls`，**失败时返回原因并打印警告**，
而不是让"已设置 0600"这句话变成谎话。

## 5. 子进程输出解码

Windows 中文环境下子进程输出常是 GBK/cp936。`plat.decode()` 依次尝试
utf-8 → utf-8-sig → 系统首选编码 → cp1252，最后用 `errors="replace"` 兜底。
永远不抛异常，永远有可读内容。

## 已知未处理

| 项 | 影响 | 说明 |
|---|---|---|
| Windows 上的路径长度上限 | 深层目录可能失败 | 需要 `\\\\?\\` 前缀 |

这三条在 Linux/macOS 上不是问题，在 Windows 上是真实风险。

## 已修（曾是"已知未处理"）

| 项 | 修法 |
|---|---|
| `ppcat.toml` 非原子写 | `modelsettings.atomic_write_text()`：同目录唯一临时文件 + fsync + `os.replace` |
| 同一会话双进程写 | `plat.lock_file()`：POSIX 用 `fcntl.flock`，Windows 用 `msvcrt.locking`；拿不到锁立即报错，不静默交错 |
| Windows 上 0600 谎报成功 | `set_private_perms()` 检查 `icacls` 返回码，非 0 时明确上报失败 |
