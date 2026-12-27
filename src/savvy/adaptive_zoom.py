"""Adaptive two-pass zoom and click verification for native GUI grounding.

A single full-screen grounding pass loses small targets on high-resolution
screens.  A second pass on a zoomed crop centred on the first-pass point
recovers them: on ScreenSpot-Pro the zoom-4 crop-and-refine ladder lifted the
Savvy 4B grounder by +11 pp (SANC-210) and zero-shot 8B grounders by a
similar margin (SANC-337).  Running that second pass on every click is
wasteful on low-resolution screens and large targets, so the crop is
adaptive: it triggers only on

* a high-resolution screen (``width * height >= min_screen_pixels``),
* a small target element (bounds area ``<= max_element_pixels``), or
* a low-confidence / unparsed first pass.

On write, spend and destructive actions the candidate point is verified
before dispatch: a marker is drawn on the cropped target (or on the full
frame when no crop was triggered) and the model is asked a strict yes/no
question.  If the two passes disagree beyond ``agree_tolerance`` or the
verifier does not answer yes, the grounder fails closed and the caller asks
the user instead of clicking.

Core is stdlib-only: cropping and marker drawing are injected through
:class:`ImageOps`; :class:`PillowImageOps` is the optional Pillow
implementation (Pillow is imported lazily inside its methods, never at module
import).  The transport is the same ``complete(messages) -> str`` protocol the
native loop uses, so tests run offline with a scripted transport.
"""
from __future__ import annotations

import base64
import math
import re
from dataclasses import dataclass
from typing import Protocol

from .grounding_prompts import build_prompt, parse_native_point

DEFAULT_ZOOM = 4.0
DEFAULT_MAX_PIXELS = 4_194_304
DEFAULT_MIN_SCREEN_PIXELS = 2_073_600  # 1920 x 1080
DEFAULT_MAX_ELEMENT_PIXELS = 4_096  # 64 x 64
DEFAULT_LOW_CONFIDENCE = 0.6
DEFAULT_AGREE_TOLERANCE = 0.05  # normalized inf-norm; SANC-210 fail-closed gate
DEFAULT_MARKER_RADIUS = 0.018  # fraction of the longer image side
VERIFY_RISKS = ("write", "spend", "destructive")
_ROUND_FACTOR = 32

VERIFY_QUESTION = (
    "The red marker in this image marks a proposed click target. "
    "Is the marker on the {instruction}? Answer with only yes or no."
)

_YES_RE = re.compile(r"^(?:yes|y)(?:$|[\s.,!;:])", re.IGNORECASE)
_NO_RE = re.compile(r"^(?:no|n)(?:$|[\s.,!;:])", re.IGNORECASE)


def round_to(x: float, factor: int = _ROUND_FACTOR) -> int:
    return int(round(x / factor)) * factor


def crop_window(px: float, py: float, zoom: float, width: int, height: int) -> tuple[int, int, int, int]:
    """Source-pixel crop box ``(x0, y0, x1, y1)`` around a normalized point.

    Same documented rule as the measured two-pass ladder: the window is
    ``round_to(W / zoom, 32)`` by ``round_to(H / zoom, 32)`` source pixels,
    clamped to the image, and shifted (never shrunk) to stay inside it.
    """
    if width <= 0 or height <= 0:
        raise ValueError("frame dimensions must be positive")
    if zoom < 1.0:
        raise ValueError("zoom must be >= 1.0")
    cw = max(_ROUND_FACTOR, round_to(width / zoom))
    ch = max(_ROUND_FACTOR, round_to(height / zoom))
    cw = min(cw, width)
    ch = min(ch, height)
    x0 = int(round(px * width - cw / 2))
    y0 = int(round(py * height - ch / 2))
    x0 = max(0, min(width - cw, x0))
    y0 = max(0, min(height - ch, y0))
    return (x0, y0, x0 + cw, y0 + ch)


def map_crop_to_full(point_crop: tuple[float, float], crop_box: tuple[int, int, int, int],
                     width: int, height: int) -> tuple[float, float]:
    """Map a normalized point in the crop frame back to full-screen normalized."""
    x0, y0, x1, y1 = crop_box
    fx = (x0 + float(point_crop[0]) * (x1 - x0)) / float(width)
    fy = (y0 + float(point_crop[1]) * (y1 - y0)) / float(height)
    return (fx, fy)


