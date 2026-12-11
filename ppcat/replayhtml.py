"""Render a session log as one self-contained HTML page.

Why this exists: the log is the only source of truth, but `ppcat replay` prints
it as a text stream, and nobody reads a text stream. The interesting facts --
which step was expensive, what compaction threw away, where a retry happened --
are all already recorded. This module only re-arranges them.

Constraints that shaped it:

* no dependencies, no CDN, no JavaScript. One file you can email, attach to an
  issue, or open on a phone after `scp`.
* everything the agent saw is escaped on the way in. The log contains whatever
  a model wrote, including text that looks like markup.
* the page says what it does NOT show. A report that looks complete while
  hiding a gap is worse than a plain log.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import html
import time
from pathlib import Path
from typing import Any

from .events import (
    ASSISTANT_MESSAGE,
    CHECK,
    COMPACTION,
    EFFECT,
    ERROR,
    LOOP_END,
    RETRY,
    SESSION_START,
    TOOL_RESULT,
    USER_MESSAGE,
)
from .log import Event, read_events
from .report import analyze

# One page, phone-width first: 720px reads on a laptop and on a phone without
# a horizontal scrollbar.
WIDTH = 720
OUTPUT_CLIP = 400


def _esc(text: Any) -> str:
    return html.escape(str(text if text is not None else ""), quote=True)


def _clip(text: Any, limit: int = OUTPUT_CLIP) -> str:
    body = str(text or "").strip()
    if len(body) <= limit:
        return body
    return body[:limit] + f"\n… 省略 {len(body) - limit} 字符"


def _stamp(raw: str) -> str:
    """2026-12-04T00:59:18+0000 -> 2026-12-04 00:59 (the offset is noise here)."""
    text = str(raw or "")
    if "T" in text and len(text) >= 16:
        return text[:16].replace("T", " ")
    return text


def _bar(value: int, peak: int, colour: str) -> str:
    """A token bar. CSS width only: no chart library, no canvas."""
    pct = 0 if peak <= 0 else max(2, round(value * 100 / peak))
    return (
        f'<span style="display:block;height:6px;background:#eef2f8;border-radius:3px;">'
        f'<span style="display:block;height:6px;width:{pct}%;background:{colour};'
        f'border-radius:3px;"></span></span>'
    )


def _header(model: str, started: str, steps: int, report) -> str:
    cost = report.cost()
    # 成本是估算还是 provider 报的，直接写在标签上：一个看起来精确、其实靠估算
    # 的数字，比一个明确写着「估算」的数字更容易被当真。
    estimated = report.usage_sources.get("estimated", 0)
    cost_label = "花费（估算）" if estimated or not report.usage_sources else "花费"
    cells = [
        ("总输入 token", f"{report.prompt_tokens:,}"),
        ("总输出 token", f"{report.completion_tokens:,}"),
        ("工具调用", f"{report.tool_call_count}"),
        (cost_label, f"${cost:.4f}"),
    ]
    cards = "".join(
        f'<td style="padding:12px 10px;background:#f7f9fd;border:1px solid #e3eaf5;'
        f'border-radius:10px;width:25%;vertical-align:top;">'
        f'<div style="font-size:12px;color:#7a869c;">{_esc(label)}</div>'
        f'<div style="font-size:20px;font-weight:700;color:#132039;margin-top:4px;">'
        f"{_esc(value)}</div></td>"
        for label, value in cells
    )
    return f"""<section style="margin:0 0 18px;">
  <div style="font-size:12px;letter-spacing:.18em;color:#7c3aed;font-weight:700;">PPCAT AGENT · 会话复盘</div>
  <h1 style="margin:8px 0 6px;font-size:26px;color:#0c1a33;font-weight:800;line-height:1.35;">这一步花了多少，日志里都有</h1>
  <div style="font-size:13px;color:#6b7890;">模型 {_esc(model or "未知")} · 开始 {_esc(started or "未记录")} · {steps} 步</div>
</section>
<table style="width:100%;border-collapse:separate;border-spacing:6px 0;margin:0 0 20px;"><tr>{cards}</tr></table>"""


def _user_block(text: str) -> str:
    return f"""<div style="margin:18px 0 10px;padding:12px 14px;background:#eef4ff;border-left:3px solid #2563eb;border-radius:6px;">
  <div style="font-size:11px;color:#4a6fa5;letter-spacing:.1em;margin-bottom:4px;">你</div>
  <div style="font-size:14px;color:#182338;line-height:1.7;white-space:pre-wrap;">{_esc(_clip(text, 600))}</div>
