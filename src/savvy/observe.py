"""One observation pass: latest frame, changed blocks, fused element table.

The loop needs a single snapshot per turn: the current gray frame, which grid
blocks changed since the previous frame (perception.changed_regions), and one
fused element table from every perception channel that is wired in -- the UIA
tree, the browser DOM, an optional pixel point -- numbered by locate.fuse.
``Observation`` is that snapshot; ``Observer`` keeps the little state between
passes (last frame, last observation) and composes the drivers.

Fail closed: every source runs inside its own try/except. A failing source is
reported in ``Observation.error`` (all failures joined by ``"; "``) and the
rest of the pass still contributes -- ``observe`` never raises. Every
dependency is injectable (capture callable, UIA dump callable, DOM driver), so
tests compose fakes instead of touching PowerShell or the screen; only the
default capture falls back to the real driver, imported lazily.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

from .identity_gate import WindowIdentity
from .locate import Element, fuse, pixel_candidate, to_element_table
from .perception import Rect, changed_regions
from .readback import SystemClock

DEFAULT_WIDTH = 960
DEFAULT_HEIGHT = 540
BLOCK = 64


def _error(source: str, exc: BaseException) -> str:
    return f"{source}: {type(exc).__name__}: {exc}"


def _default_capture(width: int, height: int) -> bytes:
    """Real screen capture, imported lazily so importing this module stays cheap."""
    from .drivers.screen_win import capture_raw

    return capture_raw(width, height)


def _rects(exclude) -> tuple[Rect, ...]:
    """Normalize excluded regions: Rect instances or (x, y, w, h) sequences."""
    out: list[Rect] = []
    for item in exclude or ():
        if isinstance(item, Rect):
            out.append(item)
        elif isinstance(item, (list, tuple)) and len(item) == 4:
            out.append(Rect(*(int(v) for v in item)))
        else:
            raise TypeError(f"exclude entries must be Rect or (x, y, w, h), got {item!r}")
    return tuple(out)


def _rows(raw, source: str) -> list[dict]:
    """Driver rows -> locate.fuse rows labelled with their channel as ``source``.

    Keeps the drivers' element schema ({ref, role, name, bounds, enabled,
    offscreen}); fuse does the normalization, dropping and dedupe. A non-list
    source payload is a source failure (raised, caught by the caller).
    """
    if not isinstance(raw, (list, tuple)):
        raise TypeError(f"expected list of element dicts, got {type(raw).__name__}")
    out: list[dict] = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        out.append({
            "source": source,
            "ref": row.get("ref"),
            "role": row.get("role"),
            "name": row.get("name"),
            "bounds": row.get("bounds"),
            "enabled": row.get("enabled", True),
            "offscreen": row.get("offscreen", False),
            "stable_id": row.get("stable_id", ""),
            "value": row.get("value", ""),
        })
    return out


@dataclass
class Observation:
    """One pass: frame (or None), changed blocks, elements, identity metadata."""

    frame: bytes | None
    width: int
    height: int
    changed: list[tuple[int, int]]
    elements: list[Element]
    error: str | None = None
    window: WindowIdentity | None = None
    seq: int = 0
    frame_sha256: str = ""
    captured_at_ms: int = 0

    def summary(self, max_elements: int = 10) -> str:
        """One compact line: size, changed count, top elements, error if any."""
        parts = [f"{self.width}x{self.height}", f"{len(self.changed)} changed"]
        shown = self.elements[:max(0, max_elements)]
        if shown:
            text = ", ".join(
                f"#{e.ref} {e.role} {e.name} ({e.source})" for e in shown)
            if len(self.elements) > len(shown):
                text += f", +{len(self.elements) - len(shown)} more"
            parts.append(text)
        else:
            parts.append("no elements")
        if self.error:
            parts.append("error: " + " ".join(str(self.error).split()))
        return " | ".join(parts)


class Observer:
    """Composes capture, UIA, DOM and pixel into one Observation per pass.

    ``capture`` is called as ``capture(width, height)`` and must return a
    width*height single-channel gray frame; it defaults to the real Windows
    capture (lazy import). ``uia`` is called as ``uia()`` returning the UIA
    dump rows; ``dom`` needs a ``snapshot()`` returning DOM rows. Both default
    to None: a channel that is not wired in is simply skipped, so tests never
    reach PowerShell or the OS.
    """

    def __init__(self, capture=None, uia=None, dom=None,
                 width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT,
                 exclude=(), clock=None, window_probe=None):
        self.width = int(width)
        self.height = int(height)
        self.exclude = _rects(exclude)
        self._capture_fn = capture
        self._uia_fn = uia
        self._dom = dom
        self._clock = clock if clock is not None else SystemClock()
        self._window_probe = window_probe
        self._seq = 0
        self.last_frame: bytes | None = None
        self.last_observation: Observation | None = None

    def observe(self, use_uia: bool = True, use_dom: bool = False,
                use_pixel: bool = False,
                point: tuple[int, int] | None = None) -> Observation:
        """Run one pass; a failing source is recorded, never raised.

        ``use_pixel`` needs a ``point``: a bare flag has no coordinates to
        click, so without a point the pixel channel is skipped.
        """
        errors: list[str] = []

        frame: bytes | None = None
        try:
            capture = self._capture_fn or _default_capture
            raw = capture(self.width, self.height)
            if not isinstance(raw, (bytes, bytearray)):
                raise TypeError(f"returned {type(raw).__name__}, expected bytes")
            data = bytes(raw)
            if len(data) != self.width * self.height:
                raise ValueError(
                    f"returned {len(data)} bytes, expected {self.width * self.height}")
            frame = data
        except Exception as exc:  # fail closed: a source never takes the pass down
            errors.append(_error("capture", exc))

        changed: list[tuple[int, int]] = []
        if frame is not None:
            if self.last_frame is not None:
                try:
                    changed = changed_regions(self.last_frame, frame,
                                              self.width, self.height,
                                              BLOCK, self.exclude)
                except Exception as exc:
                    errors.append(_error("diff", exc))
            self.last_frame = frame

        tables: list[list[dict]] = []
        if use_uia and self._uia_fn is not None:
            try:
                tables.append(_rows(self._uia_fn(), "uia"))
            except Exception as exc:
                errors.append(_error("uia", exc))
        if use_dom and self._dom is not None:
            try:
                tables.append(_rows(self._dom.snapshot(), "dom"))
            except Exception as exc:
                errors.append(_error("dom", exc))
        if use_pixel and point is not None:
            try:
                x, y = point
                tables.append([pixel_candidate(int(x), int(y))])
            except Exception as exc:
                errors.append(_error("pixel", exc))

        elements: list[Element] = []
        if tables:
            try:
                elements = fuse(*tables)
            except Exception as exc:  # fuse is pure, but a pass never raises
                errors.append(_error("fuse", exc))

        self._seq += 1
        frame_sha256 = (hashlib.sha256(frame).hexdigest()
                        if frame is not None else "")
        captured_at_ms = 0
        try:
            captured_at_ms = int(self._clock.now_ms())
        except Exception as exc:
            errors.append(_error("clock", exc))
        window = None
        if self._window_probe is not None:
            try:
                window = self._read_window()
            except Exception as exc:
                errors.append(_error("window", exc))

        observation = Observation(frame=frame, width=self.width,
                                  height=self.height, changed=changed,
                                  elements=elements,
                                  error="; ".join(errors) or None,
                                  window=window, seq=self._seq,
                                  frame_sha256=frame_sha256,
                                  captured_at_ms=captured_at_ms)
        self.last_observation = observation
        return observation

    def _read_window(self) -> WindowIdentity | None:
        probe = self._window_probe
        if callable(probe):
            raw = probe()
        else:
            raw = probe.snapshot()
        if raw is None or isinstance(raw, WindowIdentity):
            return raw
        if isinstance(raw, dict):
            return WindowIdentity(
                app_id=str(raw.get("app_id", "")),
                pid=int(raw.get("pid", 0) or 0),
                window_id=str(raw.get("window_id", "")),
                title_sha256=str(raw.get("title_sha256", "")),
                origin=str(raw.get("origin", "")),
            )
        raise TypeError(
            f"window_probe returned {type(raw).__name__}, expected WindowIdentity")

    def element_table(self) -> set[int]:
        """Fused refs from the last observation (empty before the first pass)."""
        if self.last_observation is None:
            return set()
        return to_element_table(self.last_observation.elements)

    def reset(self) -> None:
        """Drop the frame baseline and last observation; the next pass starts fresh."""
        self.last_frame = None
        self.last_observation = None