def map_full_to_crop(point_full: tuple[float, float], crop_box: tuple[int, int, int, int],
                     width: int, height: int) -> tuple[float, float]:
    """Map a full-screen normalized point into the crop frame (clamped to 0..1)."""
    x0, y0, x1, y1 = crop_box
    cx = (float(point_full[0]) * width - x0) / float(max(1, x1 - x0))
    cy = (float(point_full[1]) * height - y0) / float(max(1, y1 - y0))
    return (max(0.0, min(1.0, cx)), max(0.0, min(1.0, cy)))


def inf_norm(a: tuple[float, float], b: tuple[float, float]) -> float:
    return max(abs(float(a[0]) - float(b[0])), abs(float(a[1]) - float(b[1])))


def parse_yes_no(raw: str) -> bool | None:
    """Strict yes/no parser: ``True`` for yes, ``False`` for no, ``None`` otherwise."""
    if not isinstance(raw, str):
        return None
    text = raw.strip().strip("`*_\"' ").strip()
    if not text:
        return None
    if _YES_RE.match(text):
        return True
    if _NO_RE.match(text):
        return False
    return None


def image_size(data: bytes) -> tuple[int, int]:
    """Return ``(width, height)`` from PNG or JPEG bytes without third-party code."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError("empty image bytes")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        if len(data) < 24 or data[12:16] != b"IHDR":
            raise ValueError("PNG without IHDR")
        w = int.from_bytes(data[16:20], "big")
        h = int.from_bytes(data[20:24], "big")
        if w <= 0 or h <= 0:
            raise ValueError(f"bad PNG dimensions {w}x{h}")
        return (w, h)
    if data.startswith(b"\xff\xd8"):
        i = 2
        n = len(data)
        while i + 1 < n:
            if data[i] != 0xFF:
                i += 1
                continue
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                continue
            if i + 2 > n:
                break
            seg_len = int.from_bytes(data[i:i + 2], "big")
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                          0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if i + 7 > n:
                    break
                h = int.from_bytes(data[i + 3:i + 5], "big")
                w = int.from_bytes(data[i + 5:i + 7], "big")
                if w > 0 and h > 0:
                    return (w, h)
                break
            i += 2 + seg_len
        raise ValueError("JPEG without SOF dimensions")
    raise ValueError("unsupported image format (need PNG or JPEG)")


def _data_url(image_bytes: bytes) -> str:
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif image_bytes.startswith(b"\xff\xd8"):
        mime = "image/jpeg"
    else:
        raise ValueError("unsupported image format (need PNG or JPEG)")
    return f"data:{mime};base64," + base64.b64encode(image_bytes).decode("ascii")


@dataclass(frozen=True)
class ZoomPolicy:
    """When to zoom, how far, and which actions need the click verifier."""

    enabled: bool = True
    zoom: float = DEFAULT_ZOOM
    max_pixels: int = DEFAULT_MAX_PIXELS
    min_screen_pixels: int = DEFAULT_MIN_SCREEN_PIXELS
    max_element_pixels: int = DEFAULT_MAX_ELEMENT_PIXELS
    low_confidence: float = DEFAULT_LOW_CONFIDENCE
    agree_tolerance: float = DEFAULT_AGREE_TOLERANCE
    verify_risks: tuple[str, ...] = VERIFY_RISKS
    marker_radius: float = DEFAULT_MARKER_RADIUS

    def __post_init__(self) -> None:
        if self.zoom < 1.0:
            raise ValueError("zoom must be >= 1.0")
        if self.max_pixels < _ROUND_FACTOR * _ROUND_FACTOR:
            raise ValueError("max_pixels is too small")
        if not 0.0 <= self.agree_tolerance <= 1.0:
            raise ValueError("agree_tolerance must be in [0, 1]")
        if not 0.0 < self.marker_radius <= 0.5:
            raise ValueError("marker_radius must be in (0, 0.5]")


@dataclass(frozen=True)
class ZoomTrigger:
    """Whether the zoom crop should run, and why."""

    triggered: bool
    reasons: tuple[str, ...] = ()

    @property
    def reason(self) -> str:
        return "; ".join(self.reasons) if self.reasons else "no zoom trigger"


def zoom_trigger(width: int, height: int, *,
                 element_bounds: tuple[int, int, int, int] | None = None,
                 confidence: float | None = None,
                 parse_ok: bool = True,
                 policy: ZoomPolicy | None = None) -> ZoomTrigger:
    """Decide whether the second (zoomed) pass should run.

    Triggers on a high-resolution screen, a small target element, a
    low-confidence first pass, or an unparsed first pass.  A disabled policy
    never triggers.
    """
    policy = policy if policy is not None else ZoomPolicy()
    if not policy.enabled:
        return ZoomTrigger(False, ("zoom disabled",))
    reasons: list[str] = []
    if not parse_ok:
        reasons.append("first pass unparsed")
    if int(width) * int(height) >= policy.min_screen_pixels:
        reasons.append(f"high-resolution screen {int(width)}x{int(height)}")
    if element_bounds is not None:
        try:
            ew, eh = int(element_bounds[2]), int(element_bounds[3])
        except (TypeError, ValueError, IndexError):
            ew = eh = 0
        if ew > 0 and eh > 0 and ew * eh <= policy.max_element_pixels:
            reasons.append(f"small target element {ew}x{eh}")
    if confidence is not None and float(confidence) < policy.low_confidence:
        reasons.append(
            f"low first-pass confidence {float(confidence):.2f} < {policy.low_confidence:.2f}")
    return ZoomTrigger(bool(reasons), tuple(reasons))


@dataclass
class ZoomOutcome:
    """Result of one adaptive two-pass grounding call."""

    point_norm: tuple[float, float] | None
    source: str  # "pass1" | "pass2" | "none"
    triggered: bool = False
    trigger_reason: str = ""
    pass1_point: tuple[float, float] | None = None
    pass2_point: tuple[float, float] | None = None
    crop_box: tuple[int, int, int, int] | None = None
    agreement: float | None = None
    agreed: bool | None = None
    verified: bool | None = None
    verifier_raw: str = ""
    fail_closed: bool = False
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "point_norm": list(self.point_norm) if self.point_norm is not None else None,
            "source": self.source,
            "triggered": self.triggered,
            "trigger_reason": self.trigger_reason,
            "pass1_point": list(self.pass1_point) if self.pass1_point is not None else None,
            "pass2_point": list(self.pass2_point) if self.pass2_point is not None else None,
            "crop_box": list(self.crop_box) if self.crop_box is not None else None,
            "agreement": self.agreement,
            "agreed": self.agreed,
            "verified": self.verified,
            "fail_closed": self.fail_closed,
            "reason": self.reason,
        }


class ImageOps(Protocol):
    """Image operations the zoom grounder needs (injected; core stays stdlib)."""

    def size(self, image_bytes: bytes) -> tuple[int, int]: ...

    def crop(self, image_bytes: bytes, box: tuple[int, int, int, int],
             max_pixels: int) -> bytes: ...

    def mark(self, image_bytes: bytes, point_norm: tuple[float, float],
             radius: float) -> bytes: ...


class PillowImageOps:
    """Pillow implementation of :class:`ImageOps` (Pillow imported lazily)."""

    def size(self, image_bytes: bytes) -> tuple[int, int]:
        return image_size(image_bytes)

    def crop(self, image_bytes: bytes, box: tuple[int, int, int, int],
             max_pixels: int) -> bytes:
        import io

        from PIL import Image

        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        crop = img.crop(tuple(box))
        cw, ch = crop.size
        if cw * ch < max_pixels:
            scale = math.sqrt(max_pixels / float(cw * ch))
            tw = max(_ROUND_FACTOR, round_to(cw * scale))
            th = max(_ROUND_FACTOR, round_to(ch * scale))
            while tw * th > max_pixels:
                if tw >= th:
                    tw -= _ROUND_FACTOR
                else:
                    th -= _ROUND_FACTOR
            crop = crop.resize((tw, th), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        crop.save(buf, format="PNG")
        return buf.getvalue()

    def mark(self, image_bytes: bytes, point_norm: tuple[float, float],
             radius: float) -> bytes:
        import io

        from PIL import Image, ImageDraw

        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        w, h = img.size
        cx, cy = float(point_norm[0]) * w, float(point_norm[1]) * h
        r = max(8, int(round(radius * max(w, h))))
        arm = max(14, int(round(radius * 2.0 * max(w, h))))
        lw = max(2, int(round(radius * 0.22 * max(w, h))))
        draw = ImageDraw.Draw(img)
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(255, 0, 0), width=lw)
        draw.line([cx - arm, cy, cx + arm, cy], fill=(255, 0, 0), width=lw)
        draw.line([cx, cy - arm, cx, cy + arm], fill=(255, 0, 0), width=lw)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()


class ZoomTransport(Protocol):
    """Chat-completions transport: messages in, one reply string out."""

    def complete(self, messages: list[dict]) -> str: ...  # pragma: no cover - protocol


def _image_messages(image_bytes: bytes, prompt_text: str) -> list[dict]:
    return [{
        "role": "user",
        "content": [
            {"type": "image_url", "image_url": {"url": _data_url(image_bytes)}},
            {"type": "text", "text": prompt_text},
        ],
    }]


class AdaptiveZoomGrounder:
    """Two-pass zoom grounder with an adaptive trigger and a click verifier.

    ``ground`` takes the first-pass point (already parsed by the loop) or asks
    the model itself when no first pass is supplied.  It returns a
    :class:`ZoomOutcome`; ``fail_closed`` is true when a write/spend/destructive
    action must not be dispatched and the caller should ask the user.
    """

    def __init__(self, transport: ZoomTransport, *, model_id: str,
                 policy: ZoomPolicy | None = None,
                 image_ops: ImageOps | None = None,
                 prompt_mode: str = "native",
                 max_new_tokens: int = 512,
                 temperature: float = 0.0) -> None:
        self.transport = transport
        self.model_id = model_id
        self.policy = policy if policy is not None else ZoomPolicy()
        self.image_ops = image_ops if image_ops is not None else PillowImageOps()
        self.prompt_mode = prompt_mode
        self.max_new_tokens = int(max_new_tokens)
        self.temperature = float(temperature)
        self.calls = 0

    def _ask(self, image_bytes: bytes, prompt_text: str) -> str:
        self.calls += 1
        raw = self.transport.complete(_image_messages(image_bytes, prompt_text))
        return raw if isinstance(raw, str) else ""

    def _parse(self, raw: str, width: int, height: int) -> tuple[float, float] | None:
        return parse_native_point(self.model_id, raw, image_width=width, image_height=height)

    def ground(self, instruction: str, frame: bytes | None, width: int, height: int, *,
               element_bounds: tuple[int, int, int, int] | None = None,
               confidence: float | None = None,
               risk: str = "read",
               pass1_point: tuple[float, float] | None = None,
               pass1_raw: str | None = None) -> ZoomOutcome:
        """Run pass 1 (unless supplied), the adaptive zoom crop, and the verifier."""
        if not isinstance(instruction, str) or not instruction.strip():
            raise ValueError("instruction must be a non-empty string")
        if width <= 0 or height <= 0:
            raise ValueError("frame dimensions must be positive")
        policy = self.policy
        risk_value = str(getattr(risk, "value", risk) or "read").strip().lower()
        risky = risk_value in policy.verify_risks

        p1 = pass1_point
        if p1 is None and pass1_raw is not None:
            p1 = self._parse(pass1_raw, width, height)
        if not policy.enabled:
            return ZoomOutcome(
                point_norm=p1, source="pass1" if p1 is not None else "none",
                triggered=False, trigger_reason="zoom disabled",
                pass1_point=p1, reason="zoom disabled")
        if p1 is None and pass1_raw is None and frame is not None:
            try:
                raw1 = self._ask(
                    frame, build_prompt(self.model_id, instruction, self.prompt_mode))
                p1 = self._parse(raw1, width, height)
            except Exception as exc:  # transport failure -> no first-pass point
                p1 = None
                reason = f"pass 1 failed: {type(exc).__name__}"[:200]

        trigger = zoom_trigger(width, height, element_bounds=element_bounds,
                               confidence=confidence, parse_ok=p1 is not None,
                               policy=policy)
        can_crop = trigger.triggered and frame is not None and policy.enabled
        if trigger.triggered and frame is None:
            trigger = ZoomTrigger(False, trigger.reasons + ("no frame to crop",))

        p2: tuple[float, float] | None = None
        crop_box: tuple[int, int, int, int] | None = None
        crop_bytes: bytes | None = None
        agreement: float | None = None
        agreed: bool | None = None
        reason = trigger.reason

        if can_crop and frame is not None:
            try:
                if p1 is not None:
                    crop_box = crop_window(p1[0], p1[1], policy.zoom, width, height)
                else:
                    crop_box = (0, 0, width, height)
                crop_bytes = self.image_ops.crop(frame, crop_box, policy.max_pixels)
                cw, ch = self.image_ops.size(crop_bytes)
                raw2 = self._ask(
                    crop_bytes, build_prompt(self.model_id, instruction, self.prompt_mode))
                p2_crop = self._parse(raw2, cw, ch)
                if p2_crop is not None:
                    p2 = map_crop_to_full(p2_crop, crop_box, width, height)
                if p1 is not None and p2 is not None:
                    agreement = round(inf_norm(p1, p2), 6)
                    agreed = agreement <= policy.agree_tolerance
            except Exception as exc:  # crop/ask failure -> fall back to pass 1
                crop_bytes = None
                crop_box = None
                p2 = None
                agreement = None
                agreed = None
                reason = f"zoom crop failed: {type(exc).__name__}: {exc}"[:200]

        if risky:
            if p1 is not None and p2 is not None and agreed is False:
                return ZoomOutcome(
                    point_norm=None, source="none", triggered=can_crop,
                    trigger_reason=trigger.reason, pass1_point=p1, pass2_point=p2,
                    crop_box=crop_box, agreement=agreement, agreed=False,
                    verified=None, fail_closed=True,
                    reason=(f"pass 1 and pass 2 disagree by {agreement:.3f} "
                            f"> {policy.agree_tolerance:.2f}; ask the user"))
            candidate = p2 if p2 is not None else p1
            source = "pass2" if p2 is not None else ("pass1" if p1 is not None else "none")
            if candidate is None:
                return ZoomOutcome(
                    point_norm=None, source="none", triggered=can_crop,
                    trigger_reason=trigger.reason, pass1_point=p1, pass2_point=p2,
                    crop_box=crop_box, agreement=agreement, agreed=agreed,
                    verified=None, fail_closed=True,
                    reason="no candidate point to verify; ask the user")
            try:
                if crop_bytes is not None and crop_box is not None:
                    verify_image = self.image_ops.mark(
                        crop_bytes, map_full_to_crop(candidate, crop_box, width, height),
                        policy.marker_radius)
                elif frame is not None:
                    verify_image = self.image_ops.mark(frame, candidate, policy.marker_radius)
                else:
                    verify_image = None
            except Exception as exc:
                return ZoomOutcome(
                    point_norm=None, source="none", triggered=can_crop,
                    trigger_reason=trigger.reason, pass1_point=p1, pass2_point=p2,
                    crop_box=crop_box, agreement=agreement, agreed=agreed,
                    verified=None, fail_closed=True,
                    reason=(f"click verifier image unavailable ({type(exc).__name__}); "
                            "ask the user"))
            if verify_image is None:
                return ZoomOutcome(
                    point_norm=None, source="none", triggered=can_crop,
                    trigger_reason=trigger.reason, pass1_point=p1, pass2_point=p2,
                    crop_box=crop_box, agreement=agreement, agreed=agreed,
                    verified=None, fail_closed=True,
                    reason="no image to verify the click target; ask the user")
            try:
                raw_v = self._ask(
                    verify_image, VERIFY_QUESTION.format(instruction=instruction))
            except Exception as exc:
                return ZoomOutcome(
                    point_norm=None, source="none", triggered=can_crop,
                    trigger_reason=trigger.reason, pass1_point=p1, pass2_point=p2,
                    crop_box=crop_box, agreement=agreement, agreed=agreed,
                    verified=None, fail_closed=True,
                    reason=(f"click verifier transport error ({type(exc).__name__}); "
                            "ask the user"))
            verified = parse_yes_no(raw_v)
            if verified is True:
                return ZoomOutcome(
                    point_norm=candidate, source=source, triggered=can_crop,
                    trigger_reason=trigger.reason, pass1_point=p1, pass2_point=p2,
                    crop_box=crop_box, agreement=agreement, agreed=agreed,
                    verified=True, verifier_raw=raw_v[:200], fail_closed=False,
                    reason=f"click verified yes ({source})")
            why = "answered no" if verified is False else "reply unparseable"
            return ZoomOutcome(
                point_norm=None, source="none", triggered=can_crop,
                trigger_reason=trigger.reason, pass1_point=p1, pass2_point=p2,
                crop_box=crop_box, agreement=agreement, agreed=agreed,
                verified=verified, verifier_raw=raw_v[:200], fail_closed=True,
                reason=f"click verifier {why}; ask the user")

        if p2 is not None:
            return ZoomOutcome(
                point_norm=p2, source="pass2", triggered=can_crop,
                trigger_reason=trigger.reason, pass1_point=p1, pass2_point=p2,
                crop_box=crop_box, agreement=agreement, agreed=agreed,
                verified=None, fail_closed=False,
                reason=f"zoom pass accepted ({trigger.reason})")
        if p1 is not None:
            return ZoomOutcome(
                point_norm=p1, source="pass1", triggered=can_crop,
                trigger_reason=trigger.reason, pass1_point=p1, pass2_point=None,
                crop_box=crop_box, agreement=agreement, agreed=agreed,
                verified=None, fail_closed=False,
                reason=("pass 2 unparsed; kept pass 1" if can_crop else reason))
        return ZoomOutcome(
            point_norm=None, source="none", triggered=can_crop,
            trigger_reason=trigger.reason, pass1_point=None, pass2_point=None,
            crop_box=crop_box, agreement=None, agreed=None,
            verified=None, fail_closed=False,
            reason="no point from either pass")
