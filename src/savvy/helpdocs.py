"""One-time help docs: a durable per-app cheat sheet from an a11y snapshot.

The first time Savvy sees an app it can spend one pass reading the
accessibility tree and write a help document that later sessions reuse
without touching the screen: one :class:`ControlDoc` per control, grouped
into :class:`AppHelp` sections, rendered as Markdown, indexed for search and
persisted as one JSON file per app.

Everything here is deterministic: the same elements always produce the same
document, refs keep the reading order of the fused table, and search ties
break by ref. The purpose line on a control is a *guess* from its role and
name -- it is always prefixed ``likely`` and is never presented as truth.
Documents are generated from an accessibility snapshot, so custom-drawn
controls that are not exposed to the tree can be missing; the rendered
Markdown says so.

Loading is strict where it matters: unknown JSON keys are ignored (forward
compatibility), but a missing required key raises ``ValueError`` naming the
field, so a truncated or hand-broken file never becomes a half-true help doc.
Saving and loading perform file I/O; importing this module does not.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from .locate import Element

DISCLAIMER = (
    "Generated from an accessibility snapshot: controls that are custom-drawn "
    "or not exposed to the accessibility tree may be missing."
)

_FORMAT = "savvy-app-help-v1"
_WORD_RE = re.compile(r"[a-z0-9]+")

# Accessibility role -> planner-facing kind (the drivers' mapping, extended).
_KINDS = {
    "button": "button", "pushbutton": "button", "push button": "button",
    "split button": "button",
    "edit": "input", "textfield": "input", "text field": "input",
    "entry": "input", "text area": "input", "textarea": "input",
    "search box": "input", "searchbox": "input", "combobox": "input",
    "combo box": "input", "spinner": "input",
    "text": "text", "statictext": "text", "static text": "text",
    "label": "text", "paragraph": "text",
    "link": "link", "hyperlink": "link",
    "checkbox": "checkbox", "check box": "checkbox",
    "radio button": "radio", "radiobutton": "radio",
    "menu": "menu", "menubar": "menu", "menu bar": "menu",
    "menuitem": "menuitem", "menu item": "menuitem",
    "tab": "tab", "tabitem": "tab", "page tab": "tab",
    "list": "list", "listitem": "listitem", "list item": "listitem",
    "tree": "tree", "treeitem": "treeitem", "tree item": "treeitem",
    "image": "image", "slider": "slider", "scroll bar": "scrollbar",
    "window": "window", "dialog": "dialog", "pane": "pane",
    "toolbar": "toolbar", "document": "document", "table": "table",
    "cell": "cell", "tool tip": "tooltip", "tooltip": "tooltip",
}

# Kind -> the action phrase the purpose guess uses.
_PURPOSES = {
    "button": "triggers an action",
    "input": "accepts text",
    "text": "shows text (display only)",
    "link": "opens a link",
    "checkbox": "toggles an option",
    "radio": "selects one option",
    "menu": "opens a menu",
    "menuitem": "runs a menu command",
    "tab": "switches to a tab",
    "list": "lists choices",
    "listitem": "is one choice in a list",
    "tree": "shows a tree of items",
    "treeitem": "is one node in a tree",
    "image": "shows an image",
    "slider": "adjusts a value",
    "scrollbar": "scrolls the view",
    "window": "is the app window",
    "dialog": "is a dialog box",
    "pane": "is a pane of the window",
    "toolbar": "holds toolbar controls",
    "document": "shows a document",
    "table": "shows a table",
    "cell": "is one table cell",
    "tooltip": "shows a hint",
}

_REQUIRED = ("app", "window", "captured_at", "controls", "sections")
_REQUIRED_CONTROL = ("ref", "name", "role", "kind", "purpose", "rect")


# -- small helpers --------------------------------------------------------
def _text(value: object) -> str:
    return " ".join(str(value or "").split())


def _norm(value: object) -> str:
    return _text(value).casefold()


def _tokens(value: object) -> list[str]:
    return _WORD_RE.findall(_norm(value))


def kind_for(role: str) -> str:
    """Planner-facing kind for a role; unmapped roles stay as themselves."""
    role = _text(role)
    return _KINDS.get(role.casefold(), role.casefold() or "control")


def _guess_purpose(kind: str, name: str, role: str, tooltip: str = "") -> str:
    """A *guess* from role/name, always prefixed ``likely`` (never truth)."""
    phrase = _PURPOSES.get(kind, f"is a {kind} control")
    label = f'"{name}"' if name else (f"this {role}" if role else "this control")
    purpose = f"likely {phrase}: {label}"
    if tooltip:
        purpose += f'; the tooltip says "{tooltip}"'
    return purpose


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# -- the document ---------------------------------------------------------
@dataclass
class ControlDoc:
    """One documented control: stable ref, text, kind, guessed purpose, box."""

    ref: int
    name: str
    role: str
    kind: str
    purpose: str
    rect: tuple[int, int, int, int]


@dataclass
class AppHelp:
    """A whole app's help document: identity, when it was captured, controls
    and the sections (window/group titles, else kinds) mapping to their refs."""

    app: str
    window: str
    captured_at: str
    controls: list[ControlDoc]
    sections: dict[str, list[int]]


def _section_of(element: Element) -> str:
    """A driver-provided group/section, or "" when there is none."""
    for key in ("group", "section", "group_name"):
        value = _text(getattr(element, key, ""))
        if value:
            return value
    return ""


def build_app_help(elements: list[Element], app: str, window: str,
                   captured_at: str | None = None) -> AppHelp:
    """Group, dedupe and document a fused element table.

    Controls keep the table's reading order and their refs. A control lands
    in its driver-provided group/section when there is one, else in the
    section named after its kind. Controls identical in (name, role, rect)
    are documented once -- the first occurrence wins, later ones are dropped
    from both the control list and the sections.
    """
    controls: list[ControlDoc] = []
    sections: dict[str, list[int]] = {}
    seen: set[tuple[str, str, tuple[int, int, int, int]]] = set()
    for element in elements or ():
        if not isinstance(element, Element):
            continue
        name = _text(element.name)
        role = _text(element.role)
        rect = tuple(element.bounds) if element.bounds is not None else (0, 0, 0, 0)
        rect = tuple(int(v) for v in rect)
        key = (name, role, rect)
        if key in seen:
            continue
        seen.add(key)
        kind = kind_for(role)
        tooltip = _text(getattr(element, "tooltip", ""))
        control = ControlDoc(
            ref=element.ref,
            name=name,
            role=role,
            kind=kind,
            purpose=_guess_purpose(kind, name, role, tooltip),
            rect=rect,  # type: ignore[arg-type]
        )
        controls.append(control)
        sections.setdefault(_section_of(element) or kind, []).append(control.ref)
    return AppHelp(app=_text(app), window=_text(window),
                   captured_at=_text(captured_at) or _utc_now(),
                   controls=controls, sections=sections)


# -- rendering ------------------------------------------------------------
def _bullet(control: ControlDoc) -> str:
    label = control.name or control.role or "control"
    return f"- #{control.ref} **{label}** ({control.kind}) - {control.purpose}"


def render_markdown(help: AppHelp) -> str:
    """A cheat sheet: title, capture time, section summary, one bullet per
    control with its ref and likely purpose, and the snapshot disclaimer."""
    lines: list[str] = [f"# {help.app or 'App'} help", ""]
    if help.window:
        lines += [f"Window: {help.window}", ""]
    lines += [f"Captured: {help.captured_at}", ""]

    names = list(help.sections) or ["no controls"]
    lines += ["## What you can do here", "",
              f"Sections seen: {', '.join(names)}.", ""]

    section_of: dict[int, str] = {}
    for section, refs in help.sections.items():
        for ref in refs:
            section_of.setdefault(ref, section)
    groups: dict[str, list[ControlDoc]] = {section: [] for section in help.sections}
    for control in help.controls:
        groups.setdefault(section_of.get(control.ref, "Other"), []).append(control)

    for section, docs in groups.items():
        if not docs:
            continue
        lines += [f"### {section}", ""]
        lines += [_bullet(control) for control in docs]
        lines.append("")

    lines += ["---", "", f"_{DISCLAIMER}_", ""]
    return "\n".join(lines)


# -- search ---------------------------------------------------------------
def _tier(text: str, query: str, tokens: list[str]) -> float:
    """Exact 3.0, all tokens 2.0 + 0.1 each, any token 1.0, none 0.0."""
    text = _norm(text)
    if not text:
        return 0.0
    if text == query:
        return 3.0
    hits = sum(1 for token in tokens if token in text)
    if hits == len(tokens):
        return 2.0 + 0.1 * len(tokens)
    if hits:
        return 1.0
    return 0.0


def _score(control: ControlDoc, query: str, tokens: list[str]) -> float:
    """Name matches at full weight; purpose/tooltip text at half weight.

    The purpose bonus is capped so it can never outrank a stronger name
    match (exact > all tokens > any token).
    """
    name = _tier(control.name, query, tokens)
    purpose = _tier(control.purpose, query, tokens)
    return name + min(0.5 * purpose, 0.8)


class HelpIndex:
    """Searchable in-memory index over one or more :class:`AppHelp` docs."""

    def __init__(self, docs: list[AppHelp]):
        self.docs: list[AppHelp] = list(docs)
        self._controls: list[ControlDoc] = [
            control for doc in self.docs for control in doc.controls]

    def search(self, query: str, limit: int = 5) -> list[tuple[int, str, float]]:
        """Rank controls as (ref, name, score); ties break by ref.

        An empty query (or a non-positive limit) matches nothing. Scoring is
        deterministic: exact name 3.0, all query tokens 2.0 + 0.1 per token,
        any token 1.0, plus half-weight purpose/tooltip matches (capped).
        """
        tokens = _tokens(query)
        if not tokens or limit < 1:
            return []
        query = _norm(query)
        scored: list[tuple[int, str, float, int]] = []
        for position, control in enumerate(self._controls):
            score = _score(control, query, tokens)
            if score > 0:
                scored.append((control.ref, control.name, round(score, 4), position))
        scored.sort(key=lambda row: (-row[2], row[0], row[3]))
        return [(ref, name, score) for ref, name, score, _ in scored[:limit]]


# -- persistence ----------------------------------------------------------
def _slug(app: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", _norm(app)).strip("-")
    return slug or "app"


def save(help_dir: Path, help: AppHelp) -> Path:
    """Write one app's help doc as JSON; returns the file path it wrote."""
    directory = Path(help_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{_slug(help.app)}.json"
    payload = {
        "format": _FORMAT,
        "app": help.app,
        "window": help.window,
        "captured_at": help.captured_at,
        "controls": [asdict(control) for control in help.controls],
        "sections": {name: list(refs) for name, refs in help.sections.items()},
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    return path


def _required(raw: dict, key: str, where: str):
    if key not in raw:
        raise ValueError(f"{where}: missing required field {key!r}")
    return raw[key]


def _string(raw: dict, key: str, where: str) -> str:
    value = _required(raw, key, where)
    if not isinstance(value, str):
        raise ValueError(
            f"{where}: field {key!r} must be a string, got {type(value).__name__}")
    return value


def _control(raw: object, where: str) -> ControlDoc:
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: expected an object, got {type(raw).__name__}")
    for key in _REQUIRED_CONTROL:
        _required(raw, key, where)
    ref = raw["ref"]
    if not isinstance(ref, int) or isinstance(ref, bool):
        raise ValueError(f"{where}: field 'ref' must be an int")
    rect = raw["rect"]
    if not isinstance(rect, (list, tuple)) or len(rect) != 4:
        raise ValueError(f"{where}: field 'rect' must be four ints")
    try:
        rect_tuple = tuple(int(value) for value in rect)
    except (TypeError, ValueError):
        raise ValueError(f"{where}: field 'rect' must be four ints") from None
    return ControlDoc(
        ref=ref,
        name=_string(raw, "name", where),
        role=_string(raw, "role", where),
        kind=_string(raw, "kind", where),
        purpose=_string(raw, "purpose", where),
        rect=rect_tuple,  # type: ignore[arg-type]
    )


def _app_help(raw: object, where: str) -> AppHelp:
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: expected an object, got {type(raw).__name__}")
    for key in _REQUIRED:
        _required(raw, key, where)
    controls_raw = raw["controls"]
    if not isinstance(controls_raw, list):
        raise ValueError(
            f"{where}: field 'controls' must be a list, got "
            f"{type(controls_raw).__name__}")
    controls = [
        _control(entry, f"{where}: controls[{position}]")
        for position, entry in enumerate(controls_raw)
    ]
    sections_raw = raw["sections"]
    if not isinstance(sections_raw, dict):
        raise ValueError(
            f"{where}: field 'sections' must be an object, got "
            f"{type(sections_raw).__name__}")
    sections: dict[str, list[int]] = {}
    for name, refs in sections_raw.items():
        if not isinstance(refs, list) or not all(
                isinstance(ref, int) and not isinstance(ref, bool) for ref in refs):
            raise ValueError(
                f"{where}: field 'sections' maps {name!r} to something that is "
                f"not a list of ints")
        sections[str(name)] = list(refs)
    return AppHelp(
        app=_string(raw, "app", where),
        window=_string(raw, "window", where),
        captured_at=_string(raw, "captured_at", where),
        controls=controls,
        sections=sections,
    )


def load(help_dir: Path) -> HelpIndex:
    """Load every ``*.json`` help doc in ``help_dir`` into a :class:`HelpIndex`.

    A missing directory is an empty index. Each file is schema-checked:
    unknown keys are ignored, a missing required key raises ``ValueError``
    naming the field (and the file), and malformed JSON raises ``ValueError``
    through the JSON decoder.
    """
    directory = Path(help_dir)
    if not directory.is_dir():
        return HelpIndex([])
    docs: list[AppHelp] = []
    for path in sorted(directory.glob("*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        docs.append(_app_help(raw, path.name))
    return HelpIndex(docs)
