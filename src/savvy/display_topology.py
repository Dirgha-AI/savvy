"""Display topology: multi-monitor geometry and DPI scale mapping.

A display is an axis-aligned rectangle in physical pixels at its position on
the virtual desktop, plus a DPI scale factor (``logical = physical / scale``).
The topology validates the whole set up front: non-empty, unique ids, positive
sizes, positive finite scales and no overlapping rectangles (mirrored output
is refused rather than silently resolved), with exactly one primary display.
Geometry in, geometry out -- nothing here touches the OS; a probe callable or
``SAVVY_DISPLAYS`` (JSON) supplies the raw rows so tests stay hermetic.
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Sequence

from .perception import Rect

MAX_DISPLAYS = 16
MAX_COORD = 1_000_000
MAX_SCALE = 8.0


class TopologyError(ValueError):
    """Typed failure: the display topology is missing, invalid or ambiguous."""

    code = "invalid_topology"


def _require_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TopologyError(f"{name} must be an integer")
    return value


def _require_scale(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TopologyError("scale must be a number")
    scale = float(value)
    if not math.isfinite(scale) or scale <= 0 or scale > MAX_SCALE:
        raise TopologyError(f"scale must be finite and in (0, {MAX_SCALE}]")
    return scale


@dataclass(frozen=True)
class Display:
    """One monitor: physical bounds on the virtual desktop and its DPI scale."""

    display_id: str
    x: int
    y: int
    width: int
    height: int
    scale: float = 1.0
    primary: bool = False
    name: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.display_id, str) or not self.display_id.strip():
            raise TopologyError("display_id must be a non-empty string")
        for name in ("x", "y", "width", "height"):
            _require_int(getattr(self, name), name)
        if self.width <= 0 or self.height <= 0:
            raise TopologyError("display width and height must be positive")
        if abs(self.x) > MAX_COORD or abs(self.y) > MAX_COORD:
            raise TopologyError("display origin out of range")
        if self.width > MAX_COORD * 2 or self.height > MAX_COORD * 2:
            raise TopologyError("display size out of range")
        _require_scale(self.scale)
        if not isinstance(self.name, str):
            raise TopologyError("display name must be a string")

    @property
    def bounds(self) -> Rect:
        return Rect(self.x, self.y, self.width, self.height)

    @property
    def logical_width(self) -> int:
        return max(1, round(self.width / self.scale))

    @property
    def logical_height(self) -> int:
        return max(1, round(self.height / self.scale))

    def contains(self, x: int, y: int) -> bool:
        return self.x <= x < self.x + self.width and self.y <= y < self.y + self.height

    def intersects(self, rect: Rect) -> bool:
        return (rect.x < self.x + self.width and rect.x + rect.w > self.x
                and rect.y < self.y + self.height and rect.y + rect.h > self.y)

    def clip(self, rect: Rect) -> Rect:
        x0 = max(self.x, rect.x)
        y0 = max(self.y, rect.y)
        x1 = min(self.x + self.width, rect.x + rect.w)
        y1 = min(self.y + self.height, rect.y + rect.h)
        if x1 <= x0 or y1 <= y0:
            raise TopologyError("rectangle does not intersect display")
        return Rect(x0, y0, x1 - x0, y1 - y0)

    def to_logical(self, x: float, y: float) -> tuple[float, float]:
        """Absolute physical point -> display-relative logical (DIP) point."""
        return ((x - self.x) / self.scale, (y - self.y) / self.scale)

    def to_physical(self, lx: float, ly: float) -> tuple[int, int]:
        """Display-relative logical (DIP) point -> absolute physical point."""
        return (self.x + round(lx * self.scale), self.y + round(ly * self.scale))

    def relative(self, x: int, y: int) -> tuple[float, float]:
        """Normalize a point inside the display to (0..1, 0..1), or raise."""
        if not self.contains(x, y):
            raise TopologyError("point is outside display")
        return ((x - self.x) / self.width, (y - self.y) / self.height)

    def to_dict(self) -> dict:
        return {
            "id": self.display_id, "name": self.name,
            "x": self.x, "y": self.y, "width": self.width, "height": self.height,
            "scale": self.scale, "primary": self.primary,
            "logical_width": self.logical_width, "logical_height": self.logical_height,
        }


def _row_get(row: Mapping[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in row:
            return row[name]
    return default


def _display_from_row(row: Any, index: int) -> Display:
    if not isinstance(row, Mapping):
        raise TopologyError(f"display {index} must be an object")
    display_id = _row_get(row, "id", "display_id", "device")
    if display_id is None:
        raise TopologyError(f"display {index} is missing an id")
    name = _row_get(row, "name", "label", default="")
    return Display(
        display_id=str(display_id),
        x=_row_get(row, "x", "left", default=0),
        y=_row_get(row, "y", "top", default=0),
        width=_row_get(row, "width", "w"),
        height=_row_get(row, "height", "h"),
        scale=_row_get(row, "scale", "dpi_scale", default=1.0),
        primary=bool(_row_get(row, "primary", default=False)),
        name=str(name) if name is not None else "",
    )


@dataclass(frozen=True)
class DisplayTopology:
    """A validated, non-overlapping set of displays with one primary."""

    displays: tuple[Display, ...]

    def __post_init__(self) -> None:
        displays = self.displays
        if not isinstance(displays, tuple) or not displays:
            raise TopologyError("topology needs at least one display")
        if len(displays) > MAX_DISPLAYS:
            raise TopologyError(f"topology exceeds {MAX_DISPLAYS} displays")
        seen: set[str] = set()
        for display in displays:
            if not isinstance(display, Display):
                raise TopologyError("topology displays must be Display instances")
            if display.display_id in seen:
                raise TopologyError(f"duplicate display id: {display.display_id!r}")
            seen.add(display.display_id)
        primaries = [d for d in displays if d.primary]
        if len(primaries) != 1:
            raise TopologyError("topology needs exactly one primary display")
        for i, first in enumerate(displays):
            for second in displays[i + 1:]:
                if (first.x < second.x + second.width and second.x < first.x + first.width
                        and first.y < second.y + second.height
                        and second.y < first.y + first.height):
                    raise TopologyError(
                        f"overlapping displays: {first.display_id!r} and {second.display_id!r}")

    @property
    def primary(self) -> Display:
        return next(d for d in self.displays if d.primary)

    @property
    def virtual_bounds(self) -> Rect:
        x0 = min(d.x for d in self.displays)
        y0 = min(d.y for d in self.displays)
        x1 = max(d.x + d.width for d in self.displays)
        y1 = max(d.y + d.height for d in self.displays)
        return Rect(x0, y0, x1 - x0, y1 - y0)

    def get(self, display_id: str) -> Display:
        for display in self.displays:
            if display.display_id == display_id:
                return display
        raise TopologyError(f"unknown display: {display_id!r}")

    def display_for_point(self, x: int, y: int) -> Display | None:
        for display in self.displays:
            if display.contains(x, y):
                return display
        return None

    def display_for_rect(self, rect: Rect) -> Display:
        """Display with the largest intersection area; ties go to the primary."""
        if not isinstance(rect, Rect):
            raise TopologyError("rect must be a Rect")
        scored: list[tuple[int, Display]] = []
        for display in self.displays:
            if not display.intersects(rect):
                continue
            clipped = display.clip(rect)
            scored.append((clipped.w * clipped.h, display))
        if not scored:
            raise TopologyError("rectangle does not intersect any display")
        best_area = max(area for area, _ in scored)
        winners = [display for area, display in scored if area == best_area]
        for display in winners:
            if display.primary:
                return display
        return winners[0]

    def clamp_to(self, rect: Rect, display_id: str | None = None) -> Rect:
        """Clip a window rectangle into a display, keeping it at least 1x1."""
        display = self.get(display_id) if display_id is not None else self.display_for_rect(rect)
        if display.intersects(rect):
            return display.clip(rect)
        w = max(1, min(rect.w, display.width))
        h = max(1, min(rect.h, display.height))
        x = max(display.x, min(rect.x, display.x + display.width - w))
        y = max(display.y, min(rect.y, display.y + display.height - h))
        return Rect(x, y, w, h)

    def translate(self, rect: Rect, from_display: str, to_display: str) -> Rect:
        """Keep a rectangle's relative logical position when moving displays."""
        source = self.get(from_display)
        target = self.get(to_display)
        cx, cy = rect.x + rect.w / 2, rect.y + rect.h / 2
        rx = max(0.0, min(1.0, (cx - source.x) / source.width))
        ry = max(0.0, min(1.0, (cy - source.y) / source.height))
        w = max(1, round(rect.w * target.scale / source.scale))
        h = max(1, round(rect.h * target.scale / source.scale))
        x = target.x + round(rx * target.width - w / 2)
        y = target.y + round(ry * target.height - h / 2)
        return self.clamp_to(Rect(x, y, w, h), target.display_id)

    def to_dict(self) -> dict:
        bounds = self.virtual_bounds
        return {
            "primary": self.primary.display_id,
            "virtual_bounds": {"x": bounds.x, "y": bounds.y, "w": bounds.w, "h": bounds.h},
            "displays": [d.to_dict() for d in self.displays],
        }

    @classmethod
    def from_dicts(cls, rows: Iterable[Any]) -> "DisplayTopology":
        items = list(rows)
        if not items:
            raise TopologyError("no displays provided")
        displays = tuple(_display_from_row(row, i) for i, row in enumerate(items))
        return cls(displays)

    @classmethod
    def from_json(cls, text: str) -> "DisplayTopology":
        try:
            raw = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise TopologyError(f"display JSON is invalid: {exc}") from None
        if isinstance(raw, Mapping):
            raw = raw.get("displays")
        if not isinstance(raw, list):
            raise TopologyError("display JSON must be a list or an object with a displays list")
        return cls.from_dicts(raw)


