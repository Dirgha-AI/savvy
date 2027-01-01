"""Opt-in screenshot perception: injected icon/OCR, element fusion, set-of-marks.

No OCR or icon engine is bundled or silently installed. Engines are explicitly
injected, costs are records rather than live timings, and action grounding remains
independent: a detected element is not evidence that the model's click is right.
Coordinates use screen pixels and inclusive ``(left, top, right, bottom)`` boxes.
Use an adapter to convert screenshot pixels before parsing HiDPI captures.
"""
from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from typing import Callable, Protocol, Sequence


@dataclass(frozen=True, slots=True)
class VisionDetection:
    bounds: tuple[int, int, int, int]
    text: str = ""
    label: str = ""
    confidence: float | None = None


@dataclass(frozen=True, slots=True)
class VisionElement:
    """An unverified candidate. IDs are deterministic within one parse only."""
    id: str
    bounds: tuple[int, int, int, int]
    sources: tuple[str, ...]
    text: str = ""
    label: str = ""
    confidence: float | None = None

    @property
    def center(self) -> tuple[int, int]:
        left, top, right, bottom = self.bounds
        return ((left + right) // 2, (top + bottom) // 2)

    @property
    def xywh(self) -> tuple[int, int, int, int]:
        left, top, right, bottom = self.bounds
        return (left, top, right - left + 1, bottom - top + 1)


@dataclass(frozen=True, slots=True)
class ScreenParse:
    frame_sha256: str
    width: int
    height: int
    elements: tuple[VisionElement, ...]
    candidate_count: int
    dropped_count: int
    engine_timings_ms: dict[str, float] = field(default_factory=dict)


class IconDetector(Protocol):
    def detect(self, frame: bytes) -> object: ...


class OCRReader(Protocol):
    def read(self, frame: bytes) -> object: ...


class VisionRenderer(Protocol):
    """An image plug: lossless PNG bytes at exactly the original dimensions."""
    def mark(self, frame: bytes, elements: Sequence[VisionElement]) -> bytes: ...


@dataclass(frozen=True, slots=True)
class MarkedFrame:
    """A complete prompt/image/element package for one source-frame digest."""
    source_frame_sha256: str
    image_bytes: bytes
    image_sha256: str
    prompt: str
    elements: tuple[VisionElement, ...]
    width: int
    height: int


def _bounds(value: object, source: str) -> tuple[int, int, int, int]:
    if (not isinstance(value, (tuple, list)) or len(value) != 4
            or any(isinstance(n, bool) or not isinstance(n, int) for n in value)):
        raise ValueError(f"{source}.bounds must be four integer screen pixels (L,T,R,B)")
    if any(abs(n) > 2**53 for n in value):
        raise ValueError(f"{source}.bounds exceeds the safe coordinate limit")
    left, top, right, bottom = value
    if right < left or bottom < top:
        raise ValueError(f"{source}.bounds requires R >= L and B >= T")
    return tuple(value)  # type: ignore[return-value]


def _score(value: object, source: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise ValueError(f"{source}.confidence must be a number in [0,1]")
    return float(value)


def _detections(raw: object, source: str) -> list[VisionDetection]:
    """Validate a small, explicit adapter contract, not arbitrary model output.

    OCR records are ``{text, bounds, confidence?}``; icon records additionally
    accept ``label``. At least one of text/label is required. Usual OCR engines
    with quadrilaterals, relative offsets, or raster coordinates need adapters.
    All four corners must remain in the supplied logical screen coordinate space.
    """
    if raw is None:
        raise ValueError(f"{source} engine must return a sequence; None cannot mean no detections")
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"{source} engine must return a list or tuple of detections")
    result = []
    for item in raw:
        source_name = f"{source}.detections[]"
        if isinstance(item, VisionDetection):
            bounds = _bounds(item.bounds, source_name)
            text, label = item.text, item.label
            score = item.confidence
        elif isinstance(item, dict):
            if set(item) - {"text", "label", "bounds", "confidence"} or "bounds" not in item:
                raise ValueError(f"unsupported {source_name}; use an adapter")
            bounds = _bounds(item["bounds"], source_name)
            text, label = item.get("text", ""), item.get("label", "")
            score = item.get("confidence")
        else:
            raise ValueError(f"{source} detections must be mappings or VisionDetection")
        if not isinstance(text, str) or not isinstance(label, str):
            raise ValueError(f"{source_name}.text/label must be strings")
        if any(ord(char) < 32 for char in text + label):
            raise ValueError(f"{source_name}.text/label cannot contain control characters")
        text, label = text.strip(), label.strip()
        if not text and not label:
            raise ValueError(f"{source_name} needs non-empty text or label")
        if len(text) > 500 or len(label) > 100:
            raise ValueError(f"{source_name}.text/label exceeds its bound")
        result.append(VisionDetection(bounds, text, label, _score(score, source_name)))
    return result


def _call(engine: object, frame: bytes, source: str) -> list[VisionDetection]:
    method = getattr(engine, "detect" if source == "icon" else "read", None)
    if not callable(method):
        raise TypeError(f"{source} plug must implement {source == 'icon' and 'detect' or 'read'}")
    return _detections(method(frame), source)


def _legacy_captions(text: str, origin: tuple[int, int]) -> list[VisionDetection]:
    """The old ``Observer`` text hook, in the same shape as explicit OCR records.

    This is an input parser, not an OCR engine. Disable it with
    ``allow_legacy_text=False`` for strictly vision-only operation. Its legacy
    0.90 caption prior is a deduplication preference, *not* calibrated accuracy.
    """
    left, top = origin
    result = []
    for line in text.splitlines()[:64]:
        match = re.match(r"(-?\d+),(-?\d+):\s+(.+)", line.strip())
        if match:
            x, y = left + int(match[1]), top + int(match[2])
            width = max(2, min(500, len(match[3].strip()) * 6))
            result.append(VisionDetection((x, y - 12, x + width - 1, y),
                                          text=match[3].strip(), confidence=0.90))
    return result


def _iou(a: Sequence[int], b: Sequence[int]) -> float:
    intersection = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(
        0, min(a[3], b[3]) - max(a[1], b[1]))
    if not intersection:
        return 0.0
    union = ((a[2] - a[0]) * (a[3] - a[1])
             + (b[2] - b[0]) * (b[3] - b[1]) - intersection)
    return intersection / union if union else 0.0


class ScreenParser:
    """Frame-local icon/OCR extraction and deterministic element fusion.

    Malformed detections and missing engines fail closed. Detections wholly
    outside the screen and degenerate boxes are discarded. An opt-in legacy
    caption hook is bounded to 64/4,096 characters and never replaces an OCR
    plug. No detection source can bypass the ordinary action gate.
    """

    def __init__(self, *, icons: IconDetector | None = None,
                 ocr: OCRReader | None = None, allow_legacy_text: bool = False):
        self.icons, self.ocr = icons, ocr
        self.allow_legacy_text = bool(allow_legacy_text)
        if icons is None and ocr is None:
            raise ValueError("vision-only parsing requires an icon detector and/or OCR reader")

    def parse(self, frame: bytes, width: int, height: int, *,
              frame_sha256: str, timings_ms: dict[str, float] | None = None,
              legacy_text: str = "", screen_origin: tuple[int, int] = (0, 0)) -> ScreenParse:
        if self.icons is None and self.ocr is None:
            raise ValueError("no vision engine is configured; no candidate is implied")
        if not isinstance(frame, bytes) or not frame:
            raise ValueError("vision parsing requires non-empty frame bytes")
        if isinstance(width, bool) or isinstance(height, bool) or not isinstance(width, int) \
                or not isinstance(height, int) or width <= 0 or height <= 0:
            raise ValueError("vision frame dimensions must be positive integers")
        if not isinstance(frame_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", frame_sha256):
            raise ValueError("vision parsing requires the source frame's SHA-256")
        if len(screen_origin) != 2 or any(not isinstance(v, int) for v in screen_origin):
            raise ValueError("screen_origin must be two integer offsets")
        if not 0 <= len(legacy_text) <= 4096:
            raise ValueError("legacy_text exceeds its 4,096-character bound")
        if self.allow_legacy_text:
            text_captions = _legacy_captions(legacy_text, screen_origin)
        elif legacy_text:
            raise ValueError("legacy_text is not accepted in vision-only mode")
        candidates: list[tuple[str, VisionDetection]] = []
        if self.icons is not None:
            candidates.extend(("icon", d) for d in _call(self.icons, frame, "icon"))
        if self.ocr is not None:
            candidates.extend(("ocr", d) for d in _call(self.ocr, frame, "ocr"))
        if self.allow_legacy_text:
            candidates.extend(("ocr", d) for d in text_captions)
        if timings_ms:
            for key, value in timings_ms.items():
                if key not in {"icon", "ocr"} or isinstance(value, bool) \
                        or not isinstance(value, (int, float)) or not 0 <= value <= 600000:
                    raise ValueError("engine timing must be icon/ocr in [0,600000]ms")
        retained = [(source, d) for source, d in candidates
                    if d.bounds[2] > d.bounds[0] and d.bounds[3] > d.bounds[1]
                    and d.bounds[0] >= 0 and d.bounds[1] >= 0
                    and d.bounds[2] < width and d.bounds[3] < height]
        retained.sort(key=lambda item: (item[1].bounds, item[1].text, item[1].label,
                                       -(item[1].confidence or -1), item[0]))
        fused: list[tuple[str, VisionDetection]] = []
        for source, detection in retained:
            # One-pass IoU is a heuristic, not a claim of semantic equivalence.
            # A nested text/icon pair without 0.5 IoU remains separate, even if
            # it generates more candidates than an ideal detector would.
            if any(source != old_source and _iou(detection.bounds, old.bounds) >= 0.5
                   for old_source, old in fused):
                continue
            fused.append((source, detection))
        elements = tuple(VisionElement(
            id=f"e{index}", bounds=detection.bounds, sources=(source,),
            text=detection.text, label=detection.label, confidence=detection.confidence)
            for index, (source, detection) in enumerate(fused, 1))
        return ScreenParse(frame_sha256, width, height, elements, len(candidates),
                           len(candidates) - len(elements), dict(timings_ms or {}))


@dataclass(frozen=True, slots=True)
class SoMPolicy:
    maximum_elements: int = 200
    maximum_shown: int = 50
    separator_probability: float = 0.10
    seed: int = 14790
    separator_line: str = "-" * 40


def render_prompt(elements: Sequence[VisionElement], policy: SoMPolicy) -> str:
    lines: list[str] = []
    rng = random.Random(policy.seed)
    for element in elements[:policy.maximum_shown]:
        if lines and rng.random() < policy.separator_probability:
            lines.append(policy.separator_line)
        label = element.text or element.label
        if any(ord(c) < 32 for c in label):
            raise ValueError("control characters in candidate labels require adapter escaping")
        # Coordinates, not points, are intentional: this prompt cannot satisfy
        # a point-only parse. Do not replace it with ``point=(x,y)``.
        lines.append(f"{element.id}{' ' + repr(label) if label else ''} "
                     f"bounds={element.bounds}")
    return "\n".join(lines)


class SetOfMarks:
    """Pair a deterministic, bounded numeric prompt with lossless tagged pixels."""

    def __init__(self, image_plug: VisionRenderer, *, policy: SoMPolicy | None = None):
        self.image_plug, self.policy = image_plug, policy or SoMPolicy()
        if self.image_plug is None:
            raise ValueError("set-of-marks requires an explicit image-renderer plug")

    def render(self, parsed: ScreenParse, frame: bytes, *,
               hash_fn: Callable[[bytes], str]) -> MarkedFrame:
        import hashlib
        if parsed.frame_sha256 != hashlib.sha256(frame).hexdigest():
            raise ValueError("set-of-marks input must match the parsed source-frame digest")
        if self.policy.maximum_elements < 1 or self.policy.maximum_shown < 1:
            raise ValueError("set-of-marks limits must be positive")
        elements = parsed.elements[:min(self.policy.maximum_elements, self.policy.maximum_shown)]
        marked = self.image_plug.mark(frame, elements)
        if not isinstance(marked, bytes) or marked[:8] != b"\x89PNG\r\n\x1a\n":
            raise ValueError("set-of-marks renderer must return a lossless PNG")
        from .adaptive_zoom import image_size
        if image_size(marked) != (parsed.width, parsed.height):
            raise ValueError("set-of-marks must preserve capture dimensions")
        marked_sha256 = hashlib.sha256(marked).hexdigest()
        if hash_fn(marked) != marked_sha256:
            raise ValueError("set-of-marks image digest binding failed")
        prompt = ("## Set-of-marks (unverified candidates; not proof of a correct target)\n"
                  "IDs and rectangles refer only to this marked image. Coordinates "
                  "are inclusive (left,top,right,bottom) screen pixels; the grammar "
                  "still resolves trusted model actions as usual.\n"
                  + render_prompt(elements, self.policy))
        return MarkedFrame(parsed.frame_sha256, marked, marked_sha256, prompt,
                           elements, parsed.width, parsed.height)


class PillowVisionRenderer:
    """Optional lossless renderer (requires 'savvy-icon'/'savvy-ocr' image host)."""

    def mark(self, frame: bytes, elements: Sequence[VisionElement]) -> bytes:
        import io
        from PIL import Image, ImageDraw
        image = Image.open(io.BytesIO(frame)).convert("RGB")
        draw = ImageDraw.Draw(image, "RGBA")
        for element in elements:
            left, top, right, bottom = element.bounds
            draw.rectangle((left, top, right, bottom), outline=(255, 30, 30, 255), width=2)
            label = element.id
            box = draw.textbbox((left, top), label)
            w, h = box[2] - box[0], box[3] - box[1]
            y = top - h - 6 if top >= h + 6 else top + 2
            draw.rectangle((left, y, left + w + 4, y + h + 4), fill=(255, 30, 30, 220))
            draw.text((left + 2, y + 2), label, fill=(255, 255, 255, 255))
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()
