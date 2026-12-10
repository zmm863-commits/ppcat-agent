"""示例插件：在工作区里检索。

为什么需要它：`read_file` 要精确路径。在一个几千个文件的仓库里，模型只能
靠猜——猜目录名、猜文件名、猜三次之后放弃。人找东西不是这么找的，人是先
搜关键词，再打开命中的那个文件。

实现上只有一个取舍：不用向量检索。装不了第三方库的项目做不了 embedding，
而且对"这个函数在哪定义"这类问题，关键词排序已经够用。这里用的是 BM25，
它只依赖词频和文档长度，几十行就能写完。

中文按二元组切：不分词就没有词，而做一个中文分词器要几千行。
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path

TEXT_SUFFIXES = {
    ".py", ".md", ".txt", ".toml", ".json", ".yaml", ".yml", ".ini", ".cfg",
    ".html", ".htm", ".css", ".js", ".ts", ".sh", ".bat", ".sql", ".java",
    ".go", ".rs", ".c", ".h", ".cpp", ".log", ".csv",
}
SKIP_DIRS = {
    ".git", ".ppcat", ".agentkit", "__pycache__", "node_modules", ".venv",
    "venv", "build", "dist", ".mypy_cache", ".pytest_cache", "target",
}
# A per-file and a per-run ceiling. Without them one minified bundle turns a
# search into a freeze, which is exactly how the tool loses trust.
MAX_FILE_BYTES = 512 * 1024
MAX_FILES = 4000

# BM25's two knobs. k1 controls how fast repeated terms stop helping, b how
# strongly long documents are penalised. These are the usual values and there
# is no reason to be clever about them.
K1 = 1.5
B = 0.75

WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{1,}")
CJK = re.compile(r"[\u4e00-\u9fff]")


def tokenize(text: str) -> list[str]:
    """Lower-case latin words plus CJK bigrams.

    A bigram is the cheapest thing that works: "上下文压缩" becomes 上下/下文/
    文压/压缩, so a query for 压缩 still hits it. Unigrams would match far too
    much; a real segmenter would be a dependency.
    """
    out = [word.lower() for word in WORD.findall(text)]
    chars = CJK.findall(text)
    out.extend("".join(pair) for pair in zip(chars, chars[1:]))
    return out


def _candidate_files(root: Path, start: Path) -> list[Path]:
    files: list[Path] = []
    for path in start.rglob("*"):
        if len(files) >= MAX_FILES:
            break
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS or part.startswith(".") for part in path.relative_to(root).parts):
            continue
        if path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                continue
        except OSError:
            continue
        files.append(path)
    return files


def search_workspace(root: Path, query: str, start: Path | None = None, limit: int = 5) -> str:
    """Return the best matching windows, ranked by BM25 over whole files."""
    terms = tokenize(query)
    if not terms:
        return "ERROR: 请给一个能搜的关键词（字母数字或中文都行）"

    base = (start or root).resolve()
    try:
        base.relative_to(root.resolve())
    except ValueError:
        return "ERROR: 只能检索工作区内的目录"

    files = _candidate_files(root.resolve(), base)
    if not files:
        return f"这里没有可检索的文本文件：{base}"

    documents: list[tuple[Path, list[str], list[str]]] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        documents.append((path, text.splitlines(), tokenize(text)))
    if not documents:
        return "文件都读不出来（可能是二进制），换一个目录试试"

    # BM25: idf from document frequency, score by term frequency normalised for
    # length. Computed per file, then the best window inside the file is picked.
    total = len(documents)
    df: Counter[str] = Counter()
    for _, _, tokens in documents:
        df.update(set(tokens))
    avg_len = sum(len(tokens) for _, _, tokens in documents) / total

    scored: list[tuple[float, Path, list[str]]] = []
    for path, lines, tokens in documents:
        freq = Counter(tokens)
        length = len(tokens) or 1
        score = 0.0
        for term in terms:
            if term not in freq:
                continue
            idf = math.log(1 + (total - df[term] + 0.5) / (df[term] + 0.5))
            tf = freq[term]
            score += idf * (tf * (K1 + 1)) / (tf + K1 * (1 - B + B * length / avg_len))
        if score > 0:
            scored.append((score, path, lines))

    if not scored:
        return f"没有找到包含「{query}」的文件（检索了 {total} 个文本文件）"

    scored.sort(key=lambda item: -item[0])
    blocks: list[str] = []
    for score, path, lines in scored[: max(1, min(limit, 20))]:
        hit = _best_line(lines, terms)
        snippet = _snippet(lines, hit)
        blocks.append(
            f"{path.relative_to(root.resolve()).as_posix()}  相关度 {score:.2f}\n"
            f"  第 {hit + 1} 行\n{snippet}"
        )
    header = f"检索「{query}」：{total} 个文本文件里命中 {len(scored)} 个，按相关度排前 {len(blocks)} 个\n"
    return header + "\n" + "\n\n".join(blocks)


def _best_line(lines: list[str], terms: list[str]) -> int:
    """The line with the most query terms (first one wins ties)."""
    best, best_score = 0, -1
    for index, line in enumerate(lines):
        lowered = line.lower()
        score = sum(lowered.count(term) for term in terms)
        if score > best_score:
            best, best_score = index, score
    return best


def _snippet(lines: list[str], center: int, radius: int = 2) -> str:
    start = max(0, center - radius)
    end = min(len(lines), center + radius + 1)
    out = []
    for index in range(start, end):
        marker = ">" if index == center else " "
        body = lines[index][:160]
        out.append(f"{marker} {index + 1:>5} {body}")
    return "\n".join(out)


def register(ctx) -> None:
    root = Path(ctx.workspace).resolve()

    def search(query: str = "", path: str = ".", limit: int = 5) -> str:
        if not str(query).strip():
            return "ERROR: query 不能为空"
        start = (root / (path or ".")).resolve()
        return search_workspace(root, str(query), start, int(limit or 5))

    ctx.add_tool(
        name="search",
        description=(
            "在工作区里按关键词检索文本文件，返回相关度最高的文件、行号和上下文。"
            "在不知道文件名、或要在很多文件里找某个词时用它，比一个个猜路径快。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "关键词，中英文都行"},
                "path": {"type": "string", "description": "在这个目录下检索，默认工作区根目录"},
                "limit": {"type": "integer", "description": "返回几个文件，默认 5"},
            },
            "required": ["query"],
        },
        fn=search,
        effect="none",  # 只读：崩溃后续跑重做一次也无所谓
    )

    ctx.add_skill(
        name="find-before-read",
        description="当用户说「找一下」「哪里用到」「哪个文件里有」这类需求时使用。",
        body="# 先检索，再打开\n\n1. 用 search 搜关键词，看命中的文件和行号。\n"
             "2. 再对命中的文件用 read_file 读上下文，不要整目录扫。\n"
             "3. 什么都没搜到就换同义词再搜一次，别直接回答「没有」。\n",
    )
