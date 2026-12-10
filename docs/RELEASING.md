# 发布到 PyPI（已就绪，尚未执行）

**状态：包已构建并通过校验，只差一个 token。** 见下方"现在差什么"。

## 为什么发

GitHub 安装要三步（clone → cd → pip install .），PyPI 只要一行：

```bash
pip install ppcat-agent
```

对"扩散优先"这个目标，这是 Python 世界里成本最低的一步。

## 现在差什么

只有一件事：**PyPI token**。

1. 注册 <https://pypi.org/account/register/>
2. 生成 token：<https://pypi.org/manage/account/token/>
   - Scope 选 **Entire account**（首次发布必须，项目还不存在）
3. 存到文件，**不要贴进聊天或提交到仓库**：

```bash
printf '%s' 'pypi-xxxx' > ~/.pypi-token && chmod 600 ~/.pypi-token
```

## 构建

```bash
python3 scripts/build_wheel.py     # dist/ppcat_agent-0.2.0-py3-none-any.whl
python3 scripts/build_sdist.py     # dist/ppcat_agent-0.2.0.tar.gz
twine check dist/*                 # 必须两项都 PASSED
```

两个脚本都只用标准库——本机没有构建工具链，这也顺带证明包能在任何地方构建。

## 上传

```bash
HTTPS_PROXY=http://127.0.0.1:7890 \
TWINE_USERNAME=__token__ \
TWINE_PASSWORD=$(cat ~/.pypi-token) \
twine upload dist/ppcat_agent-0.2.0-py3-none-any.whl dist/ppcat_agent-0.2.0.tar.gz
```

（`HTTPS_PROXY` 是本机网络需要；换台机器可以去掉。上面的 `0.2.0` 是历史产物，
发布前按 galley 里的版本号重新构建。）

## 打标签

上传成功后**立刻**打 release tag，别等下一次周期才想起来：

```bash
VERSION=$(python3 -c "import ppcat; print(ppcat.__version__)")
git tag -a "v$VERSION" -m "ppcat-agent $VERSION"
git push git@github.com:zmm863-commits/ppcat-agent.git "v$VERSION"   # HTTPS 推不上去时代理或 SSH
```

有 tag 才有「哪一版对应哪次改动」；没有 tag 的仓库，用户装到的 `main`
永远是昨天下午的样子，而 issue 里说的是三个月前。

## 发布前已验过

| 检查 | 结果 |
|---|---|
| `twine check`（wheel / sdist） | PASSED，无警告 |
| 从 sdist 装进干净 venv | 成功 |
| 装完 `ppcat init` + `ppcat run` | 正常，会话日志落盘 |
| README 作为项目长描述嵌入 | 16,106 字符 |
| 包名 `ppcat-agent` | PyPI 上未被占用 |

## 三条不可逆的规矩

1. **版本号发出去就绑定了。** 打错只能发下一个版本，不能覆盖。
2. **名字被抢就要不回来。**
3. **发上去删不干净。**

## 想更稳一点

先发 TestPyPI（`test.pypi.org`，需要另一个 token），验证页面渲染和安装，再发正式：

```bash
twine upload --repository testpypi dist/*
pip install -i https://test.pypi.org/simple/ ppcat-agent
```