</div>"""


def _step_block(step: dict[str, Any], peak: int) -> str:
    tokens = int(step.get("tokens") or 0)
    rows = ""
    for entry in step.get("entries") or []:
        name = _esc(entry.get("name") or "?")
        took = entry.get("duration_ms")
        failed = entry.get("is_error")
        colour = "#dc2626" if failed else "#0f766e"
        label = "失败" if failed else "返回"
        took_text = f"· {int(took)} ms · " if isinstance(took, int) else "· "
        rows += f"""<div style="margin-top:8px;border-top:1px dashed #e3eaf5;padding-top:8px;">
  <div style="font-size:12px;color:{colour};font-weight:600;">→ {name}
    <span style="color:#7a869c;font-weight:400;"> {took_text}{label}</span>
  </div>
  <pre style="margin:6px 0 0;padding:10px;background:#0f172a;color:#dbe6f7;border-radius:6px;font-size:11.5px;line-height:1.6;white-space:pre-wrap;word-break:break-word;font-family:ui-monospace,Menlo,Consolas,monospace;">{_esc(_clip(entry.get("content"))) or "(空)"}</pre>
</div>"""
    return f"""<div style="margin:10px 0;padding:10px 12px;background:#fff;border:1px solid #e3eaf5;border-radius:8px;">
  <div style="display:flex;justify-content:space-between;font-size:12px;color:#5c6b84;">
    <span>第 {_esc(step.get("index"))} 步</span>
    <span>{tokens:,} token</span>
  </div>
  <div style="margin-top:6px;">{_bar(tokens, peak, "#7c3aed")}</div>
  {rows}
</div>"""


def _assistant_block(text: str) -> str:
    if not text.strip():
        return ""
    return f"""<div style="margin:10px 0 18px;padding:12px 14px;background:#f7f9fd;border-left:3px solid #7c3aed;border-radius:6px;">
  <div style="font-size:11px;color:#6b52a8;letter-spacing:.1em;margin-bottom:4px;">agent</div>
  <div style="font-size:14px;color:#1b2740;line-height:1.75;white-space:pre-wrap;">{_esc(_clip(text, 1200))}</div>
</div>"""


def _event_list(title: str, rows: list[str], colour: str) -> str:
    if not rows:
        return ""
    items = "".join(
        f'<li style="margin:6px 0;font-size:13px;color:#2b3a55;line-height:1.6;">{row}</li>'
        for row in rows
    )
    return f"""<section style="margin:22px 0;">
  <h2 style="font-size:16px;color:{colour};margin:0 0 8px;font-weight:700;">{_esc(title)}</h2>
  <ul style="margin:0;padding-left:20px;">{items}</ul>
</section>"""


def _tool_table(counts: dict[str, int]) -> str:
    if not counts:
        return ""
    peak = max(counts.values())
    rows = "".join(
        f"""<tr>
  <td style="padding:6px 8px;font-size:13px;color:#1b2740;font-family:ui-monospace,Menlo,monospace;">{_esc(name)}</td>
  <td style="padding:6px 8px;font-size:13px;color:#5c6b84;text-align:right;width:60px;">{count}</td>
  <td style="padding:6px 8px;width:40%;">{_bar(count, peak, "#0891b2")}</td>
</tr>"""
        for name, count in sorted(counts.items(), key=lambda item: -item[1])
    )
    return f"""<section style="margin:22px 0;">
  <h2 style="font-size:16px;color:#0f766e;margin:0 0 8px;font-weight:700;">工具调用分布</h2>
  <table style="width:100%;border-collapse:collapse;">{rows}</table>
