"""Windows screen capture driver (PowerShell 5.1 + System.Drawing, stdlib only).

The capture itself is PowerShell: grab the primary screen bounds, downscale
to the requested size with HighQualityBicubic, then emit the raw 32bpp BGRA
pixels as one Base64 string on stdout. Downscaling in the GDI+ pipeline and
copying pixels with LockBits/Marshal.Copy keeps the script fast; averaging RGB
into a single gray channel happens in Python so the result matches what
``perception.changed_regions`` hashes (a width*height single-channel buffer).

Capture sizing travels through the environment (SAVVY_CAP_W/SAVVY_CAP_H), so
nothing user-supplied is ever spliced into the script text, and the script
writes no files.

Strict at the function level: ``capture_raw``/``capture_changed`` raise
``CaptureError``. Fail closed at the driver level: ``ScreenCapture`` turns any
failure into ``[]`` plus ``last_error``.
"""
from __future__ import annotations

import base64
import binascii
import os
import subprocess

from ..perception import Rect, changed_regions

DEFAULT_WIDTH = 960
DEFAULT_HEIGHT = 540
DEFAULT_TIMEOUT_S = 30
BGRA_PIXEL_BYTES = 4

# Primary screen -> downscaled 32bpp bitmap -> raw BGRA bytes -> Base64 stdout.
# Add-Type loads GDI+ and the Screen class; the source bitmap is 32bpp so the
# Stride is width*4, but the visible row bytes are re-packed anyway before
# emitting so a padded stride can never reach Python as a length mismatch.
_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Windows.Forms

$width = [int]$env:SAVVY_CAP_W
$height = [int]$env:SAVVY_CAP_H
if ($width -le 0 -or $height -le 0) { throw "SAVVY_CAP_W/SAVVY_CAP_H must be positive integers" }

$bounds = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
$source = New-Object System.Drawing.Bitmap $bounds.Width, $bounds.Height
$sourceGraphics = [System.Drawing.Graphics]::FromImage($source)
$sourceGraphics.CopyFromScreen($bounds.Location, [System.Drawing.Point]::Empty, $bounds.Size)
$sourceGraphics.Dispose()

$target = New-Object System.Drawing.Bitmap $width, $height
$targetGraphics = [System.Drawing.Graphics]::FromImage($target)
$targetGraphics.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
$targetGraphics.PixelOffsetMode = [System.Drawing.Drawing2D.PixelOffsetMode]::HighQuality
$targetGraphics.DrawImage($source, 0, 0, $width, $height)
$targetGraphics.Dispose()
$source.Dispose()

