"""Perception fusion: one element table from a11y, DOM and pixel channels.

Savvy perceives through several channels -- the UIA tree (drivers/uia.py),
the browser DOM (browser_dom.py) and pixel models that return coordinates
only. The planner's grammar may only reference ``#N`` ids that were shown to
it (see grammar.parse_line), so the channels are fused into ONE numbered
table first: normalize, drop what cannot be acted on (disabled, offscreen,
no role/name), dedupe what several channels saw (same normalized role+name
and near-identical bounds), keep the richer source on duplicates
(uia > dom > pixel) and add a small agreement bonus when more than one
channel confirms an element. Fusion is deterministic: the same rows always
produce the same refs, whatever order they arrived in.

Each input table is a list of dicts shaped like the drivers' elements
(``role``, ``name``, ``bounds``, ``enabled``, ``offscreen``); an entry's own
``"source"`` key wins, else a table is labelled by position against
``prefer`` (or pass a ``(source, rows)`` pair to be explicit).
"""
from __future__ import annotations

from dataclasses import dataclass

SOURCES = ("uia", "dom", "pixel")
BASE_SCORE = 1.0
AGREEMENT_BONUS = 0.1
IOU_MATCH = 0.8


@dataclass
class Element:
    ref: int
    source: str
    role: str
    name: str
    bounds: tuple[int, int, int, int] | None
    enabled: bool
    score: float
    stable_id: str = ""
    value: str = ""


def _text(value) -> str:
    return " ".join(str(value or "").split())


def _norm(value) -> str:
    return _text(value).casefold()


def _bounds(raw) -> tuple[int, int, int, int] | None:
    if isinstance(raw, dict):
        raw = [raw.get("x"), raw.get("y"), raw.get("w"), raw.get("h")]
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    try:
        x, y, w, h = (int(float(v)) for v in raw)
    except (TypeError, ValueError):
        return None
    return (x, y, max(0, w), max(0, h))


def iou(a, b) -> float:
    """Intersection-over-union of two [x, y, w, h] boxes (0.0 for empty boxes)."""
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return 0.0
    iw = max(0, min(ax + aw, bx + bw) - max(ax, bx))
    ih = max(0, min(ay + ah, by + bh) - max(ay, by))
    inter = iw * ih
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def pixel_candidate(x: int, y: int, role: str = "pixel", name: str = "") -> dict:
    """A pixel click as a table row: a 1x1 box at (x, y)."""
    return {"source": "pixel", "role": role, "name": name,
            "bounds": [int(x), int(y), 1, 1], "enabled": True, "offscreen": False}


def _split(table) -> tuple[str | None, object]:
    """(source, rows) for an explicit pair, else (None, table)."""
    if isinstance(table, tuple) and len(table) == 2 and isinstance(table[0], str):
        return table[0], table[1]
    return None, table


def _element(raw, source: str) -> Element | None:
    if not isinstance(raw, dict):
        return None
    if raw.get("enabled") in (False, 0, "0", "false", "False"):
        return None
    if raw.get("offscreen"):
        return None
    role = _text(raw.get("role"))
    name = _text(raw.get("name"))
    if not role:
        return None
    if not name and source == "pixel":
        name = role  # a bare click is still addressable by its role
    if not name:
        return None
    return Element(ref=0, source=source, role=role, name=name,
                   bounds=_bounds(raw.get("bounds")), enabled=True,
                   score=BASE_SCORE,
                   stable_id=_text(raw.get("stable_id")),
                   value=str(raw.get("value") or ""))


def _point_in(point, box) -> bool:
    px, py, pw, ph = point
    if (pw, ph) != (1, 1):
        return False
    bx, by, bw, bh = box
    return bx <= px < bx + bw and by <= py < by + bh


def _same(a: Element, b: Element) -> bool:
    """Same element seen twice: same normalized role+name and overlapping bounds."""
    if _norm(a.role) != _norm(b.role) or _norm(a.name) != _norm(b.name):
        return False
    if a.bounds is None or b.bounds is None:
        return True
    if iou(a.bounds, b.bounds) >= IOU_MATCH:
        return True
    # a 1x1 box is a point: a click inside a control is agreement, not a miss
    return _point_in(a.bounds, b.bounds) or _point_in(b.bounds, a.bounds)


def fuse(*tables, prefer: tuple[str, ...] = SOURCES) -> list[Element]:
    """Merge element tables into one numbered table (see module docstring)."""
    order = tuple(prefer) or SOURCES
    rank = {source: index for index, source in enumerate(order)}

    pool: list[Element] = []
    for index, table in enumerate(tables):
        explicit, rows = _split(table)
        default = explicit or (order[index] if index < len(order) else order[-1])
        if not isinstance(rows, (list, tuple)):
            continue
        for raw in rows:
            source = default
            if isinstance(raw, dict) and _text(raw.get("source")):
                source = _text(raw.get("source"))
            element = _element(raw, source)
            if element is not None:
                pool.append(element)

    # deterministic grouping order: best source first, then stable text keys
    pool.sort(key=lambda e: (rank.get(e.source, len(order)), _norm(e.name),
                             _norm(e.role), e.bounds or ()))

    groups: list[tuple[Element, set[str]]] = []
    for element in pool:
        for representative, seen in groups:
            if _same(representative, element):
                seen.add(element.source)
                break
        else:
            groups.append((element, {element.source}))

    out: list[Element] = []
    for element, seen in groups:
        element.score = round(BASE_SCORE + AGREEMENT_BONUS * (len(seen) - 1), 2)
        out.append(element)
    out.sort(key=lambda e: (-e.score, rank.get(e.source, len(order)),
                            _norm(e.name), _norm(e.role), e.bounds or ()))
    for ref, element in enumerate(out, start=1):
        element.ref = ref
    return out


def to_element_table(elements) -> set[int]:
    """Refs the planner was shown; savvy.grammar validates `press #N` against this."""
    refs: set[int] = set()
    for element in elements or ():
        ref = element.ref if isinstance(element, Element) else (
            element.get("ref") if isinstance(element, dict) else None)
        if isinstance(ref, int) and not isinstance(ref, bool):
            refs.add(ref)
    return refs


def describe(elements, ref: int) -> str:
    """Human-readable line for one fused element, by ref."""
    element = next((e for e in elements or ()
                    if isinstance(e, Element) and e.ref == ref), None)
    if element is None:
        return f"#{ref} not found"
    if element.bounds is None:
        where = "no bounds"
    else:
        x, y, w, h = element.bounds
        where = f"at ({x},{y}) size {w}x{h}"
    return (f'#{element.ref} {element.role} "{element.name}" {where} '
            f"[{element.source}, score {element.score:.2f}]")
