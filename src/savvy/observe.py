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
from dataclasses import dataclass, field

from .identity_gate import WindowIdentity
from .judge import InjectionJudge, empty_signals, receipt_fields
from .locate import Element, fuse, pixel_candidate, to_element_table
from .perception import Rect, changed_regions
from .privacy import known_secret_values, redact_for_model, redact_payload
from .readback import SystemClock

DEFAULT_WIDTH = 960
DEFAULT_HEIGHT = 540
BLOCK = 64


def _error(source: str, exc: BaseException) -> str:
    return f"{source}: {type(exc).__name__}: {exc}"


def _default_capture(width: int, height: int):
    """Enable the model-facing image only when capture form explicitly allows it."""
    from .drivers import screen

    return screen.capture_live(width, height, capture_form="env")


def _rect(value) -> Rect:
    """Normalize one rectangle: Rect, (x, y, w, h) sequence or dict."""
    if isinstance(value, Rect):
        return value
    if isinstance(value, dict):
        try:
            value = (value["x"], value["y"], value["w"], value["h"])
        except KeyError as exc:
            raise TypeError(f"rectangle dict missing {exc.args[0]!r}") from exc
    if isinstance(value, (list, tuple)) and len(value) == 4:
        return Rect(*(int(v) for v in value))
    raise TypeError(f"rectangle must be Rect or (x, y, w, h), got {value!r}")


def _rects(exclude) -> tuple[Rect, ...]:
    """Normalize excluded regions: Rect instances or (x, y, w, h) sequences."""
    return tuple(_rect(item) for item in (exclude or ()))


def _windows(windows) -> tuple[tuple[Rect, str], ...]:
    """Normalize overlay/window exclusion entries into (rect, window_id).

    An entry is an object with ``bounds`` (and optional ``window_id``/``name``,
    ``visible``, ``excluded_from_capture``) or a dict with the same keys. A
    hidden or non-excluded window contributes nothing. This is duck-typed so
    the observation layer stays independent of the overlay module.
    """
    out: list[tuple[Rect, str]] = []
    for item in windows or ():
        if isinstance(item, dict):
            bounds = item.get("bounds")
            window_id = item.get("window_id") or item.get("name") or "overlay"
            visible = item.get("visible", True)
            excluded = item.get("excluded_from_capture", item.get("excluded", True))
        else:
            bounds = getattr(item, "bounds", None)
            window_id = getattr(item, "window_id", getattr(item, "name", "overlay"))
            visible = getattr(item, "visible", True)
            excluded = getattr(item, "excluded_from_capture", getattr(item, "excluded", True))
        if not (visible and excluded):
            continue
        if bounds is None:
            raise TypeError(f"exclude_windows entry has no bounds: {item!r}")
        out.append((_rect(bounds), str(window_id)))
    return tuple(out)


def _mask_excluded(data: bytes, width: int, height: int,
                   exclude: tuple[Rect, ...],
                   baseline: bytes | None) -> bytes:
    """Remove excluded pixels from a frame (previous frame fill, else zero).

    The overlay is an always-on-top surface, so its pixels can bleed into a raw
    capture. Masking replaces every excluded rectangle with the previous frame
    where available (temporal occlusion fill) or zero on the first pass, so
    overlay content never enters the observation frame or its diff.
    """
    if not exclude:
        return data
    masked = bytearray(data)
    fill = baseline if baseline is not None and len(baseline) == len(data) else None
    for rect in exclude:
        x0 = max(0, rect.x)
        y0 = max(0, rect.y)
        x1 = min(width, rect.x + rect.w)
        y1 = min(height, rect.y + rect.h)
        if x1 <= x0 or y1 <= y0:
            continue
        for row in range(y0, y1):
            start = row * width + x0
            end = row * width + x1
            if fill is not None:
                masked[start:end] = fill[start:end]
            else:
                masked[start:end] = b"\x00" * (end - start)
    return bytes(masked)


