"""Agent skills: discovery, frontmatter parsing and intent matching.

Skills follow the agentskills.io convention shared by CLI-Anything and
Hermes: a directory holding a ``SKILL.md`` whose leading frontmatter block
names and describes the skill::

    ---
    name: savvy-computer-use
    description: Use when a task needs to see or control the screen.
    keywords: computer use, screen, browser
    ---

    # Body ...

The parser is deliberately minimal -- stdlib only, no YAML dependency -- and
tolerant: comments and blank lines are ignored, surrounding quotes are
stripped, unknown keys are kept. Loading one skill directly is fail-closed
(ValueError); bulk discovery is fail-soft (malformed skills are skipped with
a warning). Importing this module performs no I/O.
"""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

SKILL_FILE = "SKILL.md"
MAX_SKILLS = 500
PROMPT_LIMIT = 2000

_WORD_RE = re.compile(r"[a-z0-9]+")


@dataclass
class Skill:
    name: str
    description: str
    path: Path
    body: str
    keywords: tuple[str, ...] = field(default_factory=tuple)


def _unquote(value: str) -> str:
    """Strip one pair of matching surrounding quotes, if present."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Split a leading ``---`` block from the body.

    Only ``key: value`` lines are interpreted; comments (``# ...``), blank
    lines and lines without a colon are ignored. Values are stripped and
    unquoted. Returns ``({}, text)`` when there is no frontmatter and raises
    ``ValueError`` when a block is opened but never closed.
    """
    lines = text.splitlines()
    if lines and lines[0].startswith("\ufeff"):
        lines[0] = lines[0][1:]
    if not lines or lines[0].strip() != "---":
        return {}, text
    meta: dict[str, str] = {}
    for index in range(1, len(lines)):
        stripped = lines[index].strip()
        if stripped == "---":
            return meta, "\n".join(lines[index + 1:])
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, value = lines[index].partition(":")
        if not sep or not key.strip():
            continue
        meta[key.strip()] = _unquote(value.strip())
    raise ValueError("unclosed frontmatter: missing closing '---'")


def _parse_keywords(raw: str) -> tuple[str, ...]:
    """Parse ``a, b`` or ``[a, b]`` into a tuple of non-empty keywords."""
    raw = raw.strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    words = (_unquote(part.strip()) for part in raw.split(","))
    return tuple(word.strip() for word in words if word.strip())


def load_skill(path: str | Path) -> Skill:
    """Load one SKILL.md (a file path or the directory containing it).

    Raises ``ValueError`` when ``name`` or ``description`` is missing.
    """
    p = Path(path)
    if p.is_dir():
        p = p / SKILL_FILE
    text = p.read_text(encoding="utf-8")
    meta, body = parse_frontmatter(text)
    name = meta.get("name", "").strip()
    description = meta.get("description", "").strip()
    if not name:
        raise ValueError(f"skill {p} has no name")
    if not description:
        raise ValueError(f"skill {p} has no description")
    return Skill(
        name=name,
        description=description,
        path=p,
        body=body,
        keywords=_parse_keywords(meta.get("keywords", "")),
    )


def discover(root: str | Path) -> list[Skill]:
    """Find SKILL.md files under ``root`` (at most MAX_SKILLS), sorted by name.

    Malformed skills are skipped with a warning on stderr; a missing root
    yields an empty list.
    """
    root = Path(root)
    if not root.is_dir():
        return []
    skills: list[Skill] = []
    found = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        if SKILL_FILE not in filenames:
            continue
        if found >= MAX_SKILLS:
            break
        found += 1
        path = Path(dirpath) / SKILL_FILE
        try:
            skills.append(load_skill(path))
        except (OSError, ValueError) as exc:
            print(f"warning: skipping {path}: {exc}", file=sys.stderr)
    skills.sort(key=lambda skill: skill.name)
    return skills


def _words(text: str) -> set[str]:
    return set(_WORD_RE.findall(text.lower()))


def _score(skill: Skill, intent_words: set[str]) -> int:
    score = 0
    for keyword in skill.keywords:
        keyword_words = _words(keyword)
        if keyword_words and keyword_words <= intent_words:
            score += 2
    score += len(intent_words & _words(f"{skill.name} {skill.description}"))
    return score


def match(skills: list[Skill], intent: str, limit: int = 3) -> list[Skill]:
    """Rank skills for an intent: keyword hits (2) beat name/description (1).

    Ties break by name so the same inputs always give the same order. An
    empty intent (or a non-positive limit) matches nothing.
    """
    if not intent or not intent.strip() or limit < 1:
        return []
    intent_words = _words(intent)
    if not intent_words:
        return []
    scored = [(_score(skill, intent_words), skill) for skill in skills]
    ranked = [(score, skill) for score, skill in scored if score > 0]
    ranked.sort(key=lambda pair: (-pair[0], pair[1].name))
    return [skill for _, skill in ranked[:limit]]


def render_for_prompt(skills: list[Skill], limit: int = PROMPT_LIMIT) -> str:
    """Compact prompt listing, capped at ``limit`` characters."""
    if not skills:
        return ""
    lines = ["Available skills (use <name> to load one):"]
    lines.extend(f"- {skill.name}: {skill.description}" for skill in skills)
    text = "\n".join(lines)
    if len(text) <= limit:
        return text
    marker = "..."
    if limit <= len(marker):
        return marker[:limit]
    kept: list[str] = []
    total = 0
    for line in lines:
        extra = len(line) + (1 if kept else 0)
        if total + extra > limit - len(marker):
            break
        kept.append(line)
        total += extra
    prefix = "\n".join(kept).rstrip()
    return (prefix + marker) if prefix else marker


class SkillRegistry:
    """In-memory index over discovered skills."""

    def __init__(self, skills: list[Skill] | tuple[Skill, ...] = ()) -> None:
        self._skills = sorted(skills, key=lambda skill: skill.name)
        self._by_name = {skill.name: skill for skill in self._skills}

    @classmethod
    def load(cls, root: str | Path) -> "SkillRegistry":
        return cls(discover(root))

    def match(self, intent: str, limit: int = 3) -> list[Skill]:
        return match(self._skills, intent, limit=limit)

    def get(self, name: str) -> Skill | None:
        return self._by_name.get(name)

    def names(self) -> list[str]:
        return [skill.name for skill in self._skills]

    def __len__(self) -> int:
        return len(self._skills)