</section>"""


def _timeline(events: list[Event]) -> tuple[str, int]:
    """Turn the event stream into user / step / answer blocks, in order.

    Two passes: the first collects step sizes so the token bars share one
    scale, the second builds the page. One pass with a guessed scale produced
    bars that all looked full.
    """
    tokens: list[int] = []
    for event in events:
        if event.kind == ASSISTANT_MESSAGE and (event.data.get("tool_calls") or []):
            tokens.append(int((event.data.get("usage") or {}).get("prompt_tokens") or 0))
    peak = max(tokens) if tokens else 0
    peak_index = (tokens.index(peak) + 1) if tokens else 0

    blocks: list[str] = []
    queue: list[dict[str, Any]] = []
    step = 0

    def flush() -> None:
        for item in queue:
            blocks.append(_step_block(item, peak))
        queue.clear()

    for event in events:
        if event.kind == USER_MESSAGE:
            flush()
            blocks.append(_user_block(str(event.data.get("text") or "")))
        elif event.kind == ASSISTANT_MESSAGE:
            calls = event.data.get("tool_calls") or []
            if calls:
                step += 1
                queue.append(
                    {
                        "index": step,
                        "tokens": int((event.data.get("usage") or {}).get("prompt_tokens") or 0),
                        "calls": calls,
                        "entries": [],
                    }
                )
            else:
                # The answer closes the steps that produced it.
                flush()
                text = str(event.data.get("text") or "")
                if text.strip():
                    blocks.append(_assistant_block(text))
        elif event.kind == TOOL_RESULT:
            call_id = str(event.data.get("call_id") or "")
            for item in queue:
                names = {str(call.get("id") or ""): call.get("name") for call in item["calls"]}
                if call_id in names:
                    item["entries"].append(
                        {
                            "name": names[call_id],
                            "duration_ms": event.data.get("duration_ms"),
                            "content": event.data.get("content"),
                            "is_error": event.data.get("is_error"),
                        }
                    )
                    break
    flush()
    return "".join(blocks), len(tokens), peak_index, peak


def _has_done(events: list[Event], begin: Event) -> bool:
    """某次 begin 之后有没有同 call_id 的 done。没闭合的窗口要特别标出来。"""
    call_id = str(begin.data.get("call_id") or "")
    seen_begin = False
    for event in events:
        if event is begin:
            seen_begin = True
            continue
        if not seen_begin or event.kind != EFFECT:
            continue
        if str(event.data.get("call_id") or "") == call_id and event.data.get("phase") == "done":
            return True
    return False


def render_html(path: Path, title: str | None = None) -> str:
    """Render one session log to a complete, self-contained HTML document."""
    events = read_events(path)
    report = analyze(path)

    model = ""
    started = ""
    for event in events:
        if event.kind == SESSION_START:
            model = str(event.data.get("model") or "")
            # The timestamp lives on the event, not in its data.
            started = str(event.ts or "")
            break

    timeline, step_count, peak_index, peak_tokens = _timeline(events)
    peak_step = report.most_expensive_step

    compactions = [
        f'第 {event.data.get("before_tokens", "?")} → {event.data.get("after_tokens", "?")} token'
        f"：{_esc(', '.join(event.data.get('actions') or []))}"
        for event in events
        if event.kind == COMPACTION
    ]
    retries = [
        f"第 {event.data.get('attempt', '?')} 次重试：{_esc(event.data.get('reason') or '')}"
        for event in events
        if event.kind == RETRY
    ]
    errors = [
        f"{_esc(event.data.get('kind') or '错误')}：{_esc(event.data.get('error') or '')}"
        for event in events
        if event.kind == ERROR
    ]
    checks = [
        f"退出码 {event.data.get('exit_code')} · {'通过' if event.data.get('passed') else '未通过'}"
        for event in events
        if event.kind == CHECK
    ]
    stops = [
        f"{_esc(event.data.get('reason'))} · 引擎记 {event.data.get('steps')} 步"
        f"（每步可带多个工具调用）"
        for event in events
        if event.kind == LOOP_END
    ]

    effects = [
        "调用 "
        + _esc(str(event.data.get("name") or event.data.get("call_id") or "?"))
        + " · "
        + ("**未闭合**（可能已经打出去，未重跑）" if event.data.get("phase") == "begin" and not _has_done(events, event) else "已闭合，结果可回放")
        for event in events
        if event.kind == EFFECT and event.data.get("phase") == "begin"
    ]
    replayed = [
        f"{_esc(event.data.get('name'))}：内容来自账本回放，没有再次执行"
        for event in events
        if event.kind == TOOL_RESULT and event.data.get("replayed")
    ]

    expensive = (
        f"第 {peak_index} 步，{peak_tokens:,} token" if peak_index else "没有记录到用量"
    )
    heading = title or path.stem

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(heading)} · 会话复盘</title></head>
<body style="margin:0;padding:24px 16px;background:#f3f6fb;">
<div style="max-width:{WIDTH}px;margin:0 auto;background:#fff;border-radius:14px;padding:26px 22px;
  font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;color:#1b2740;
  box-shadow:0 10px 30px rgba(20,40,80,.06);">
{_header(model, _stamp(started), step_count, report)}
<div style="font-size:13px;color:#5c6b84;margin:0 0 18px;line-height:1.8;">
最贵的一步：{_esc(expensive)}。压缩触发了 {len(compactions)} 次，重试 {len(retries)} 次。
</div>
<h2 style="font-size:16px;color:#132039;margin:6px 0 10px;font-weight:700;">时间线</h2>
{timeline or '<div style="font-size:13px;color:#7a869c;">这个日志里还没有对话。</div>'}
{_event_list("上下文压缩", compactions, "#b45309")}
{_event_list("重试", retries, "#b45309")}
{_event_list("错误", errors, "#b91c1c")}
{_event_list("完成门自检", checks, "#0f766e")}
{_event_list("外部副作用账本", effects + replayed, "#0e7490")}
{_event_list("每轮结束", stops, "#475569")}
{_tool_table(report.tool_calls)}
<div style="margin-top:26px;padding-top:14px;border-top:1px solid #e3eaf5;font-size:12px;color:#7a869c;line-height:1.8;">
日志：{_esc(path)}<br>
生成于 {time.strftime("%Y-%m-%d %H:%M:%S")} · 由 ppcat agent 生成，没有安装任何第三方库<br>
这个页面不显示模型收到的完整 prompt（那是整段历史，太长）；它显示的是每一步的用量、
每次工具调用的耗时与返回。外部副作用账本若显示「未闭合」，表示那一刻进程死在了
「可能已经打出去」的窗口里——没有重跑，需要人去看外部到底发生了什么。要完整原文，用 <code>ppcat replay {_esc(path.name)}</code>。
</div>
</div></body></html>"""
