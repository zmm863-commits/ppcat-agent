# wordcount

给 agent 加一个 `count_words` 工具，以及一个关于「篇幅评估」的技能。

## 为什么

模型对"多少字"没有直觉，总是说"大概两百字"。这个插件让它先量、再说。

## 安装

```bash
ppcat plugin add ./examples/plugins/wordcount
ppcat run "用 count_words 统计 README.md 的字数"
```

## 它做什么

- 工具 `count_words(path)`：返回字符数 / 词数 / 汉字数
- 技能 `word-budget`：说明什么时候该先量再答
- 人设补充一句：「涉及篇幅的问题，先量数字再回答」