def _bounds_inside(bounds, rects: tuple[Rect, ...]) -> bool:
    """True when an element's bounds are fully inside any excluded rectangle."""
    if bounds is None or len(bounds) != 4:
        return False
    x, y, w, h = (int(v) for v in bounds)
    if w < 0 or h < 0:
        return False
    return any(
        x >= r.x and y >= r.y and x + w <= r.x + r.w and y + h <= r.y + r.h
        for r in rects
    )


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
    """One pass: frame (or None), changed blocks, elements, identity metadata.

    ``excluded`` and ``excluded_windows`` record the overlay/DLP regions and
    window ids that were masked out of the frame and element table, so a
    receipt or audit can prove the overlay never entered the observation.

    ``judge`` holds the deterministic injection/bot-block signals for this
    pass (``None`` only on hand-built observations before judging).
    """

    frame: bytes | None = field(repr=False)
    width: int
    height: int
    changed: list[tuple[int, int]]
    elements: list[Element]
    error: str | None = None
    window: WindowIdentity | None = None
    seq: int = 0
    frame_sha256: str = ""
    captured_at_ms: int = 0
    excluded: tuple[Rect, ...] = ()
    excluded_windows: tuple[str, ...] = ()
    judge: dict | None = None
    image: bytes | None = field(default=None, repr=False)
    image_size: tuple[int, int] | None = None
    capture_form: str = "text"

    @property
    def flagged(self) -> bool:
        """True when either judge flag is set on this observation."""
        signals = self.judge or {}
        return bool(signals.get("prompt_injection_detected")
                    or signals.get("bot_block_or_captcha_detected"))

    def summary(self, max_elements: int = 10,
                secrets: object | None = None) -> str:
        """One compact line: size, changed count, top elements, error if any.

        Known secret values (vault or iterable) are redacted before returning.
        """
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
        line = " | ".join(parts)
        return redact_for_model(line, secrets=known_secret_values(secrets))

    def metadata(self, secrets: object | None = None) -> dict:
        """Serializable screenshot metadata with secret values redacted.

        Carries dimensions, changed-block count, a frame hash (never raw frame
        bytes), element descriptors and the error string. Values are scrubbed
        against ``secrets`` (vault or iterable) and the standard privacy
        patterns before serialization.
        """
        values = known_secret_values(secrets)
        raw = {
            "width": self.width,
            "height": self.height,
            "changed_blocks": len(self.changed),
            "capture_form": self.capture_form,
            "image_size": list(self.image_size) if self.image_size else None,
            "frame_sha256": (
                hashlib.sha256(self.image).hexdigest()
                if self.capture_form == "model-form" and self.image is not None
                else (hashlib.sha256(self.frame).hexdigest() if self.frame else "")),
            "elements": [
                {
                    "ref": element.ref,
                    "source": element.source,
                    "role": element.role,
                    "name": element.name,
                    "bounds": list(element.bounds),
                }
                for element in self.elements
            ],
            "error": self.error or "",
        }
        return redact_payload(raw, secrets=values)  # type: ignore[return-value]

    def screenshot_metadata(self) -> dict:
        """Serializable capture metadata: counts plus excluded overlay regions."""
        return {
            "width": self.width,
            "height": self.height,
            "changed_count": len(self.changed),
            "element_count": len(self.elements),
            "excluded_windows": list(self.excluded_windows),
            "excluded_regions": [
                {"x": r.x, "y": r.y, "w": r.w, "h": r.h} for r in self.excluded
            ],
        }


