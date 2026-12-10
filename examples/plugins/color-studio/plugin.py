"""色板工坊：给 agent 加上「会配色」的能力。

纯标准库实现——不引 Pillow / colour 等第三方，符合 ppcat 零依赖气质。
工具覆盖：取色解析、WCAG 对比度、配套色生成、代码导出。
侧栏 panel.html 提供可视调色板（安装即见，立竿见影）。
"""

from __future__ import annotations

import colorsys
import re

# --- 颜色解析 ---------------------------------------------------------------

_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def _parse_color(raw: str) -> tuple[int, int, int]:
    """接受 #rgb / #rrggbb / rgb(r,g,b) / 中文色名（常见几种）。返回 (r,g,b) 0-255。"""
    s = (raw or "").strip()
    named = {
        "黑": (0, 0, 0),
        "白": (255, 255, 255),
        "红": (220, 38, 38),
        "绿": (34, 197, 94),
        "蓝": (37, 99, 235),
        "黄": (234, 179, 8),
        "橙": (249, 115, 22),
        "紫": (168, 85, 247),
        "灰": (107, 114, 128),
    }
    if s in named:
        return named[s]
    m = _HEX_RE.match(s)
    if m:
        h = m.group(1)
        if len(h) == 3:
            h = "".join(ch * 2 for ch in h)
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    m = re.match(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)", s, re.I)
    if m:
        r, g, b = (int(m.group(i)) for i in (1, 2, 3))
        if all(0 <= v <= 255 for v in (r, g, b)):
            return (r, g, b)
    raise ValueError(f"看不懂颜色：{raw!r}（支持 #rgb / #rrggbb / rgb(r,g,b) / 中文色名）")


def _to_hex(rgb: tuple[int, int, int]) -> str:
    return "#{:02x}{:02x}{:02x}".format(*rgb)


def _to_hsl(rgb: tuple[int, int, int]) -> tuple[float, float, float]:
    r, g, b = (v / 255.0 for v in rgb)
    h, l, s = colorsys.rgb_to_hls(r, g, b)
    return (h * 360.0, s * 100.0, l * 100.0)


def _from_hsl(h: float, s: float, l: float) -> tuple[int, int, int]:
    r, g, b = colorsys.hls_to_rgb((h % 360.0) / 360.0, l / 100.0, s / 100.0)
    return (round(r * 255), round(g * 255), round(b * 255))