$rect = New-Object System.Drawing.Rectangle 0, 0, $width, $height
$data = $target.LockBits($rect, [System.Drawing.Imaging.ImageLockMode]::ReadOnly, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
$stride = $data.Stride
try {
    $raw = New-Object byte[] ($stride * $height)
    [System.Runtime.InteropServices.Marshal]::Copy($data.Scan0, $raw, 0, $raw.Length)
} finally {
    $target.UnlockBits($data)
    $target.Dispose()
}

$rowBytes = $width * 4
if ($stride -eq $rowBytes) {
    $out = $raw
} else {
    $out = New-Object byte[] ($rowBytes * $height)
    for ($y = 0; $y -lt $height; $y++) {
        [Array]::Copy($raw, $y * $stride, $out, $y * $rowBytes, $rowBytes)
    }
}

[Convert]::ToBase64String($out)
"""


class CaptureError(RuntimeError):
    """A screen capture attempt failed: PowerShell, Base64 or wrong length."""


def _run_powershell(script: str, env: dict[str, str]) -> subprocess.CompletedProcess:
    """Default runner: one PowerShell 5.1 process, no profile, no shell."""
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=DEFAULT_TIMEOUT_S,
        shell=False, env=env,
    )


def bgra_to_gray(bgra: bytes, width: int, height: int) -> bytes:
    """Average each BGRA pixel's RGB into one gray byte (row-major).

    Pure Python: four byte reads per pixel, so a 960x540 frame (about half a
    megapixel) costs tens of milliseconds. That is fine for the capture cadence
    this driver is used at; it is not meant for 1080p at video rates.
    """
    if len(bgra) != width * height * BGRA_PIXEL_BYTES:
        raise CaptureError(
            f"expected {width * height * BGRA_PIXEL_BYTES} BGRA bytes for "
            f"{width}x{height}, got {len(bgra)}")
    out = bytearray(width * height)
    i = 0
    for p in range(0, len(bgra), BGRA_PIXEL_BYTES):
        # B, G and R are bytes p, p+1, p+2; the average is order-independent.
        out[i] = (bgra[p] + bgra[p + 1] + bgra[p + 2]) // 3
        i += 1
    return bytes(out)


def capture_raw(width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT,
                runner=None) -> bytes:
    """Capture the primary screen as a width*height single-channel gray frame.

    ``runner`` is injectable for tests: it is called as ``runner(script, env)``
    and must return a ``subprocess.CompletedProcess``-like object (returncode,
    stdout, stderr). Raises ``CaptureError`` on PowerShell failure, invalid
    Base64, or a BGRA payload that is not exactly width*height*4 bytes.
    """
    if width <= 0 or height <= 0:
        raise CaptureError(f"width and height must be positive, got {width}x{height}")
    run = runner or _run_powershell
    env = dict(os.environ)
    env["SAVVY_CAP_W"] = str(int(width))
    env["SAVVY_CAP_H"] = str(int(height))
    try:
        proc = run(_PS_SCRIPT, env)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CaptureError(f"PowerShell capture did not run: {exc}") from exc
    returncode = getattr(proc, "returncode", 1)
    if returncode != 0:
        stderr = (getattr(proc, "stderr", "") or "").strip()
        raise CaptureError(f"PowerShell capture exited {returncode}: {stderr[:500]}")
    stdout = getattr(proc, "stdout", "") or ""
    # PowerShell may end output with a newline; Base64 itself never contains
    # whitespace, so stripping it all is safe and lets validate=True be strict.
    try:
        bgra = base64.b64decode("".join(stdout.split()), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise CaptureError(f"capture output is not valid Base64: {exc}") from exc
    expected = width * height * BGRA_PIXEL_BYTES
    if len(bgra) != expected:
        raise CaptureError(f"capture returned {len(bgra)} BGRA bytes, expected {expected}")
    return bgra_to_gray(bgra, width, height)


def capture_changed(prev: bytes, width: int, height: int, block: int = 64,
                    exclude: tuple[Rect, ...] = (),
                    runner=None) -> tuple[bytes, list[tuple[int, int]]]:
    """Capture one frame and diff it against ``prev`` with changed_regions.

    Returns ``(frame, regions)``; ``regions`` are block origins (bx, by) that
    changed outside the excluded rectangles. ``runner`` is forwarded to
    ``capture_raw`` for tests.
    """
    frame = capture_raw(width, height, runner=runner)
    regions = changed_regions(prev, frame, width, height, block, exclude)
    return frame, regions


class ScreenCapture:
    """Stateful capture source holding the last frame; fails closed.

    ``frame()`` returns the latest gray frame or ``None`` on error;
    ``changed_regions()`` returns ``[]`` on error. Either way the reason is
    kept in ``last_error``. The first ``changed_regions()`` call only
    establishes a baseline, so it returns ``[]``.
    """

    def __init__(self, width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT,
                 block: int = 64, exclude: tuple[Rect, ...] = (),
                 capture_fn=capture_raw):
        self.width = width
        self.height = height
        self.block = block
        self.exclude = tuple(exclude)
        self._capture_fn = capture_fn
        self.last_frame: bytes | None = None
        self.last_error: str | None = None

    def frame(self) -> bytes | None:
        try:
            frame = self._capture_fn(self.width, self.height)
        except CaptureError as exc:
            self.last_error = str(exc)
            return None
        except Exception as exc:  # a driver never takes the loop down
            self.last_error = f"{type(exc).__name__}: {exc}"
            return None
        self.last_frame = frame
        self.last_error = None
        return frame

    def changed_regions(self) -> list[tuple[int, int]]:
        prev = self.last_frame
        frame = self.frame()
        if frame is None:
            return []
        if prev is None:
            return []  # first frame is the baseline; nothing to diff yet
        try:
            return changed_regions(prev, frame, self.width, self.height,
                                   self.block, self.exclude)
        except ValueError as exc:
            self.last_error = str(exc)
            return []
