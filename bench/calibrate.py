"""Calibrate `estimate_tokens` against a real provider, properly.

A single "chars per token" constant cannot be right: Chinese is ~1 token per
character, English is ~3.6 chars per token, and code sits between. Also every
request carries a fixed chat-template overhead, so measuring one prompt
conflates the two.

This script measures the SLOPE instead of a single point: each content class is
sent at two very different lengths, and the token difference divided by the
character difference gives tokens-per-character with the fixed overhead cancelled
out. The intercept is reported too, because it is the honest answer to "why is a
one-word prompt already 30 tokens".

    python3 bench/calibrate.py --base-url https://api.agnes-ai.cn/v1 \
        --model agnes-2.5-flash --api-key-env AGNES_API_KEY
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ppcat.budget import estimate_tokens  # noqa: E402
from ppcat.provider import Done, OpenAICompatProvider, ProviderError  # noqa: E402

CN_UNIT = (
    "会话日志是唯一真相，因为它把每一次模型请求都变成可重放的记录。"
    "压缩、恢复、审计这三件事都建立在同一份追加式记录上，"
    "任何一处绕开它就等于埋下一个无法复现的故障。"
)
EN_UNIT = (
    "An append-only session log is the single source of truth because every "
    "model request can be rebuilt from it. Compaction, crash recovery and "
    "audit all depend on that one record. "
)
CODE_UNIT = (
    "def fit(messages, limit):\n"
    "    before = estimate_tokens(messages)\n"
    "    if before <= limit:\n"
    "        return messages, None\n"
    "    working = [dict(m) for m in messages]\n"
)


JSON_UNIT = (
    '{"type":"function","function":{"name":"load_skill","description":"Load a skill",'
    '"parameters":{"type":"object","properties":{"name":{"type":"string","enum":["a","b"]}},'
    '"required":["name"]}}}'
)


def read_key(env_name: str) -> str:
    key = os.environ.get(env_name)
    if key:
        return key
    env_file = Path("/dsh/.env")
    if env_file.exists():
        m = re.search(rf"^{re.escape(env_name)}=(\S+)", env_file.read_text(encoding="utf-8"), re.M)
        if m:
            return m.group(1)
    raise SystemExit(f"no API key: set {env_name} or add it to /dsh/.env")


def count_cjk(text: str) -> int:
    return sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")


def ask_tokens(provider: OpenAICompatProvider, text: str, attempts: int = 4) -> int | None:
    """Only the prompt count matters, so cap the reply at a few tokens.

    Providers rate-limit; a probe is cheap to retry and a calibration run is not
    worth failing over one 429.
    """
    messages = [{"role": "user", "content": text}]
    for attempt in range(attempts):
        try:
            chunks = list(provider.stream(messages, []))
        except ProviderError:
            time.sleep(1.5 * (attempt + 1))
            continue
        done = chunks[-1] if chunks and isinstance(chunks[-1], Done) else None
        if done is not None and done.usage.prompt_tokens is not None:
            return done.usage.prompt_tokens
        time.sleep(1.0)
    return None


def slope(provider: OpenAICompatProvider, unit: str, mult: int) -> dict | None:
    """Two points -> (tokens per char, fixed overhead)."""
    short, long = unit, unit * mult
    t_short = ask_tokens(provider, short)
    t_long = ask_tokens(provider, long)
    if t_short is None or t_long is None:
        return None
    dc = len(long) - len(short)
    dt = t_long - t_short
    if dc <= 0 or dt <= 0:
        return None
    per_char = dt / dc
    overhead = t_short - per_char * len(short)
    return {
        "short_chars": len(short),
        "long_chars": len(long),
        "short_tokens": t_short,
        "long_tokens": t_long,
        "tokens_per_char": per_char,
        "fixed_overhead_tokens": round(overhead, 1),
        "cjk_ratio": round(count_cjk(unit) / max(1, len(unit)), 3),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    parser.add_argument("--mult", type=int, default=6, help="length multiplier for the long probe")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    provider = OpenAICompatProvider(
        model=args.model,
        base_url=args.base_url,
        api_key=read_key(args.api_key_env),
        include_usage=True,
        max_tokens=4,
        timeout_s=180.0,
    )

    classes = {
        "中文": slope(provider, CN_UNIT * 3, args.mult),
        "英文": slope(provider, EN_UNIT * 3, args.mult),
        "代码": slope(provider, CODE_UNIT * 6, args.mult),
        "JSON": slope(provider, JSON_UNIT * 4, args.mult),
    }
    ok = {k: v for k, v in classes.items() if v}
    if not ok:
        print(json.dumps(classes, ensure_ascii=False, indent=2))
        return 1

    cjk_per_char = ok["中文"]["tokens_per_char"] if "中文" in ok else None
    ascii_rates = [v["tokens_per_char"] for k, v in ok.items() if k != "中文"]
    ascii_per_char = sum(ascii_rates) / len(ascii_rates) if ascii_rates else None
    overheads = [v["fixed_overhead_tokens"] for v in ok.values()]

    report = {
        "provider": args.base_url,
        "model": args.model,
        "classes": classes,
        "cjk_tokens_per_char": round(cjk_per_char, 4) if cjk_per_char else None,
        "ascii_tokens_per_char": round(ascii_per_char, 4) if ascii_per_char else None,
        "mean_fixed_overhead_tokens": round(sum(overheads) / len(overheads), 1),
        "old_divisor": 3.4,
        "old_mean_abs_error_pct": 70.6,
    }

    # Validate on three independent samples, so the constant is not tuned to one.
    json_blob = JSON_UNIT
    validation: list[dict] = []
    for label, sample in [
        ("混合中英代码", (CN_UNIT + EN_UNIT + CODE_UNIT) * 2),
        ("纯中文长段", CN_UNIT * 12),
        ("中文+JSON", CN_UNIT * 4 + json_blob * 3),
    ]:
        actual = ask_tokens(provider, sample)
        if not actual:
            continue
        cjk = count_cjk(sample)
        new_estimate = estimate_tokens([{"role": "user", "content": sample}])
        old_estimate = int(len(sample) / 3.4) + 4
        validation.append(
            {
                "label": label,
                "chars": len(sample),
                "cjk_chars": cjk,
                "actual_tokens": actual,
                "old_estimate": old_estimate,
                "old_error_pct": round(100 * (old_estimate - actual) / actual, 1),
                "new_estimate": new_estimate,
                "new_error_pct": round(100 * (new_estimate - actual) / actual, 1),
            }
        )
    report["validation"] = validation
    report["new_mean_abs_error_pct"] = (
        round(sum(abs(v["new_error_pct"]) for v in validation) / len(validation), 1)
        if validation
        else None
    )
    report["old_mean_abs_error_pct"] = (
        round(sum(abs(v["old_error_pct"]) for v in validation) / len(validation), 1)
        if validation
        else None
    )

    out = Path(__file__).resolve().parent / "calibration.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print()
    print(f"  模型 {args.model} @ {args.base_url}")
    print(f"  {'内容':<8}{'短字符':>8}{'长字符':>8}{'短token':>9}{'长token':>9}{'token/字符':>11}{'固定开销':>9}")
    for label, row in classes.items():
        if not row:
            print(f"  {label:<8}  (探测失败)")
            continue
        print(
            f"  {label:<8}{row['short_chars']:>8}{row['long_chars']:>8}"
            f"{row['short_tokens']:>9}{row['long_tokens']:>9}"
            f"{row['tokens_per_char']:>11.3f}{row['fixed_overhead_tokens']:>9.0f}"
        )
    print()
    if cjk_per_char:
        print(f"  中文：{cjk_per_char:.3f} token/字符  （约 {1 / cjk_per_char:.1f} 字符/token）")
    if ascii_per_char:
        print(f"  英文/代码：{ascii_per_char:.3f} token/字符  （约 {1 / ascii_per_char:.1f} 字符/token）")
    print(f"  固定开销：约 {report['mean_fixed_overhead_tokens']:.0f} token/请求")
    if report.get("validation"):
        print()
        print(f"  {'校验样本':<14}{'字符':>7}{'汉字':>6}{'真实':>7}{'旧估算':>8}{'旧偏差':>8}{'新估算':>8}{'新偏差':>8}")
        for v in report["validation"]:
            print(
                f"  {v['label']:<14}{v['chars']:>7}{v['cjk_chars']:>6}{v['actual_tokens']:>7}"
                f"{v['old_estimate']:>8}{v['old_error_pct']:>7}%{v['new_estimate']:>8}{v['new_error_pct']:>7}%"
            )
        print()
        print(f"  平均绝对偏差：旧 {report['old_mean_abs_error_pct']}%  →  新 {report['new_mean_abs_error_pct']}%")
    print()
    print(f"[written] {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
