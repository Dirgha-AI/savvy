"""Cross-platform live screen capture driver, gated behind ``SAVVY_LIVE=1``.

Windows delegates to the PowerShell BGRA driver in ``screen_win.py``. Linux
tries ImageMagick ``import`` (raw gray on stdout at the exact size), ``grim``
(Wayland, PNG on stdout), ``scrot`` and ``gnome-screenshot`` (PNG to a temp
file); macOS runs ``screencapture -x -t bmp`` and decodes the BMP in Python.
The first working candidate is sampled to ``width`` x ``height`` gray bytes for
``perception.changed_regions``. Requires ``SAVVY_LIVE=1`` unless behind ``--live``.
"""
from __future__ import annotations

import hashlib
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from dataclasses import dataclass
from typing import Callable, Mapping, Sequence

from ..display_topology import DisplayTopology, TopologyError
from ..perception import Rect
from .screen_win import DEFAULT_HEIGHT, DEFAULT_WIDTH, CaptureError

LIVE_ENV = "SAVVY_LIVE"
COMMAND_TIMEOUT_S = 20
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def live_enabled(env: Mapping[str, str] | None = None) -> bool:
    environ = os.environ if env is None else env
    return str(environ.get(LIVE_ENV, "")).strip() == "1"


def platform_name(name: str | None = None) -> str:
    raw = str(name if name is not None else sys.platform).strip().lower()
    if raw.startswith("linux"):
        return "linux"
    return {"darwin": "macos", "win32": "windows"}.get(raw, raw)


def run_command(argv: Sequence[str], timeout: float = COMMAND_TIMEOUT_S):
    """Default runner: one argv process, no shell, bytes captured."""
    try:
        return subprocess.run(
            list(argv), capture_output=True, timeout=timeout, shell=False)
    except FileNotFoundError as exc:
        raise CaptureError(f"{argv[0]} is not installed") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise CaptureError(f"{argv[0]} did not run: {type(exc).__name__}") from exc


# -- image decoders (stdlib only) -------------------------------------------
def png_to_rgb(data: bytes) -> tuple[int, int, bytes]:
    """Decode an 8-bit non-interlaced PNG (gray, RGB or RGBA) to RGB bytes."""
    if not isinstance(data, (bytes, bytearray)) or bytes(data[:8]) != _PNG_SIGNATURE:
        raise CaptureError("capture output is not a PNG")
    pos, idat = 8, bytearray()
    width = height = color_type = None
    while pos + 8 <= len(data):
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        pos += 8
        chunk = bytes(data[pos:pos + length])
        pos += length + 4
        if ctype == b"IHDR":
            if len(chunk) < 13:
                raise CaptureError("PNG IHDR is truncated")
            width, height, depth, color_type, _comp, _filt, interlace = (
                struct.unpack(">IIBBBBB", chunk[:13]))
            if depth != 8 or color_type not in (0, 2, 6) or interlace != 0:
                raise CaptureError(
                    "unsupported PNG (need 8-bit gray/RGB/RGBA, non-interlaced)")
        elif ctype == b"IDAT":
            idat += chunk
        elif ctype == b"IEND":
            break
    if width is None or height is None or color_type is None:
        raise CaptureError("PNG has no IHDR")
    if width <= 0 or height <= 0:
        raise CaptureError(f"PNG has invalid size {width}x{height}")
    try:
        raw = zlib.decompress(bytes(idat))
    except zlib.error as exc:
        raise CaptureError(f"PNG data is corrupt: {exc}") from exc
    channels = {0: 1, 2: 3, 6: 4}[color_type]
    stride = width * channels
    if len(raw) != (stride + 1) * height:
        raise CaptureError("PNG scanline data has the wrong length")
    prev = bytearray(stride)
    rgb = bytearray(width * height * 3)
    offset = 0
    for y in range(height):
        ftype = raw[offset]
        offset += 1
        row = bytearray(raw[offset:offset + stride])
        offset += stride
        if ftype == 1:
            for i in range(channels, stride):
                row[i] = (row[i] + row[i - channels]) & 255
        elif ftype == 2:
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 255
        elif ftype == 3:
            for i in range(stride):
                left = row[i - channels] if i >= channels else 0
                row[i] = (row[i] + ((left + prev[i]) >> 1)) & 255
        elif ftype == 4:
            for i in range(stride):
                a = row[i - channels] if i >= channels else 0
                b = prev[i]
                c = prev[i - channels] if i >= channels else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[i] = (row[i] + pred) & 255
        elif ftype != 0:
            raise CaptureError(f"PNG filter byte {ftype} is invalid")
        base = y * width * 3
        if channels == 3:
            rgb[base:base + width * 3] = row
        elif channels == 1:
            for x in range(width):
                value = row[x]
                rgb[base + x * 3:base + x * 3 + 3] = bytes((value, value, value))
        else:
            for x in range(width):
                rgb[base + x * 3:base + x * 3 + 3] = row[x * 4:x * 4 + 3]
        prev = row
    return width, height, bytes(rgb)


