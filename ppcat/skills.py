"""Skills: a catalog in the prompt, the content in a tool result.

This is the mechanism behind the "simple and fast" promise.

The naive way to give an agent 40 capabilities is to paste 40 documents into
the system prompt. That costs ~35,000 tokens on EVERY request -- every tool
call, every retry, every "继续". It is why general-purpose agents feel slow and
expensive.

The catalog way: the prompt carries one line per skill (name + description),
and the body is fetched by a tool call only when the model decides it needs
that skill. Cost drops by orders of magnitude and capability does not change.

The rule that makes this safe, and it must be stated in the system prompt:
a skill's catalog line is NOT its content. If the model ever assumes it knows
what a skill does from the one-line summary, it will skip the load and
hallucinate the procedure. Say it explicitly, and make load_skill cheap.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

FRONTMATTER = "---"
MAX_DESCRIPTION = 110


@dataclass
class Skill:
    name: str
    description: str
    body: str
    path: Path | None = None

    @property
    def chars(self) -> int:
        return len(self.body)


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Tiny YAML subset: `key: value` between the first two --- lines.

    Deliberately not a YAML parser. A skill file is prose with a two-line
    header; if you need nested YAML, put it in the body and let the model read
    it. Keeping this dumb keeps the kernel dependency-free.
    """
    if not text.lstrip().startswith(FRONTMATTER):
        return {}, text
    stripped = text.lstrip()
    end = stripped.find("\n" + FRONTMATTER, len(FRONTMATTER))
    if end == -1:
        return {}, text
    header = stripped[len(FRONTMATTER) : end]
    body = stripped[end + len(FRONTMATTER) + 1 :].lstrip("\n")
    meta: dict[str, str] = {}
    for line in header.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        meta[key.strip().lower()] = value.strip().strip("\"'")
    return meta, body


class SkillRegistry:
    """Discovery, catalog rendering, and on-demand body lookup.

    A `.md` file is a skill named after its stem; `<dir>/SKILL.md` is a skill
    named after the directory. Frontmatter `name`/`description` win.
    """

    def __init__(self) -> None:
        self._skills: dict[str, Skill] = {}

    # -- population ---------------------------------------------------------

    def add(self, name: str, description: str, body: str, path: Path | None = None) -> Skill:
        key = _slug(name)
        if not key:
            raise ValueError("skill name must contain at least one word character")
        if key in self._skills:
            raise ValueError(f"duplicate skill: {key}")
        skill = Skill(
            name=key,
            description=" ".join((description or "").split()) or key,
            body=body,
            path=path,
        )
        self._skills[key] = skill
        return skill

    def add_file(self, path: Path) -> Skill | None:
        text = path.read_text(encoding="utf-8", errors="replace")
        meta, body = parse_frontmatter(text)
        fallback = path.parent.name if path.name.lower() == "skill.md" else path.stem
        name = meta.get("name") or fallback
        description = meta.get("description") or _first_sentence(body) or name
        try:
            return self.add(name, description, body, path)
        except ValueError:
            return None  # duplicate name: first one wins, silently

    def load_dir(self, root: Path | str) -> int:
        root = Path(root)
        if not root.is_dir():
            return 0
        found = 0
        for path in sorted(root.rglob("*.md")):
            if any(part.startswith(".") for part in path.relative_to(root).parts):
                continue
            if self.add_file(path) is not None:
                found += 1
        return found

    # -- access -------------------------------------------------------------

    def __len__(self) -> int:
        return len(self._skills)

    def names(self) -> list[str]:
        return sorted(self._skills)

    def get(self, name: str) -> Skill | None:
        return self._skills.get(_slug(name))

    def body(self, name: str) -> str:
        skill = self.get(name)
        if skill is None:
            available = ", ".join(self.names()) or "(none)"
            raise KeyError(f"no such skill {name!r}. Available: {available}")
        return skill.body

    def total_chars(self) -> int:
        return sum(s.chars for s in self._skills.values())

    # -- rendering ----------------------------------------------------------

    def catalog(self, max_description: int = MAX_DESCRIPTION) -> str:
        """The compact block that goes into the system prompt."""
        if not self._skills:
            return ""
        lines = [
            "## Skills",
            "",
            "Before doing work that matches a skill below, call "
            "`load_skill(name)` and follow the loaded text. This list is a "
            "catalog, not the content: a one-line summary is never enough to "
            "perform the procedure correctly.",
            "",
        ]
        for name in self.names():
            description = self._skills[name].description
            if len(description) > max_description:
                description = description[: max_description - 1].rstrip() + "…"
            lines.append(f"- `{name}` — {description}")
        return "\n".join(lines)

    def full_text(self) -> str:
        """Every body, for measuring what the catalog-based approach avoids."""
        blocks = []
        for name in self.names():
            skill = self._skills[name]
            blocks.append(f"## {name}\n\n{skill.description}\n\n{skill.body}")
        return "\n\n".join(blocks)

    def as_tool(self) -> tuple[str, str, dict[str, Any]]:
        """(name, description, parameters) for registering `load_skill`."""
        return (
            "load_skill",
            (
                "Load a skill's full instructions by name. Call this before doing "
                "work the skill covers. Returns the complete procedure text."
            ),
            {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Skill name exactly as shown in the catalog",
                        "enum": self.names(),
                    }
                },
                "required": ["name"],
            },
        )


def _slug(name: str) -> str:
    return "-".join(
        part for part in "".join(
            ch if ch.isalnum() or ch in "-_" else "-" for ch in str(name).strip().lower()
        ).split("-") if part
    )


def _first_sentence(body: str) -> str:
    for line in body.splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line.split(". ")[0][:MAX_DESCRIPTION]
    return ""


def build_system_prompt(persona: str, skills: SkillRegistry | None = None, extra: str = "") -> str:
    """One function so there is exactly one place the prompt is assembled."""
    parts = [persona.strip()]

    from .plat import shell_hint

    hint = shell_hint()
    if hint:
        parts.append(hint)
    if extra.strip():
        parts.append(extra.strip())
    if skills is not None:
        catalog = skills.catalog()
        if catalog:
            parts.append(catalog)
    return "\n\n".join(p for p in parts if p)
