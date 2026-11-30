"""Does lazy tool mounting actually save anything? Measure, do not assume.

The surprising result this script exists for: with only four tools, a lazy
loader costs MORE than just sending the four schemas. The loader's own
description has to carry a catalog of what could be loaded, and that catalog is
almost as expensive as the tools themselves.

So the honest question is not "is lazy better" but "above how many tools does
lazy start winning". Everything below is measured with the same estimator the
kernel uses at runtime.

    python3 bench/tool_lazy_bench.py
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ppcat.budget import estimate_tokens  # noqa: E402
from ppcat.loop import ensure_tool_loader  # noqa: E402
from ppcat.tools import Tool, ToolRegistry  # noqa: E402

# A realistic spread: a couple of long, precise descriptions and the rest short.
LONG = (
    "Run a shell command in the workspace. Non-interactive, output capped at a few "
    "thousand characters. Use it for inspection, for running tests, and for anything "
    "the other tools cannot express. State is not persistent between calls."
)
SHORT = "Read a UTF-8 text file and return at most the requested number of lines."


def build(count: int, lazy: bool, loader_style: str = "catalog") -> ToolRegistry:
    registry = ToolRegistry()
    for i in range(count):
        registry.add(
            Tool(
                name=f"tool_{i:02d}",
                description=LONG if i % 4 == 0 else SHORT,
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Target path"},
                        "limit": {"type": "integer", "description": "Maximum lines"},
                    },
                    "required": ["path"],
                },
                fn=lambda **_kwargs: "",
                mounted=not lazy,
            )
        )
    if lazy:
        ensure_tool_loader(registry)
        if loader_style == "labels":
            tool = registry._tools["load_tools"]
            catalog = "\n".join(
                f"- `{t.name}`: {' '.join(t.description.split())[:28]}" for t in registry.dormant()
            )
            tool.description = (
                "Load capability tools before using them. The tools below are not loaded "
                f"yet and cannot be called until mounted here.\n\nAvailable:\n{catalog}"
            )
            tool.parameters = {
                "type": "object",
                "properties": {"names": {"type": "array", "items": {"type": "string"}}},
                "required": ["names"],
            }
        if loader_style == "names":
            tool = registry._tools["load_tools"]
            catalog = "\n".join(f"- `{t.name}`" for t in registry.dormant())
            tool.description = (
                "Load capability tools before using them. Tools below are not loaded "
                f"yet and cannot be called until mounted here.\n\nAvailable:\n{catalog}"
            )
            tool.parameters = {
                "type": "object",
                "properties": {
                    "names": {"type": "array", "items": {"type": "string"}}
                },
                "required": ["names"],
            }
    return registry


def fixed_cost(registry: ToolRegistry) -> int:
    """Tokens the request pays before any message content."""
    baseline = estimate_tokens([])
    return max(0, estimate_tokens([], registry.schema()) - baseline)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    rows = []
    for count in (2, 4, 6, 8, 12, 16, 24, 32, 48):
        eager = fixed_cost(build(count, lazy=False))
        lazy_only = build(count, lazy=True)
        lazy_after = build(count, lazy=True, loader_style="labels")
        # The realistic case: a task mounts two tools, not all of them.
        lazy_after.mount([f"tool_{i:02d}" for i in range(min(2, count))])
        rows.append(
            {
                "tools": count,
                "eager": eager,
                "lazy_catalog": fixed_cost(lazy_only),
                "lazy_labels": fixed_cost(build(count, lazy=True, loader_style="labels")),
                "lazy_names_only": fixed_cost(build(count, lazy=True, loader_style="names")),
                "lazy_after_two": fixed_cost(lazy_after),
            }
        )

    # A lazy task needs ONE MORE round trip, and that extra request re-sends the
    # whole conversation. Comparing fixed cost per request is therefore
    # misleading -- which is exactly what the real-model A/B showed. Model a
    # two-step task instead: eager pays 2 x E, lazy pays L + 2 x L2.
    for row in rows:
        row["eager_two_steps"] = 2 * row["eager"]
        row["lazy_two_steps"] = row["lazy_names_only"] * 0 + row["lazy_labels"] + 2 * row["lazy_after_two"]
        row["two_step_saving_pct"] = round(
            100 * (1 - row["lazy_two_steps"] / row["eager_two_steps"]), 1
        )

    crossover = next((r["tools"] for r in rows if r["two_step_saving_pct"] > 0), None)

    if args.json:
        print(json.dumps({"rows": rows, "crossover_tools": crossover}, ensure_ascii=False, indent=2))
        return 0

    print()
    print("  每次请求的固定开销（token），估算器与内核运行时同一份")
    print()
    print(
        f"  {'工具数':>6}{'全部常驻':>10}{'懒加载(全描述)':>16}{'懒加载(短标签)':>16}"
        f"{'懒加载+挂2个':>14}{'省':>8}"
    )
    for row in rows:
        saving = 100 * (1 - row["lazy_after_two"] / row["eager"])
        print(
            f"  {row['tools']:>6}{row['eager']:>10}{row['lazy_catalog']:>16}"
            f"{row['lazy_labels']:>16}{row['lazy_after_two']:>14}{saving:>7.0f}%"
        )
    print()
    print()
    print(f"  {'工具数':>6}{'全量·2步':>12}{'懒加载·2步(含多一次往返)':>26}{'省':>8}")
    for row in rows:
        print(
            f"  {row['tools']:>6}{row['eager_two_steps']:>12,}"
            f"{row['lazy_two_steps']:>26,}{row['two_step_saving_pct']:>7.0f}%"
        )
    print()
    if crossover:
        print(f"  按真实形态（任务 2 步 + 1 次往返）算，盈亏平衡点：工具数 ≥ {crossover}。")
    else:
        print("  在所有测试规模下，懒加载都没有更便宜。")
    print()
    print("  结论直接用：工具少于临界值时，别加加载器 —— 它自己的目录就是成本。")
    print()

    out = Path(__file__).resolve().parent / "tool_lazy_result.json"
    out.write_text(
        json.dumps({"rows": rows, "crossover_tools": crossover}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"[written] {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
