"""示例插件：加一个统计词数的工具，和一条人设补充。

插件就是一个 Python 文件，里面必须有 register(ctx)。
它跑在 agent 同一个进程里，权限和 agent 一样——没有沙箱。
"""


def register(ctx):
    def count_words(path="."):
        from pathlib import Path

        target = (Path(ctx.workspace) / path).resolve()
        if not str(target).startswith(str(ctx.workspace)):
            return "ERROR: 只能读工作区内的文件"
        if not target.is_file():
            return f"ERROR: 不是文件: {path}"
        text = target.read_text(encoding="utf-8", errors="replace")
        chars = len(text)
        cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
        words = len(text.split())
        return f"{path}: {chars} 字符 / {words} 词 / {cjk} 个汉字"

    ctx.add_tool(
        name="count_words",
        description="统计工作区里某个文件的字符数、词数和汉字数。",
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string", "description": "相对工作区的路径"}},
            "required": ["path"],
        },
        fn=count_words,
        mounted=True,
        effect="none",  # 只读：崩溃后续跑重做一次也无所谓
    )

    ctx.add_skill(
        name="word-budget",
        description="当用户关心篇幅（字数、长短、能不能压缩）时使用。",
        body="# 篇幅评估\n\n1. 先用 count_words 量，不要凭感觉估。\n"
             "2. 中文按汉字算，别把标点算成字。\n"
             "3. 给出具体数字和「删哪一段」的建议，不要只说「可以更短」。\n",
    )

    ctx.add_persona_line("涉及篇幅的问题，先用 count_words 量出具体数字再回答。")
