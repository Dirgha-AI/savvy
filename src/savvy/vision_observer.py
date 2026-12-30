"""Opt-in adapter from screenshot-only plugs to ``NativeLoop`` observations.

Construction is explicit: ``VisionObserver(base_observer, icons=..., ocr=...,
image_plug=...)``. Neither ``savvy ... --model-url`` nor any other model-server
flag creates an OCR/icon model. A failed plug raises to the loop's existing
``observe_failed`` path; raw-frame-only acting is not a silent fallback.

The source frame's ordinary fresh-observation hash governs staleness. ``MarkedFrame``
carries the separately hashed derivative shown to the configured model
endpoint over the already configured image channel. Nothing new is dispatched,
saved to disk, or approved. The adapter does not bundle an image/OCR runtime.
"""
from __future__ import annotations

import hashlib

from .locate import Element
from .observe import Observation
from .vision import OCRReader, IconDetector, ScreenParser, SetOfMarks, VisionRenderer


class VisionObserver:
    """One-shot vision-only observer for the governed ``NativeLoop``.

    ``base`` can be a conventional ``NativeLoop`` observer returning
    :class:`Observation` or a ``ScreenDriver`` with ``capture()``. The latter
    and any PNG/JPEG observation must have accurate logical-box dimensions.
    Pixel/DPI conversion or a crop requires an adapter that maps both its
    image coordinates and its action coordinates. A detection that names
    logical-screen offsets should be parsed with that same origin explicitly.

    This is a new explicit wrapper, NOT auto-enablement in the default observer.
    The base element table is excluded by default. ``include_base_elements=True``
    intentionally permits non-vision elements, but model behavior then is not
    called vision-only. IDs are frame-local hints, not authorization or stable
    element identities; trusted model coordinates still pass the normal gate.
    """

    def __init__(self, base, *, icons: IconDetector | None = None,
                 ocr: OCRReader | None = None, image_plug: VisionRenderer,
                 allow_legacy_text: bool = False, include_base_elements: bool = False) -> None:
        observe = getattr(base, "observe", None)
        capture = getattr(base, "capture", None)
        if not callable(observe) and not callable(capture):
            raise TypeError("base must implement observe() or capture()")
        self.base = base
        self.parser = ScreenParser(icons=icons, ocr=ocr, allow_legacy_text=allow_legacy_text)
        self.som = SetOfMarks(image_plug)
        self.include_base_elements = bool(include_base_elements)

    def observe(self) -> Observation:
        from .adaptive_zoom import image_size
        if callable(getattr(self.base, "observe", None)):
            raw = self.base.observe()
            if not isinstance(raw, Observation):
                raise TypeError("vision observer base must return Observation")
            frame = raw.frame
            width, height = raw.width, raw.height
            original_elements = list(raw.elements) if self.include_base_elements else []
        else:
            original_elements = []
            captured = self.base.capture()
            frame = getattr(captured, "frame", None)
            width = int(getattr(captured, "width", 0))
            height = int(getattr(captured, "height", 0))
            raw = Observation(frame=frame, width=width, height=height,
                              changed=[], elements=[])
        if not isinstance(frame, bytes):
            raise ValueError("vision parsing requires a real captured frame")
        if (width, height) != image_size(frame):
            raise ValueError(
                "vision box coordinates must match the capture image; convert screenshot "
                "pixels and action coordinates in a DPI-aware adapter (not a silent scale)")
        parsed = self.parser.parse(frame, width, height, frame_sha256=hashlib.sha256(frame).hexdigest())
        # One generation per source frame; the derived hash binds the prompt,
        # annotated pixels and their element IDs together.
        marked = self.som.render(parsed, frame, hash_fn=lambda data: hashlib.sha256(data).hexdigest())
        visual_elements = [
            Element(ref=index, source="vision-" + element.sources[0],
                    role="text" if element.text else "icon",
                    name=element.text or element.label or element.id,
                    bounds=element.xywh, enabled=True,
                    # Detector confidence is metadata, not action correctness.
                    score=element.confidence or 0.0,
                    stable_id=marked.source_frame_sha256 + ":" + element.id)
            for index, element in enumerate(marked.elements, 1)
        ]
        return Observation(frame=frame, width=width, height=height,
                           changed=list(raw.changed), elements=original_elements + visual_elements,
                           frame_sha256=marked.source_frame_sha256, vision=marked,
                           error=getattr(raw, "error", None),
                           window=getattr(raw, "window", None), seq=getattr(raw, "seq", 0),
                           captured_at_ms=getattr(raw, "captured_at_ms", 0),
                           excluded=getattr(raw, "excluded", ()),
                           excluded_windows=getattr(raw, "excluded_windows", ()),
                           judge=getattr(raw, "judge", None))
