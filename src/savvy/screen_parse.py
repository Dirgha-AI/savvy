"""Vision-only screen parsing: OCR text, icon detection and set-of-marks.

Everything here works on pixels, with no DOM or accessibility tree:

- ``parse_ocr_tsv`` turns Tesseract TSV output into text elements (confidence
  filtered, empty words dropped).
- ``detect_icons`` finds icon-like boxes on a gray frame: edge pixels are
  labelled into 8-connected components and components whose box passes the
  size, aspect and edge-count bounds become icon candidates.
- ``render_set_of_marks`` draws numbered boxes over the frame and returns a
  gray PNG plus a legend, so a VLM can be asked to click a mark number.
- ``ScreenParser`` composes all three; the live path captures through
  ``drivers.screen`` and runs Tesseract over a temp PNG, gated behind
  ``SAVVY_LIVE=1`` unless the caller is behind ``--live``.

Fail closed: a failed capture or bad frame raises ``ScreenParseError``; a
missing or failing OCR binary degrades to icons only and is reported in
``ocr_error``.
"""
from __future__ import annotations

import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from collections.abc import Mapping
from dataclasses import dataclass

LIVE_ENV = "SAVVY_LIVE"
DEFAULT_MIN_SIDE = 12
DEFAULT_MAX_SIDE = 160
DEFAULT_OCR_CONFIDENCE = 40.0
_DIGITS = {
    "0": ("111", "101", "101", "101", "111"),
    "1": ("010", "110", "010", "010", "111"),
    "2": ("111", "001", "111", "100", "111"),
    "3": ("111", "001", "111", "001", "111"),
    "4": ("101", "101", "111", "001", "001"),
    "5": ("111", "100", "111", "001", "111"),
    "6": ("111", "100", "111", "101", "111"),
    "7": ("111", "001", "001", "010", "010"),
    "8": ("111", "101", "111", "101", "111"),
    "9": ("111", "101", "111", "001", "111"),
}


class ScreenParseError(RuntimeError):
    """A screen parsing step failed; the parser refuses to guess."""


@dataclass(frozen=True)
class Box:
    """Axis-aligned pixel box."""

    x: int
    y: int
    w: int
    h: int

    @property
    def center(self) -> tuple[int, int]:
        return self.x + self.w // 2, self.y + self.h // 2

    def to_list(self) -> list[int]:
        return [self.x, self.y, self.w, self.h]


@dataclass(frozen=True)
class ParsedElement:
    """One perceived element: OCR text or an icon candidate."""

    source: str
    role: str
    name: str
    bounds: tuple[int, int, int, int]
    confidence: float = 1.0

    def to_dict(self) -> dict:
        return {"source": self.source, "role": self.role, "name": self.name,
                "bounds": list(self.bounds), "confidence": round(self.confidence, 3)}


def live_enabled(env: Mapping[str, str] | None = None) -> bool:
    environ = os.environ if env is None else env
    return str(environ.get(LIVE_ENV, "")).strip() == "1"


def edge_mask(frame: bytes, width: int, height: int, delta: int = 24) -> bytearray:
    """Per-pixel ink mask: right/down neighbour differs by more than ``delta``."""
    if len(frame) != width * height:
        raise ScreenParseError(
            f"expected {width * height} gray bytes, got {len(frame)}")
    mask = bytearray(width * height)
    for y in range(height):
        row = y * width
        for x in range(width):
            value = frame[row + x]
            ink = False
            if x + 1 < width and abs(frame[row + x + 1] - value) > delta:
                ink = True
            if not ink and y + 1 < height and abs(frame[row + width + x] - value) > delta:
                ink = True
            if ink:
                mask[row + x] = 1
    return mask


