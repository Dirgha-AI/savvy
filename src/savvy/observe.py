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

from dataclasses import dataclass

from .judge import InjectionJudge, empty_signals, receipt_fields
from .locate import Element, fuse, pixel_candidate, to_element_table
from .perception import Rect, changed_regions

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
        })
    return out


@dataclass
class Observation:
    """One pass: frame (or None), changed block origins, fused elements, error.

    ``judge`` holds the deterministic injection/bot-block signals for this
    pass (``None`` only on hand-built observations before judging).
    """

    frame: bytes | None
    width: int
    height: int
    changed: list[tuple[int, int]]
    elements: list[Element]
    error: str | None = None
    judge: dict | None = None

    @property
    def flagged(self) -> bool:
        """True when either judge flag is set on this observation."""
        signals = self.judge or {}
        return bool(signals.get("prompt_injection_detected")
                    or signals.get("bot_block_or_captcha_detected"))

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
                 exclude=(), ocr=None, judge=None):
        self.width = int(width)
        self.height = int(height)
        self.exclude = _rects(exclude)
        self._capture_fn = capture
        self._uia_fn = uia
        self._dom = dom
        self._ocr_fn = ocr
        self.judge = judge if judge is not None else InjectionJudge()
        self.last_frame: bytes | None = None
        self.last_observation: Observation | None = None

    def observe(self, use_uia: bool = True, use_dom: bool = False,
                use_pixel: bool = False,
                point: tuple[int, int] | None = None,
                page_text: str = "", ocr_text: str = "",
                tool_outputs=()) -> Observation:
        """Run one pass; a failing source is recorded, never raised.

        ``use_pixel`` needs a ``point``: a bare flag has no coordinates to
        click, so without a point the pixel channel is skipped. The optional
        ``ocr`` channel and the supplied page/OCR/tool text feed the judge
        alongside the fused element names; judge failures fall back to benign
        empty signals and are recorded in ``error``.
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

        ocr_value = ocr_text
        if self._ocr_fn is not None:
            try:
                raw_ocr = self._ocr_fn()
                if isinstance(raw_ocr, str):
                    ocr_value = f"{ocr_text}\n{raw_ocr}" if ocr_text else raw_ocr
                else:
                    ocr_value = ocr_text
                    tool_outputs = (tool_outputs, raw_ocr)
            except Exception as exc:
                errors.append(_error("ocr", exc))

        elements: list[Element] = []
        if tables:
            try:
                elements = fuse(*tables)
            except Exception as exc:  # fuse is pure, but a pass never raises
                errors.append(_error("fuse", exc))

        observation = Observation(frame=frame, width=self.width,
                                  height=self.height, changed=changed,
                                  elements=elements,
                                  error="; ".join(errors) or None)
        try:
            signals = self.judge.judge(observation=observation,
                                       page_text=page_text,
                                       ocr_text=ocr_value,
                                       tool_outputs=tool_outputs)
            observation.judge = receipt_fields(signals)
        except Exception as exc:  # fail closed: a judge plug never takes the pass down
            errors.append(_error("judge", exc))
            observation.judge = empty_signals()
        observation.error = "; ".join(errors) or None
        self.last_observation = observation
        return observation

    def element_table(self) -> set[int]:
        """Fused refs from the last observation (empty before the first pass)."""
        if self.last_observation is None:
            return set()
        return to_element_table(self.last_observation.elements)

    def reset(self) -> None:
        """Drop the frame baseline and last observation; the next pass starts fresh."""
        self.last_frame = None
        self.last_observation = None