class Observer:
    """Composes capture, UIA, DOM and pixel into one Observation per pass.

    ``capture`` is called as ``capture(width, height)`` and must return a
    width*height single-channel gray frame; it defaults to the real Windows
    capture (lazy import). ``uia`` is called as ``uia()`` returning the UIA
    dump rows; ``dom`` needs a ``snapshot()`` returning DOM rows. Both default
    to None: a channel that is not wired in is simply skipped, so tests never
    reach PowerShell or the OS.

    ``exclude`` holds explicit rectangles (Savvy's own surface, password
    managers, DLP regions); ``exclude_windows`` holds overlay window objects
    (``bounds`` plus optional ``window_id``/``visible``/``excluded_from_capture``)
    or equivalent dicts. Both are masked from the frame, skipped by the diff
    and removed from the fused element table.
    """

    def __init__(self, capture=None, uia=None, dom=None,
                 width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT,
                 exclude=(), exclude_windows=(), clock=None, window_probe=None,
                 ocr=None, judge=None):
        self.width = int(width)
        self.height = int(height)
        windows = _windows(exclude_windows)
        self.exclude = _rects(exclude) + tuple(rect for rect, _ in windows)
        self.excluded_windows = tuple(window_id for _, window_id in windows)
        self._capture_fn = capture
        self._uia_fn = uia
        self._dom = dom
        self._clock = clock if clock is not None else SystemClock()
        self._window_probe = window_probe
        self._seq = 0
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
        capture_form = "text"
        image_size = None
        png = None
        try:
            capture = self._capture_fn or _default_capture
            raw = capture(self.width, self.height)
            png = getattr(raw, "png", None)
            if png is not None:
                if not isinstance(raw.frame, bytes):
                    raise TypeError("model capture returned no gray diff frame")
                if ((not isinstance(png, bytes) or png[:8] != b"\x89PNG\r\n\x1a\n")
                        or raw.png_width <= 0 or raw.png_height <= 0):
                    raise ValueError("invalid model capture PNG")
                data = raw.frame
                capture_form = "model-form"
            else:
                if not isinstance(raw, (bytes, bytearray)):
                    raise TypeError(f"returned {type(raw).__name__}, expected bytes")
                data = bytes(raw)
                capture_form = "text"
            if len(data) != self.width * self.height:
                raise ValueError(
                    f"returned {len(data)} bytes, expected {self.width * self.height}")
            frame = _mask_excluded(data, self.width, self.height,
                                   self.exclude, self.last_frame)
            if png is not None:
                from .drivers.screen import png_to_rgb

                nw, nh, rgb = png_to_rgb(png)
                if (nw, nh) != (raw.png_width, raw.png_height):
                    raise ValueError("model PNG dimensions do not match capture metadata")
                image_size = (nw, nh)
                if self.exclude:
                    from .drivers.screen import rgb_to_png

                    mask = bytearray(rgb)
                    for rect in self.exclude:
                        left = max(0, min(nw, rect.x * nw // self.width))
                        top = max(0, min(nh, rect.y * nh // self.height))
                        right = max(0, min(nw, -(-(rect.x + rect.w) * nw // self.width)))
                        bottom = max(0, min(nh, -(-(rect.y + rect.h) * nh // self.height)))
                        for y in range(top, bottom):
                            start = (y * nw + left) * 3
                            end = (y * nw + right) * 3
                            mask[start:end] = b"\x00" * (end - start)
                    png = rgb_to_png(bytes(mask), nw, nh)
        except Exception as exc:  # fail closed, including partially masked images
            frame, png, image_size = None, None, None
            capture_form = "text"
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
        if self.exclude:
            elements = [e for e in elements if not _bounds_inside(e.bounds, self.exclude)]

        self._seq += 1
        model_frame = png if frame is not None and capture_form == "model-form" else None
        frame_sha256 = (hashlib.sha256(model_frame if model_frame is not None else frame).hexdigest()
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

        observation = Observation(frame=frame,
                                  image=model_frame,
                                  image_size=image_size if model_frame is not None else None,
                                  capture_form=capture_form if model_frame is not None else "text",
                                  width=self.width,
                                  height=self.height, changed=changed,
                                  elements=elements,
                                  error="; ".join(errors) or None,
                                  window=window, seq=self._seq,
                                  frame_sha256=frame_sha256,
                                  captured_at_ms=captured_at_ms,
                                  excluded=self.exclude,
                                  excluded_windows=self.excluded_windows)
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