def detect_icons(frame: bytes, width: int, height: int, *, delta: int = 24,
                 min_side: int = DEFAULT_MIN_SIDE, max_side: int = DEFAULT_MAX_SIDE,
                 min_edges: int = 4, max_components: int = 96) -> list[Box]:
    """Find icon-like boxes from 8-connected edge components on a gray frame."""
    if max_components <= 0:
        return []
    mask = edge_mask(frame, width, height, delta)
    seen = bytearray(width * height)
    boxes: list[Box] = []
    for start in range(width * height):
        if not mask[start] or seen[start]:
            continue
        stack = [start]
        seen[start] = 1
        min_x = max_x = start % width
        min_y = max_y = start // width
        edges = 0
        while stack:
            index = stack.pop()
            edges += 1
            x, y = index % width, index // width
            min_x, max_x = min(min_x, x), max(max_x, x)
            min_y, max_y = min(min_y, y), max(max_y, y)
            for dy in (-1, 0, 1):
                ny = y + dy
                if ny < 0 or ny >= height:
                    continue
                for dx in (-1, 0, 1):
                    nx = x + dx
                    if nx < 0 or nx >= width:
                        continue
                    neighbour = ny * width + nx
                    if mask[neighbour] and not seen[neighbour]:
                        seen[neighbour] = 1
                        stack.append(neighbour)
        box_w, box_h = max_x - min_x + 1, max_y - min_y + 1
        if box_w < min_side or box_h < min_side:
            continue
        if box_w > max_side or box_h > max_side:
            continue
        aspect = box_w / box_h
        if not 0.25 <= aspect <= 4.0 or edges < min_edges:
            continue
        boxes.append(Box(min_x, min_y, box_w, box_h))
        if len(boxes) >= max_components:
            break
    boxes.sort(key=lambda box: (box.y, box.x))
    return boxes


def parse_ocr_tsv(text: str, *, min_confidence: float = DEFAULT_OCR_CONFIDENCE
                  ) -> list[ParsedElement]:
    """Tesseract TSV rows -> text elements; ``min_confidence`` is on Tesseract's 0-100 scale."""
    out: list[ParsedElement] = []
    for line in str(text or "").splitlines():
        parts = line.split("\t")
        if len(parts) < 12 or parts[0].strip() == "level":
            continue
        try:
            left, top, width, height = (int(float(parts[i])) for i in range(6, 10))
            confidence = float(parts[10])
        except (ValueError, OverflowError):
            continue
        word = parts[11].strip()
        if not word or not math.isfinite(confidence) or confidence < min_confidence:
            continue
        if width <= 0 or height <= 0:
            continue
        out.append(ParsedElement(source="ocr", role="text", name=word,
                                 bounds=(left, top, width, height),
                                 confidence=min(100.0, max(0.0, confidence)) / 100.0))
    return out


def encode_png_gray(pixels: bytes, width: int, height: int) -> bytes:
    """Encode width*height gray bytes as a non-interlaced 8-bit PNG."""
    if len(pixels) != width * height:
        raise ScreenParseError(
            f"expected {width * height} gray bytes, got {len(pixels)}")
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        raw += pixels[y * width:(y + 1) * width]

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b""))


def legend(elements: list[ParsedElement]) -> list[dict]:
    """Numbered mark legend (1-based) matching ``render_set_of_marks``."""
    return [{"mark": index + 1, "source": el.source, "role": el.role,
             "name": el.name, "bounds": list(el.bounds)}
            for index, el in enumerate(elements)]


