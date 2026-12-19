"""Incremental line-command grammar for streamed planner output.

One command per line, executed as its newline arrives; the parser is lenient
with what models actually write (bullets, numbering, backticks, code fences,
commas inside numbers, `click(10, 20)`, smart quotes) and collects prose
instead of failing. Element commands (`press #N`) are valid only when an
element table was shown to the planner AND the id is in it — the planner can
only reference elements it was shown. That validation is Savvy's precision
guard on the pixel/a11y rung.
"""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field

from .gate import Action

VERBS = {"move", "click", "double", "drag", "scroll", "type", "press", "hold",
         "release", "wait", "say", "done", "point", "focus", "open", "inspect", "copy", "task", "note",
         # guide/draw verbs (parity with rust/src/grammar.rs)
         "circle", "arrow", "highlight", "box", "clear", "label", "card", "answer",
         "erase", "pen", "marker", "stroke", "step", "text", "line", "ellipse"}
ALIASES = {"doubleclick": "double", "double_click": "double", "dblclick": "double",
           "rightclick": "click", "hover": "move", "hotkey": "press", "key": "press",
           "keypress": "press", "sleep": "wait", "finish": "done", "write": "type"}
GUIDE_VERBS = {"point", "say", "done", "wait"}  # never mutate (teach mode)
TEXT_VERBS = {"type", "say", "done", "open", "note", "task", "label", "card", "answer", "text"}

_NUM = re.compile(r"-?\d+(?:\.\d+)?")


@dataclass(frozen=True)
class ParsedCommand:
    verb: str
    args: tuple[str, ...] = ()
    element_id: int | None = None  # set for press/type/focus #N
    coords: tuple[int, ...] = ()

    def to_action(self) -> Action:
        if self.element_id is not None:
            return Action(kind=self.verb, text=f"#{self.element_id}", target="element")
        text = " ".join(self.args)
        return Action(kind=self.verb, text=text, target=",".join(str(c) for c in self.coords))


def _clean(raw: str) -> str:
    s = raw.strip()
    s = s.strip("`").strip()
    s = re.sub(r"^[-*•]\s*", "", s)
    s = re.sub(r"^\d+[.)]\s*", "", s)
    s = s.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
    return s


_TEXT_VERBS = {"type", "say", "done", "note", "open"}


def _numbers(tokens: list[str]) -> tuple[int, ...]:
    """Leading numeric tokens as coords (commas already stripped by caller view)."""
    out: list[int] = []
    for tok in tokens:
        cleaned = tok.replace(",", "")
        if _NUM.fullmatch(cleaned):
            out.append(int(float(cleaned)))
    return tuple(out[:4])


def parse_line(raw: str, element_ids: set[int] | None = None) -> ParsedCommand | None:
    """Parse one planner line. Returns None for prose/unknown verbs."""
    s = _clean(raw)
    if not s or s.startswith("```"):
        return None
    # click(10, 20) / click 10, 20 forms
    m = re.match(r"^([A-Za-z_]+)\s*\((.*)\)\s*$", s)
    if m:
        s = f"{m.group(1)} {m.group(2)}"
    try:
        parts = shlex.split(s)
    except ValueError:
        parts = s.split()
    if not parts:
        return None
    verb = ALIASES.get(parts[0].lower(), parts[0].lower())
    if verb not in VERBS:
        return None
    rest = parts[1:]
    # Element reference: press #3 | type #3 "text" | focus #3
    if rest and rest[0].startswith("#"):
        try:
            eid = int(rest[0][1:])
        except ValueError:
            return None
        if element_ids is None or eid not in element_ids:
            return None  # planner referenced an element it was never shown: refuse
        return ParsedCommand(verb=verb, args=tuple(rest[1:]), element_id=eid)
    if verb in _TEXT_VERBS:
        return ParsedCommand(verb=verb, args=tuple(rest))
    coords = _numbers(rest)
    args = tuple(p for p in rest if not _NUM.fullmatch(p.replace(",", "")))
    return ParsedCommand(verb=verb, args=args, coords=coords)


@dataclass
class LineParser:
    """Feed streamed chunks; complete lines parse immediately, prose is kept."""

    element_ids: set[int] | None = None
    prose: list[str] = field(default_factory=list)
    _buf: str = ""

    def feed(self, chunk: str) -> list[ParsedCommand]:
        self._buf += chunk
        out: list[ParsedCommand] = []
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            parsed = parse_line(line, self.element_ids)
            if parsed is None:
                if line.strip():
                    self.prose.append(line.strip())
            else:
                out.append(parsed)
        return out

    def flush(self) -> list[ParsedCommand]:
        tail, self._buf = self._buf, ""
        parsed = parse_line(tail, self.element_ids) if tail.strip() else None
        return [parsed] if parsed else []
