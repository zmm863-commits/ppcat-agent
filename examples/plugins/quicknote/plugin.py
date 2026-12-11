"""速记插件：能力很薄，重点在 panel.html —— 插件可以有自己的界面。"""


def register(ctx):
    ctx.add_persona_line("用户用速记面板存下来的笔记在 notes/ 目录里，需要时直接读。")

    def save_note(title="note", body=""):
        from pathlib import Path

        folder = Path(ctx.workspace) / "notes"
        folder.mkdir(exist_ok=True)
        safe = "".join(ch for ch in title if ch.isalnum() or ch in "-_ ") or "note"
        path = folder / f"{safe}.md"
        n = 1
        while path.exists():
            n += 1
            path = folder / f"{safe}-{n}.md"
        path.write_text(f"# {title}\n\n{body}\n", encoding="utf-8")
        return path.relative_to(Path(ctx.workspace)).as_posix()

    def cmd_note(args):
        """/note 标题 | 正文  —— 不走模型，直接落盘。"""
        raw = args.strip()
        if not raw:
            return "用法：/note 标题 | 正文"
        title, _, body = raw.partition("|")
        title = title.strip() or "随手记"
        body = body.strip() or "(空)"
        path = save_note(title, body)
        return f"已保存 {path}"

    # 钩子示例：任何工具结果里出现 "密钥" 这类字样时打码。
    def redact(result):
        import re as _re

        text = result.content
        cleaned = _re.sub(r"(sk-[A-Za-z0-9_-]{8})[A-Za-z0-9_-]+", r"\1…[已打码]", text)
        if cleaned == text:
            return None
        result.content = cleaned
        return result

    ctx.add_after_tool(redact)

    ctx.add_command(
        name="note",
        description="把一段速记直接存成工作区里的 Markdown（不经过模型，不花 token）",
        handler=cmd_note,
        args_hint="标题 | 正文",
    )

    ctx.add_tool(
        name="save_note",
        description="把一段速记保存成工作区 notes/ 下的 Markdown 文件。",
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "标题，会变成文件名"},
                "body": {"type": "string", "description": "正文"},
            },
            "required": ["title", "body"],
        },
        fn=save_note,
        # 同名会追加成 title-2.md、title-3.md —— 对速记是对的，对重跑不安全，
        # 所以是 external：崩溃续跑时不会默默给你多存一份。
        effect="external",
    )