def render_set_of_marks(frame: bytes, width: int, height: int,
                        elements: list[ParsedElement]) -> bytes:
    """Overlay numbered boxes on a gray frame and return PNG bytes."""
    if len(frame) != width * height:
        raise ScreenParseError(
            f"expected {width * height} gray bytes, got {len(frame)}")
    canvas = bytearray(frame)

    def put(x: int, y: int) -> None:
        if 0 <= x < width and 0 <= y < height:
            canvas[y * width + x] = 255

    for index, element in enumerate(elements):
        x, y, w, h = element.bounds
        if w <= 0 or h <= 0 or x >= width or y >= height or x + w <= 0 or y + h <= 0:
            continue
        x1, y1 = min(width - 1, x + w - 1), min(height - 1, y + h - 1)
        for px in range(max(0, x), x1 + 1):
            put(px, max(0, y))
            put(px, y1)
        for py in range(max(0, y), y1 + 1):
            put(max(0, x), py)
            put(x1, py)
        label_x, label_y = max(0, x) + 1, max(0, y) + 1
        for digit in str(index + 1):
            glyph = _DIGITS[digit]
            for gy, row in enumerate(glyph):
                for gx, bit in enumerate(row):
                    if bit == "1":
                        put(label_x + gx, label_y + gy)
            label_x += 4
    return encode_png_gray(bytes(canvas), width, height)


def tesseract_tsv(png: bytes, *, binary: str = "tesseract", timeout: float = 30.0,
                  runner=None) -> str:
    """Run Tesseract over a PNG (temp file) and return its TSV text."""
    run = runner or _default_tesseract_runner
    with tempfile.TemporaryDirectory(prefix="savvy-ocr-") as tmp:
        path = os.path.join(tmp, "frame.png")
        try:
            with open(path, "wb") as handle:
                handle.write(png)
        except OSError as exc:
            raise ScreenParseError(f"cannot write the OCR frame: {exc}") from exc
        try:
            proc = run([binary, path, "stdout", "--psm", "11", "tsv"], timeout)
        except Exception as exc:
            raise ScreenParseError(f"tesseract did not run: {exc}") from exc
        returncode = getattr(proc, "returncode", 1)
        if returncode != 0:
            detail = str(getattr(proc, "stderr", "") or "").strip().splitlines()
            message = detail[-1][:200] if detail else f"exit {returncode}"
            raise ScreenParseError(f"tesseract failed: {message}")
        return str(getattr(proc, "stdout", "") or "")


def _default_tesseract_runner(argv: list[str], timeout: float):
    return subprocess.run(list(argv), capture_output=True, text=True,
                          timeout=timeout, shell=False, check=False)