def bmp_to_rgb(data: bytes) -> tuple[int, int, bytes]:
    """Decode an uncompressed 24-bit or 32-bit BMP into top-down RGB bytes."""
    raw = bytes(data)
    if len(raw) < 54 or raw[:2] != b"BM":
        raise CaptureError("capture output is not a BMP")
    pixel_offset = struct.unpack("<I", raw[10:14])[0]
    dib_size = struct.unpack("<I", raw[14:18])[0]
    if dib_size < 40:
        raise CaptureError(f"unsupported BMP header size {dib_size}")
    width, height = struct.unpack("<ii", raw[18:26])
    bpp = struct.unpack("<H", raw[28:30])[0]
    compression = struct.unpack("<I", raw[30:34])[0]
    if bpp not in (24, 32) or compression not in (0, 3):
        raise CaptureError(f"unsupported BMP (bpp={bpp}, compression={compression})")
    if compression == 3:
        if bpp != 32:
            raise CaptureError(f"unsupported bitfield BMP (bpp={bpp})")
        if len(raw) < 66:
            raise CaptureError("BMP bitfield masks are truncated")
        r_mask, g_mask, b_mask = struct.unpack("<III", raw[54:66])
        r_shift, r_max = _mask_shift(r_mask)
        g_shift, g_max = _mask_shift(g_mask)
        b_shift, b_max = _mask_shift(b_mask)
    top_down = height < 0
    width, height = abs(width), abs(height)
    if width <= 0 or height <= 0:
        raise CaptureError(f"BMP has invalid size {width}x{height}")
    step = bpp // 8
    stride = ((width * bpp + 31) // 32) * 4
    needed = pixel_offset + stride * height
    if len(raw) < needed:
        raise CaptureError("BMP pixel data is truncated")
    rgb = bytearray(width * height * 3)
    for y in range(height):
        source_row = y if top_down else height - 1 - y
        start = pixel_offset + source_row * stride
        out = y * width * 3
        for x in range(width):
            i = start + x * step
            if compression == 3:
                value = int.from_bytes(raw[i:i + step], "little")
                rgb[out + x * 3] = _mask_channel(value, r_mask, r_shift, r_max)
                rgb[out + x * 3 + 1] = _mask_channel(value, g_mask, g_shift, g_max)
                rgb[out + x * 3 + 2] = _mask_channel(value, b_mask, b_shift, b_max)
            else:
                rgb[out + x * 3] = raw[i + 2]
                rgb[out + x * 3 + 1] = raw[i + 1]
                rgb[out + x * 3 + 2] = raw[i]
    return width, height, bytes(rgb)


def _mask_shift(mask: int) -> tuple[int, int]:
    if mask <= 0:
        return 0, 0
    shift = (mask & -mask).bit_length() - 1
    return shift, mask >> shift


def _mask_channel(value: int, mask: int, shift: int, maximum: int) -> int:
    if maximum <= 0:
        return 0
    return ((value & mask) >> shift) * 255 // maximum


def rgb_to_gray(rgb: bytes, width: int, height: int,
                out_width: int, out_height: int) -> bytes:
    """Nearest-neighbour sample an RGB frame down to width*height gray bytes."""
    if width <= 0 or height <= 0 or out_width <= 0 or out_height <= 0:
        raise CaptureError("capture sizes must be positive")
    if len(rgb) != width * height * 3:
        raise CaptureError(
            f"expected {width * height * 3} RGB bytes, got {len(rgb)}")
    out = bytearray(out_width * out_height)
    for oy in range(out_height):
        sy = min(height - 1, (oy * height) // out_height)
        row = sy * width * 3
        for ox in range(out_width):
            sx = min(width - 1, (ox * width) // out_width)
            i = row + sx * 3
            out[oy * out_width + ox] = (rgb[i] + rgb[i + 1] + rgb[i + 2]) // 3
    return bytes(out)


# -- candidates -------------------------------------------------------------
@dataclass(frozen=True)
class CaptureResult:
    frame: bytes
    tool: str
    platform: str
    width: int
    height: int
    display_id: str | None = None
    source: Rect | None = None

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.frame).hexdigest()

    def to_desktop(self, x: int, y: int) -> tuple[int, int]:
        """Map an output pixel index to an absolute physical desktop point."""
        if self.source is None:
            raise CaptureError("capture source geometry is unavailable")
        for name, value, limit in (("x", x, self.width), ("y", y, self.height)):
            if isinstance(value, bool) or not isinstance(value, int):
                raise CaptureError(f"capture {name} must be an integer pixel index")
            if not 0 <= value < limit:
                raise CaptureError(f"capture {name} is outside 0..{limit - 1}")
        return (self.source.x + x * self.source.w // self.width,
                self.source.y + y * self.source.h // self.height)

    def from_desktop(self, x: int, y: int) -> tuple[int, int]:
        """Map an absolute physical desktop point to an output pixel index."""
        if self.source is None:
            raise CaptureError("capture source geometry is unavailable")
        if (isinstance(x, bool) or isinstance(y, bool)
                or not isinstance(x, int) or not isinstance(y, int)):
            raise CaptureError("desktop coordinates must be integers")
        if not (self.source.x <= x < self.source.x + self.source.w
                and self.source.y <= y < self.source.y + self.source.h):
            raise CaptureError("desktop point is outside the captured source rectangle")
        return ((x - self.source.x) * self.width // self.source.w,
                (y - self.source.y) * self.height // self.source.h)

    def normalized_to_desktop(self, nx: float, ny: float) -> tuple[int, int]:
        """Map a normalized (0..1) captured point to physical desktop pixels."""
        if (isinstance(nx, bool) or isinstance(ny, bool)
                or not isinstance(nx, (int, float)) or not isinstance(ny, (int, float))
                or not math.isfinite(nx) or not math.isfinite(ny)
                or not 0 <= nx <= 1 or not 0 <= ny <= 1):
            raise CaptureError("normalized capture coordinates must be finite and in 0..1")
        return self.to_desktop(round(nx * (self.width - 1)),
                               round(ny * (self.height - 1)))

    def to_dict(self) -> dict:
        summary = {"platform": self.platform, "tool": self.tool,
                   "width": self.width, "height": self.height,
                   "bytes": len(self.frame), "sha256": self.sha256,
                   "distinct_values": len(set(self.frame))}
        if self.display_id is not None:
            summary["display_id"] = self.display_id
        if self.source is not None:
            summary["source_bounds"] = {
                "x": self.source.x, "y": self.source.y,
                "width": self.source.w, "height": self.source.h,
            }
        return summary


def _check(proc, tool: str) -> bytes:
    returncode = getattr(proc, "returncode", 1)
    if returncode != 0:
        stderr = getattr(proc, "stderr", b"") or b""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        detail = str(stderr).strip().splitlines()
        raise CaptureError(
            f"{tool} exited {returncode}" + (f": {detail[-1][:200]}" if detail else ""))
    stdout = getattr(proc, "stdout", b"") or b""
    return stdout if isinstance(stdout, (bytes, bytearray)) else bytes(stdout)


def _raw_gray(data: bytes, width: int, height: int, tool: str) -> bytes:
    if len(data) != width * height:
        raise CaptureError(
            f"{tool} returned {len(data)} gray bytes, expected {width * height}")
    return bytes(data)


def _linux_candidates(width: int, height: int, tmp: str):
    return [
        ("import", ["import", "-window", "root", "-depth", "8",
                    "-resize", f"{width}x{height}!", "gray:-"], "raw"),
        ("grim", ["grim", "-t", "png", "-"], "png"),
        ("scrot", ["scrot", "-o", os.path.join(tmp, "scrot.png")], "png_file"),
        ("gnome-screenshot",
         ["gnome-screenshot", "-f", os.path.join(tmp, "gnome.png")], "png_file"),
    ]


def _macos_candidates(width: int, height: int, tmp: str):
    return [("screencapture",
             ["screencapture", "-x", "-t", "bmp", os.path.join(tmp, "screen.bmp")],
             "bmp_file")]


def _read_candidate(kind: str, argv: list[str], width: int, height: int,
                    run: Callable, timeout: float) -> bytes:
    tool = argv[0]
    if kind == "raw":
        proc = run(argv, timeout)
        return _raw_gray(_check(proc, tool), width, height, tool)
    if kind == "png":
        proc = run(argv, timeout)
        src_w, src_h, rgb = png_to_rgb(_check(proc, tool))
        return rgb_to_gray(rgb, src_w, src_h, width, height)
    if kind in ("png_file", "bmp_file"):
        proc = run(argv, timeout)
        _check(proc, tool)
        path = argv[-1]
        try:
            with open(path, "rb") as handle:
                payload = handle.read()
        except OSError as exc:
            raise CaptureError(f"{tool} wrote no file: {type(exc).__name__}") from exc
        decoder = png_to_rgb if kind == "png_file" else bmp_to_rgb
        src_w, src_h, rgb = decoder(payload)
        return rgb_to_gray(rgb, src_w, src_h, width, height)
    raise CaptureError(f"unknown capture candidate kind {kind!r}")


def candidates(platform: str, width: int, height: int, tmp: str = "/tmp"):
    """Tool candidates in try order for a platform (names only, for dry runs)."""
    plat = platform_name(platform)
    if plat == "linux":
        return [tool for tool, _argv, _kind in _linux_candidates(width, height, tmp)]
    if plat == "macos":
        return [tool for tool, _argv, _kind in _macos_candidates(width, height, tmp)]
    if plat == "windows":
        return ["powershell"]
    return []


def available_tools(platform: str, which: Callable[[str], str | None] = shutil.which
                    ) -> dict[str, bool]:
    return {tool: bool(which(tool)) for tool in candidates(platform, 1, 1)}


def _check_windows_topology(topology: DisplayTopology | None, requested: str,
                            captured) -> None:
    """Ensure a caller-supplied topology still matches the captured OS geometry."""
    if topology is None:
        return
    if not isinstance(topology, DisplayTopology):
        raise CaptureError("topology must be a DisplayTopology")
    selected = requested.strip().casefold()
    try:
        if selected == "virtual":
            expected_bounds = topology.virtual_bounds
            expected_id = "virtual"
        else:
            if selected == "primary":
                expected = topology.primary
            else:
                named = requested.strip()
                matches = [d for d in topology.displays
                           if d.display_id.casefold() == named.casefold()]
                if len(matches) != 1:
                    raise TopologyError(f"unknown or ambiguous display: {named!r}")
                [expected] = matches
            expected_bounds = expected.bounds
            expected_id = expected.display_id
    except TopologyError as exc:
        raise CaptureError(f"invalid capture display topology: {exc}") from None
    if (captured.source != expected_bounds
            or captured.display_id.casefold() != expected_id.casefold()):
        raise CaptureError(
            "display topology is stale: capture geometry or display id does not match")


def capture_with(width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT, *,
                 platform: str | None = None, env: Mapping[str, str] | None = None,
                 runner: Callable | None = None, which: Callable[[str], str | None] = shutil.which,
                 gate: bool = True, timeout: float = COMMAND_TIMEOUT_S,
                 display_id: str = "primary",
                 topology: DisplayTopology | None = None) -> CaptureResult:
    """Capture a selected screen as width*height gray bytes via the first working tool.

    ``display_id`` supports ``primary`` (default), ``virtual`` or a Windows
    ``Screen.DeviceName``. A supplied topology validates that the Windows probe
    and captured geometry still agree. Other platforms retain their existing
    primary capture and reject display-selection options rather than ignore them.

    Requires ``SAVVY_LIVE=1`` unless the caller is already behind an opt-in
    live flag (``gate=False``). Raises ``CaptureError`` when no candidate tool
    is installed or every installed tool fails.
    """
    if width <= 0 or height <= 0:
        raise CaptureError(f"width and height must be positive, got {width}x{height}")
    if gate and not live_enabled(env):
        raise CaptureError(f"live screen capture requires {LIVE_ENV}=1")
    plat = platform_name(platform)
    if plat == "windows":
        from . import screen_win

        captured = screen_win.capture_raw_detailed(width, height, display_id=display_id)
        frame = captured.frame
        _check_windows_topology(topology, display_id, captured)
        if not isinstance(frame, (bytes, bytearray)) or len(frame) != width * height:
            size = len(frame) if isinstance(frame, (bytes, bytearray)) else -1
            raise CaptureError(
                f"powershell returned {size} gray bytes, expected {width * height}")
        return CaptureResult(frame=bytes(frame), tool="powershell", platform=plat,
                             width=width, height=height,
                             display_id=captured.display_id, source=captured.source)
    if display_id != "primary" or topology is not None:
        raise CaptureError(f"display selection is only implemented on Windows, not {plat}")
    if plat not in ("linux", "macos"):
        raise CaptureError(f"no live screen capture driver for platform {plat!r}")
    run = runner or run_command
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="savvy-capture-") as tmp:
        builders = (_linux_candidates if plat == "linux" else _macos_candidates)
        for tool, argv, kind in builders(width, height, tmp):
            if not which(tool):
                continue
            try:
                frame = _read_candidate(kind, argv, width, height, run, timeout)
            except CaptureError as exc:
                failures.append(str(exc))
                continue
            return CaptureResult(frame=frame, tool=tool, platform=plat,
                                 width=width, height=height)
    tools = ", ".join(candidates(plat, width, height))
    detail = "; ".join(failures[-3:]) if failures else f"install one of: {tools}"
    raise CaptureError(f"no screen capture tool succeeded on {plat}: {detail}")


def capture_live(width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT,
                 **kwargs) -> bytes:
    """Return one live gray frame (width*height bytes) or raise ``CaptureError``."""
    return capture_with(width, height, **kwargs).frame
