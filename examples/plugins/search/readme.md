# search

给 agent 加一个 `search` 工具：在工作区里按关键词检索文本文件，返回相关度最高的
文件、行号和上下文。

## 为什么

没有它，模型找不到文件时只能一个个猜路径——既慢又容易猜错方向。这是本仓库里
最像"真产品"的一个示例：几千个文件里找一句话，一次调用就够。

## 安装

```bash
ppcat plugin add ./examples/plugins/search
ppcat run "在 docs 里找一下 token 估算的说明"
```

## 它做什么

- 工具 `search(query, path?, limit?)`：只读，命中文件按相关度排序
- 技能 `search-first`：说明什么时候该先搜、而不是先猜

## 副作用档

`none`（只读）。崩溃续跑时重做一次无所谓。