class ScreenParser:
    """Compose live capture, OCR, icon detection and set-of-marks."""

    def __init__(self, *, require_live: bool = True,
                 env: Mapping[str, str] | None = None,
                 min_confidence: float = DEFAULT_OCR_CONFIDENCE,
                 capture=None, ocr=None, render=None, runner=None,
                 tesseract: str | None = None) -> None:
        self.require_live = bool(require_live)
        self.env = env
        self.min_confidence = float(min_confidence)
        self._capture = capture
        self._ocr = ocr
        self._render = render
        self._runner = runner
        self.tesseract = tesseract or shutil.which("tesseract") or ""

    def elements(self, frame: bytes, width: int, height: int, *,
                 ocr_tsv: str = "") -> list[ParsedElement]:
        """Pure parse: OCR words then icon candidates, reading order (y, x)."""
        parsed: list[ParsedElement] = []
        if ocr_tsv:
            parsed.extend(parse_ocr_tsv(ocr_tsv, min_confidence=self.min_confidence))
        for box in detect_icons(frame, width, height):
            parsed.append(ParsedElement(source="icon", role="icon",
                                        name=f"icon@{box.x},{box.y}",
                                        bounds=(box.x, box.y, box.w, box.h)))
        parsed.sort(key=lambda el: (el.bounds[1], el.bounds[0]))
        return parsed

    def parse_live(self, width: int = 960, height: int = 540) -> dict:
        """Capture the screen, OCR it when Tesseract is present, return marks."""
        if self.require_live and not live_enabled(self.env):
            raise ScreenParseError(f"live screen parsing requires {LIVE_ENV}=1")
        if width <= 0 or height <= 0:
            raise ScreenParseError(f"width and height must be positive, got {width}x{height}")
        capture = self._capture
        if capture is None:
            from .drivers import screen as screen_driver

            capture = lambda w, h: screen_driver.capture_with(  # noqa: E731
                w, h, gate=False)
        try:
            result = capture(width, height)
        except ScreenParseError:
            raise
        except Exception as exc:
            raise ScreenParseError(f"screen capture failed: {exc}") from exc
        frame = getattr(result, "frame", result)
        tool = getattr(result, "tool", "injected")
        if not isinstance(frame, (bytes, bytearray)) or len(frame) != width * height:
            raise ScreenParseError(
                f"capture did not return {width * height} gray bytes")
        frame_bytes = bytes(frame)
        ocr_tsv = ""
        ocr_used = False
        ocr_error = ""
        ocr_fn = self._ocr
        if ocr_fn is None and self.tesseract:
            png = self._render_fn()(frame_bytes, width, height, [])
            ocr_fn = lambda: tesseract_tsv(png, binary=self.tesseract,  # noqa: E731
                                           runner=self._runner)
        elif ocr_fn is None:
            ocr_error = "tesseract is not installed"
        if ocr_fn is not None:
            try:
                ocr_tsv = str(ocr_fn() or "")
                ocr_used = bool(ocr_tsv.strip())
            except Exception as exc:
                ocr_error = str(exc)
        parsed = self.elements(frame_bytes, width, height, ocr_tsv=ocr_tsv)
        marks_png = self._render_fn()(frame_bytes, width, height, parsed)
        return {"width": width, "height": height, "capture": tool,
                "elements": parsed, "legend": legend(parsed),
                "ocr_used": ocr_used, "ocr_error": ocr_error,
                "marks_png": marks_png}

    def _render_fn(self):
        return self._render or render_set_of_marks


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(
        prog="savvy parse-screen",
        description="Vision-only screen parsing: OCR, icon detection, set-of-marks.")
    parser.add_argument("--live", action="store_true",
                        help="capture and parse the real screen (default: dry run)")
    parser.add_argument("--width", type=int, default=960)
    parser.add_argument("--height", type=int, default=540)
    parser.add_argument("--out", help="write the set-of-marks PNG here")
    parser.add_argument("--json", action="store_true", help="print JSON")
    args = parser.parse_args(argv)

    if not args.live:
        has_ocr = bool(shutil.which("tesseract"))
        summary = {"dry_run": True, "pipeline": ["capture", "ocr", "icons",
                                                 "set-of-marks"],
                   "ocr": "tesseract" if has_ocr else "unavailable"}
        if args.json:
            print(json.dumps(summary, sort_keys=True))
        else:
            print("parse-screen: dry run (pass --live to parse the screen)")
            print(f"  OCR: {'tesseract' if has_ocr else 'tesseract missing (icons only)'}")
        return 0

    try:
        result = ScreenParser(require_live=False).parse_live(args.width, args.height)
    except ScreenParseError as exc:
        print(f"parse-screen failed: {exc}", file=sys.stderr)
        return 1
    if args.out:
        try:
            with open(args.out, "wb") as handle:
                handle.write(result["marks_png"])
        except OSError as exc:
            print(f"parse-screen failed: cannot write {args.out}: {exc}", file=sys.stderr)
            return 1
    summary = {"width": result["width"], "height": result["height"],
               "capture": result["capture"], "ocr_used": result["ocr_used"],
               "ocr_error": result["ocr_error"], "count": len(result["elements"]),
               "elements": [el.to_dict() for el in result["elements"]],
               "legend": result["legend"],
               "marks_png_bytes": len(result["marks_png"])}
    if args.json:
        print(json.dumps(summary, sort_keys=True))
    else:
        print(f"parse-screen: {summary['count']} elements "
              f"(OCR {'used' if summary['ocr_used'] else 'unused'})")
        for item in summary["legend"][:20]:
            print(f"  [{item['mark']}] {item['source']} {item['role']} "
                  f"{item['name']!r} {item['bounds']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