def _luminance(rgb: tuple[int, int, int]) -> float:
    """WCAG 相对亮度。"""
    def channel(v: int) -> float:
        x = v / 255.0
        return x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def _contrast(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    la, lb = _luminance(a), _luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def _fg_on(bg: tuple[int, int, int]) -> tuple[int, int, int]:
    """背景上用黑字还是白字更清楚。"""
    return (0, 0, 0) if _contrast(bg, (0, 0, 0)) >= _contrast(bg, (255, 255, 255)) else (255, 255, 255)


def _palette(base: tuple[int, int, int]) -> dict[str, list[tuple[int, int, int]]]:
    h, s, l = _to_hsl(base)
    def at(hh: float, ss: float, ll: float) -> tuple[int, int, int]:
        return _from_hsl(hh, max(0, min(100, ss)), max(0, min(100, ll)))

    fg = _fg_on(base)
    return {
        "base": [base],
        "complementary": [base, at(h + 180, s, l)],
        "analogous": [at(h - 30, s, l), base, at(h + 30, s, l)],
        "triadic": [base, at(h + 120, s, l), at(h + 240, s, l)],
        "shades": [at(h, s, ll) for ll in (20, 35, 50, 65, 80)],
        "surface": [at(h, max(8, s * 0.25), 96), at(h, max(6, s * 0.2), 12), fg],
    }


def _fmt_contrast(ratio: float) -> str:
    aa = "AA 正文 ✅" if ratio >= 4.5 else "AA 正文 ❌"
    aa_large = "AA 大字 ✅" if ratio >= 3.0 else "AA 大字 ❌"
    aaa = "AAA ✅" if ratio >= 7.0 else "AAA ❌"
    return f"{ratio:.2f}:1 · {aa} · {aa_large} · {aaa}"


# --- 工具实现 ---------------------------------------------------------------


def register(ctx):
    ctx.add_persona_line(
        "用户做界面/美术时需要配色：先用 color_check 看对比度是否过 WCAG，"
        "再用 color_export 生成 CSS 变量；侧栏有色板面板可以目视。"
    )

    def color_check(color="#3b82f6", against=None):
        """解析颜色，给出 WCAG 对比度、推荐前景色、配套色板。"""
        try:
            base = _parse_color(color)
        except ValueError as exc:
            return f"ERROR: {exc}"
        fg = _fg_on(base)
        white = (255, 255, 255)
        black = (0, 0, 0)
        lines = [
            f"主色 {_to_hex(base)}  rgb{base}  hsl({_to_hsl(base)[0]:.0f}°, "
            f"{_to_hsl(base)[1]:.0f}%, {_to_hsl(base)[2]:.0f}%)",
            f"推荐前景 {_to_hex(fg)}  对白字 {_fmt_contrast(_contrast(base, white))}",
            f"                 对黑字 {_fmt_contrast(_contrast(base, black))}",
        ]
        if against:
            try:
                other = _parse_color(against)
                lines.append(f"与 {against} 对比 {_fmt_contrast(_contrast(base, other))}")
            except ValueError as exc:
                lines.append(f"(against 参数错误: {exc})")
        pal = _palette(base)
        for name, colors in pal.items():
            lines.append(f"  {name:14s} " + " ".join(_to_hex(c) for c in colors))
        return "\n".join(lines)

    def color_export(color="#3b82f6", fmt="css"):
        """把主色导出为 CSS 变量 / Tailwind 配置 / 纯色列表。"""
        try:
            base = _parse_color(color)
        except ValueError as exc:
            return f"ERROR: {exc}"
        pal = _palette(base)
        fmt = (fmt or "css").lower()
        if fmt == "css":
            h, s, l = _to_hsl(base)
            parts = [":root {"]
            parts.append(f"  --color-brand: {_to_hex(base)};")
            parts.append(f"  --color-brand-hsl: {h:.0f} {s:.0f}% {l:.0f}%;")
            parts.append(f"  --color-brand-fg: {_to_hex(_fg_on(base))};")
            # 100=最亮 → 500=最暗（与 Tailwind / 习惯一致）
            for i, c in enumerate(reversed(pal["shades"]), 1):
                parts.append(f"  --color-brand-{i * 100}: {_to_hex(c)};")
            parts.append("}")
            return "\n".join(parts)
        if fmt in ("tailwind", "tw"):
            shades = list(reversed(pal["shades"]))  # 100=light … 500=dark
            body = ",\n".join(
                f'        "{(i + 1) * 100}": "{_to_hex(c)}"' for i, c in enumerate(shades)
            )
            return (
                "// tailwind.config 片段\n"
                "theme: {\n  extend: {\n    colors: {\n      brand: {\n"
                f'        DEFAULT: "{_to_hex(base)}",\n{body}\n'
                "      }\n    }\n  }\n}"
            )
        if fmt == "list":
            return "\n".join(
                _to_hex(c)
                for group in pal.values()
                for c in group
            )
        return f"ERROR: 未知格式 {fmt}（可选 css / tailwind / list）"

    def cmd_color(args):
        """/color #3b82f6 —— 不走模型，立刻出对比度和色板。"""
        raw = (args or "").strip() or "#3b82f6"
        return color_check(raw)

    ctx.add_command(
        name="color",
        description="立刻检查一个颜色的 WCAG 对比度和配套色（不经过模型，不花 token）",
        handler=cmd_color,
        args_hint="#3b82f6 或 蓝",
    )

    ctx.add_tool(
        name="color_check",
        description="解析颜色并给出 WCAG 对比度、推荐前景色、互补/类似/三角/明暗色板。",
        parameters={
            "type": "object",
            "properties": {
                "color": {"type": "string", "description": "主色：#rgb / #rrggbb / rgb() / 中文色名"},
                "against": {"type": "string", "description": "可选，与另一颜色的对比度"},
            },
            "required": ["color"],
        },
        fn=color_check,
        effect="none",  # 纯计算，不碰任何状态
    )

    ctx.add_tool(
        name="color_export",
        description="把颜色导出为 CSS 变量、Tailwind 配置或纯色列表。",
        parameters={
            "type": "object",
            "properties": {
                "color": {"type": "string", "description": "主色"},
                "fmt": {"type": "string", "description": "css | tailwind | list，默认 css"},
            },
            "required": ["color"],
        },
        fn=color_export,
        effect="none",  # 只算出字符串，写文件由 write_file 单独做
    )

    ctx.add_skill(
        name="color-studio",
        description="配色与可读性检查：什么时候用 color_check / color_export，以及 WCAG 标准速查",
        body=(
            "## 何时用\n"
            "用户问「这个颜色行不行 / 会不会看不清 / 给我一套配色 / 导出 CSS」时用。\n\n"
            "## WCAG 速查\n"
            "- 正文 AA：对比度 ≥ 4.5:1\n"
            "- 大字 AA：≥ 3:1（≥24px 或 ≥18.66px 粗体）\n"
            "- AAA 正文：≥ 7:1\n\n"
            "## 工作流\n"
            "1. `color_check` 看主色对白/黑字是否达标\n"
            "2. 不达标就从返回的 shades 里挑更亮/更暗的\n"
            "3. 定稿后用 `color_export` 生成 CSS 或 Tailwind 片段\n"
            "4. 需要目视时提醒用户：侧栏有色板面板\n"
        ),
    )
