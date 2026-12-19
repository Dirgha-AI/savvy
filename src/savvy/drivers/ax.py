"""macOS Accessibility (AX) perception: parse an AX tree dump (read-only).
A real macOS host feeds this from the Accessibility API -- ``osascript`` with
System Events or pyobjc's AXUIElement -- once the user grants Accessibility
permission. This host is Windows, so nothing here touches a real AX API:
``parse_ax_dump`` builds an :class:`AxSnapshot` from a dict and
:class:`FakeAxTransport` serves one in tests; malformed dumps raise
:class:`AxParseError` and geometry-less nodes are dropped with a reason.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from savvy.locate import Element

# AX role -> planner-facing kind. Anything not listed keeps its AX role.
KINDS = {
    "AXButton": "button",
    "AXTextField": "input",
    "AXTextArea": "input",
    "AXStaticText": "text",
    "AXLink": "link",
    "AXImage": "image",
}


class AxParseError(ValueError):
    """The AX dump is not a well-formed tree; parsing refuses to guess."""


@dataclass
class AxNode:
    """One Accessibility node, geometry already resolved to ints."""

    role: str
    title: str = ""
    value: str = ""
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0
    enabled: bool = True
    children: tuple[AxNode, ...] = ()
    # Set when the dump carried no usable geometry; such a node is never
    # flattened into an Element (children are still visited).
    drop_reason: str | None = None


@dataclass
class AxSnapshot:
    """A parsed AX tree: application name, window title and root node."""

    app: str
    window: str
    root: AxNode


def _text(value: object) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _int(value: object) -> int | None:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value == value and abs(value) != float("inf") else None
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except ValueError:
            return None
    return None


def _flag(value: object, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return default


def _box(raw: object) -> tuple[int, int, int, int] | None:
    """[x, y, w, h] from a dict/list, or None unless all four are numbers."""
    if isinstance(raw, dict):
        raw = [raw.get("x"), raw.get("y"),
               raw.get("width", raw.get("w")),
               raw.get("height", raw.get("h"))]
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    numbers = [_int(value) for value in raw]
    if any(number is None for number in numbers):
        return None
    x, y, w, h = numbers
    return int(x), int(y), int(w), int(h)  # type: ignore[arg-type]


def _geometry(raw: dict) -> tuple[int, int, int, int] | None:
    """Resolve a node's box from ``frame`` or ``AXPosition`` + ``AXSize``."""
    for key in ("frame", "AXFrame"):
        if key in raw:
            box = _box(raw.get(key))
            if box is not None:
                return box
    position = raw.get("AXPosition")
    size = raw.get("AXSize")
    if position is None or size is None:
        return None
    x = y = w = h = None
    if isinstance(position, dict):
        x, y = position.get("x"), position.get("y")
    elif isinstance(position, (list, tuple)) and len(position) >= 2:
        x, y = position[0], position[1]
    if isinstance(size, dict):
        w = size.get("width", size.get("w"))
        h = size.get("height", size.get("h"))
    elif isinstance(size, (list, tuple)) and len(size) >= 2:
        w, h = size[0], size[1]
    return _box([x, y, w, h])


def _node(raw: object, path: str) -> AxNode:
    if not isinstance(raw, dict):
        raise AxParseError(
            f"{path}: expected a node object, got {type(raw).__name__}")
    role = _text(raw.get("AXRole", raw.get("role"))).strip() or "AXUnknown"
    children_raw = raw.get("AXChildren", raw.get("children"))
    if children_raw is None:
        children: tuple[AxNode, ...] = ()
    elif isinstance(children_raw, list):
        children = tuple(
            _node(child, f"{path}.AXChildren[{index}]")
            for index, child in enumerate(children_raw))
    else:
        raise AxParseError(
            f"{path}: AXChildren must be a list, got "
            f"{type(children_raw).__name__}")
    box = _geometry(raw)
    if box is None:
        x = y = w = h = 0
        drop_reason: str | None = "missing geometry (no frame or AXPosition/AXSize)"
    else:
        (x, y, w, h), drop_reason = box, None
    return AxNode(
        role=role,
        title=_text(raw.get("AXTitle", raw.get("title"))),
        value=_text(raw.get("AXValue", raw.get("value"))),
        x=x, y=y, w=w, h=h,
        enabled=_flag(raw.get("AXEnabled", raw.get("enabled"))),
        children=children,
        drop_reason=drop_reason,
    )


