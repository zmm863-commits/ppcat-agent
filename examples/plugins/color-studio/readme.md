# color-studio

给 agent 加上「会配色」的能力：WCAG 对比度检查、配套色生成、一键导出 CSS / Tailwind，
并带一个侧栏可视色板面板。

## 为什么

模型会说「用一个对比度高的颜色」，但给不出数字；美术定稿后写样式还要手抄色值。
这个插件把「能不能看清」变成可计算的结论，把「抄色值」变成一键导出。

## 安装

```bash
ppcat plugin add ./examples/plugins/color-studio
ppcat tools --plugin color-studio
ppcat tool color_check --plugin color-studio --args '{"color":"#c84b31"}'
```

Web 壳里打开侧栏，能看到「色板工坊」面板——点色块复制，调色实时出对比度。

## 它做什么

| 入口 | 作用 |
|------|------|
| 工具 `color_check` | 解析颜色 → WCAG 对比度、推荐前景、互补/类似/三角/明暗阶 |
| 工具 `color_export` | 导出 CSS 变量 / Tailwind 配置 / 纯色列表 |
| 命令 `/color #3b82f6` | 不走模型，立刻出检查结果（不花 token） |
| 技能 `color-studio` | 教模型 WCAG 标准与配色工作流 |
| 面板 `panel.html` | 可视调色板，点击复制 / 导出 / 插入对话 |

## 支持的颜色写法

`#rgb` · `#rrggbb` · `rgb(r,g,b)` · 中文色名（黑/白/红/绿/蓝/黄/橙/紫/灰）

## 权限

```toml
permissions = []
```

纯本地计算，只读工作区，不需要额外权限。

## 依赖

无。只用 Python 标准库（`colorsys` / `re`），与 ppcat 零依赖气质一致。
