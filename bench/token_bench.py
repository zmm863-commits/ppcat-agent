"""Measured evidence for the "simple and fast" claim.

Compares two ways to give one agent 40 skills:

  full    -- every skill body pasted into the system prompt
  catalog -- one line per skill, body fetched by a tool call when needed

Both run through the real harness (real Agent, real SessionLog, real tool
execution). The token counts come from the loop's own accounting, which falls
back to `budget.estimate_tokens` when the provider reports no usage -- so this
measures the size of the request actually assembled, not a guess about it.

Run:  python3 bench/token_bench.py
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ppcat import (  # noqa: E402
    Agent,
    MockProvider,
    SkillRegistry,
    Turn,
    default_tools,
    new_session,
    register_skill_tool,
)
from ppcat.budget import estimate_tokens  # noqa: E402

PERSONA = (
    "You are a precise engineering assistant. Load a skill before doing work it "
    "covers, then follow it exactly."
)

SKILL_COUNT = 40
SKILL_CHARS = 3000      # ~ 一篇中等长度的操作手册
TURNS = 10
USED_SKILL = "skill-07"


def make_skills(count: int = SKILL_COUNT, chars: int = SKILL_CHARS) -> SkillRegistry:
    """Synthetic skills with realistic size, so the arithmetic is reproducible."""
    skills = SkillRegistry()
    for i in range(count):
        body = f"# Skill {i}\n\n" + ("步骤说明与判据。" * (chars // 8))
        skills.add(
            name=f"skill-{i:02d}",
            description=f"Task class {i}: when to use it and what it produces",
            body=body,
        )
    return skills


def script_for(mode: str, turns: int) -> list[Turn]:
    """Same task in both modes; `load_skill` only exists in catalog mode.

    The skill is loaded once on the first turn (a model does not re-read a
    manual it already has), and the body then stays in the transcript -- which
    costs tokens too, and is counted here.
    """
    turns_script: list[Turn] = []
    for t in range(turns):
        if mode == "catalog" and t == 0:
            turns_script.append(
                Turn(tool_calls=[{"name": "load_skill", "arguments": {"name": USED_SKILL}}])
            )
        turns_script.append(
            Turn(tool_calls=[{"name": "bash", "arguments": {"command": "echo checking"}}])
        )
        turns_script.append(Turn(text=f"第 {t + 1} 轮完成"))
    return turns_script


def measure(mode: str, skills: SkillRegistry, turns: int, workspace: Path) -> dict:
    session = Path(tempfile.mkdtemp(prefix="ppcat-bench-")) / "session.jsonl"
    log = new_session(
        session,
        persona=PERSONA,
        skills=skills if mode == "catalog" else None,
        model="bench",
        extra_prompt=skills.full_text() if mode == "full" else "",
    )
    tools = default_tools(workspace)
    if mode == "catalog":
        register_skill_tool(tools, skills)

    agent = Agent(
        provider=MockProvider(script_for(mode, turns)),
        tools=tools,
        log=log,
        token_limit=10**9,  # measure the raw request; compaction is a separate topic
        max_steps=6,
    )
    per_turn: list[int] = []
    for t in range(turns):
        result = agent.run(f"第 {t + 1} 轮任务，请按技能流程处理")
        per_turn.append(result.prompt_tokens)
    system_tokens = estimate_tokens([{"role": "system", "content": log.system_prompt()}])
    log.close()
    return {
        "mode": mode,
        "system_tokens": system_tokens,
        "per_turn": per_turn,
        "total": sum(per_turn),
        "first_turn": per_turn[0],
        "steady_turn": per_turn[-1],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skills", type=int, default=SKILL_COUNT)
    parser.add_argument("--chars", type=int, default=SKILL_CHARS)
    parser.add_argument("--turns", type=int, default=TURNS)
    parser.add_argument("--json", action="store_true", help="machine-readable only")
    args = parser.parse_args()

    skills = make_skills(args.skills, args.chars)
    workspace = Path(tempfile.mkdtemp(prefix="ppcat-bench-ws-"))
    full = measure("full", skills, args.turns, workspace)
    catalog = measure("catalog", skills, args.turns, workspace)

    catalog_chars = len(skills.catalog())
    full_chars = len(skills.full_text())
    saved_pct = 100 * (1 - catalog["total"] / full["total"])

    report = {
        "skills": len(skills),
        "chars_per_skill": args.chars,
        "turns": args.turns,
        "catalog_chars": catalog_chars,
        "full_chars": full_chars,
        "full": full,
        "catalog": catalog,
        "saved_prompt_tokens": full["total"] - catalog["total"],
        "saved_pct": round(saved_pct, 1),
        "ratio": round(full["total"] / catalog["total"], 1),
    }

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print()
    print("=" * 68)
    print(f"  40 个技能 · 每个 ~{args.chars} 字 · 连续 {args.turns} 轮对话")
    print("=" * 68)
    print(f"  技能正文合计      {full_chars:>10,} 字符")
    print(f"  技能目录合计      {catalog_chars:>10,} 字符")
    print(f"  目录 / 正文       {catalog_chars / full_chars:>10.1%}")
    print()
    print(f"  {'':<26}{'全量注入':>14}{'目录+按需':>14}{'省':>10}")
    rows = [
        ("系统提示词（每轮都付）", full["system_tokens"], catalog["system_tokens"]),
        ("第 1 轮请求", full["first_turn"], catalog["first_turn"]),
        (f"第 {args.turns} 轮请求（稳定态）", full["steady_turn"], catalog["steady_turn"]),
        (f"{args.turns} 轮累计 prompt", full["total"], catalog["total"]),
    ]
    for label, f_val, c_val in rows:
        saved = "—" if not f_val else f"{100 * (1 - c_val / f_val):.0f}%"
        print(f"  {label:<26}{f_val:>14,}{c_val:>14,}{saved:>10}")
    print()
    print(f"  {args.turns} 轮下来，目录方案少花 {report['saved_prompt_tokens']:,} 个 prompt token"
          f"（{report['saved_pct']}%，{report['ratio']} 倍）")
    print(f"  折算成钱：按 $0.28/百万输入 token 算，这 {args.turns} 轮省 "
          f"${report['saved_prompt_tokens'] / 1_000_000 * 0.28:.4f}")
    print("=" * 68)
    print()

    out = Path(__file__).resolve().parent / "result.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[written] {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
