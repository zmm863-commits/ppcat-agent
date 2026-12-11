# quicknote

把速记存成工作区里的 Markdown，带一个不经过模型的 `/note` 命令。

## 为什么

"记一下"是最常见的需求，也是最不该花 token 的需求：不需要模型理解、不需要推理，
只需要一个符合约定的文件名。所以它有两个入口——`/note` 命令直接写，`save_note`
工具让模型在对话中顺手存。

## 安装

```bash
ppcat plugin add ./examples/plugins/quicknote
ppcat run "帮我记一下：明天要给 search 插件补测试"
```

命令行里也可以直接用（不花 token）：

```bash
ppcat run "/note 明天的待办 | 1. 补 search 的测试 2. 看 plugin-ui 的 403"
```

## 它做什么

- 命令 `/note 标题 | 正文`：直接写文件，不经过模型
- 工具 `save_note(title, body)`：让模型在对话里保存
- 文件落在 `notes/<日期>-<标题>.md`，带 front matter

## 副作用档

`external`——这可能是三档里最反直觉的一个。

`save_note` 不覆盖同名文件，而是追加成 `标题-2.md`、`标题-3.md`：对速记来说这是对的
（谁也不想覆盖昨天的笔记），但它意味着**同样的参数跑两次，结果不同**。所以它不属于
`idempotent`，归到 `external`（"重跑不安全"）。

后果是好的：崩溃续跑时，一个可能已经写过的调用不会被默默重做，而是如实报告
"状态未知"，让人去看一眼。