def _first_title(node: AxNode, role: str) -> str:
    for candidate in _walk(node):
        if candidate.role == role and candidate.title:
            return candidate.title
    return ""


def parse_ax_dump(data: dict) -> AxSnapshot:
    """Parse a macOS AX JSON dump into an :class:`AxSnapshot`.

    Node keys: ``AXRole``, ``AXTitle``, ``AXValue``, ``AXEnabled``,
    ``AXChildren`` and geometry as ``frame`` (dict) or ``AXPosition`` +
    ``AXSize``. A node with no usable geometry keeps zero ints and a
    ``drop_reason``; it is skipped by :func:`to_elements` but its children
    are still visited. Raises :class:`AxParseError` on a malformed dump.
    """
    if not isinstance(data, dict):
        raise AxParseError(
            f"AX dump must be a JSON object, got {type(data).__name__}")
    root = _node(data, "root")
    app = _text(data.get("app")).strip() or (
        root.title if root.role in ("AXApplication", "AXApp") else "")
    window = _text(data.get("window")).strip() or _first_title(root, "AXWindow")
    if not window and root.role == "AXWindow":
        window = root.title
    return AxSnapshot(app=app, window=window, root=root)


def kind_for(role: str) -> str:
    """Planner-facing kind for an AX role; unmapped roles stay as-is."""
    return KINDS.get(role, role)


def _walk(node: AxNode):
    yield node
    for child in node.children:
        yield from _walk(child)


def _element_pairs(snapshot: AxSnapshot) -> list[tuple[Element, AxNode]]:
    """Depth-first, 1-based Elements paired with their source node."""
    pairs: list[tuple[Element, AxNode]] = []
    for node in _walk(snapshot.root):
        if node.drop_reason is not None or node.w <= 0 or node.h <= 0:
            continue
        pairs.append((Element(
            ref=len(pairs) + 1,
            source="ax",
            role=kind_for(node.role),
            name=node.title or node.value,
            bounds=(node.x, node.y, node.w, node.h),
            enabled=node.enabled,
            score=1.0,
        ), node))
    return pairs


def to_elements(snapshot: AxSnapshot) -> list[Element]:
    """Flatten the tree in reading order into stable, 1-based Elements."""
    return [element for element, _ in _element_pairs(snapshot)]


def find_by_title(snapshot: AxSnapshot, text: str,
                  role: str | None = None) -> Element | None:
    """First Element whose title contains ``text`` (case-insensitive), then value.

    ``role`` filters on the mapped kind (e.g. ``"button"``), case-insensitively.
    """
    needle = _text(text).strip().casefold()
    if not needle:
        return None
    role_cf = _text(role).strip().casefold() or None
    pairs = _element_pairs(snapshot)
    for node_key in ("title", "value"):
        for element, node in pairs:
            if role_cf is not None and element.role.casefold() != role_cf:
                continue
            if needle in getattr(node, node_key).casefold():
                return element
    return None


@runtime_checkable
class AxTransport(Protocol):
    """Minimal transport: one parsed AX snapshot per call."""

    def snapshot(self) -> AxSnapshot:
        ...


class FakeAxTransport:
    """Test transport over a canned dump dict; never touches a real AX API."""

    def __init__(self, data: dict):
        self.data = data
        self.calls = 0

    def snapshot(self) -> AxSnapshot:
        self.calls += 1
        return parse_ax_dump(self.data)