def detect_topology(
    probe: Callable[[], Sequence[Any]] | None = None,
    env: Mapping[str, str] | None = None,
) -> DisplayTopology:
    """Build the topology from ``SAVVY_DISPLAYS`` JSON, an injected probe or
    the live OS display probe when ``SAVVY_LIVE=1``.

    Fails closed: no probe and no environment value raises ``TopologyError``
    instead of guessing a single primary display.
    """
    environ = os.environ if env is None else env
    raw = environ.get("SAVVY_DISPLAYS")
    if raw:
        return DisplayTopology.from_json(raw)
    if probe is None and str(environ.get("SAVVY_LIVE", "")).strip() == "1":
        from .live_probe import LiveProbeError, probe_displays
        try:
            rows = probe_displays(env=environ)
        except LiveProbeError as exc:
            raise TopologyError(f"live display probe failed: {exc}") from None
        return DisplayTopology.from_dicts(rows)
    if probe is None:
        raise TopologyError(
            "no display source: set SAVVY_DISPLAYS, set SAVVY_LIVE=1 or pass "
            "a probe callable")
    try:
        rows = probe()
    except TopologyError:
        raise
    except Exception as exc:
        raise TopologyError(f"display probe failed: {type(exc).__name__}") from None
    if not isinstance(rows, (list, tuple)):
        raise TopologyError("display probe must return a list of display objects")
    return DisplayTopology.from_dicts(rows)
