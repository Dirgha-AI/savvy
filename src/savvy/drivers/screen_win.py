"""Windows screen capture driver (PowerShell 5.1 + System.Drawing, stdlib only).

The capture itself is PowerShell: select the primary screen, one named display
or the whole virtual desktop, downscale to the requested size with
HighQualityBicubic, then emit capture geometry and the raw 32bpp BGRA pixels.
The selected display id travels through ``SAVVY_CAP_DISPLAY`` and sizing
through ``SAVVY_CAP_W``/``SAVVY_CAP_H``; nothing user-supplied is spliced into
the script and the script writes no files.

Downscaling in the GDI+ pipeline and copying pixels with LockBits/Marshal.Copy
keeps the script fast; averaging RGB into a single gray channel happens in
Python so the result matches ``perception.changed_regions``. ``capture_raw``
preserves the original bytes-only API. ``capture_raw_detailed`` additionally
returns the display id and physical source bounds used to map captured points
back to virtual-desktop coordinates.

Strict at the function level: ``capture_raw``/``capture_changed`` raise
``CaptureError``. Fail closed at the driver level: ``ScreenCapture`` turns any
failure into ``[]`` plus ``last_error``.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import subprocess
from dataclasses import dataclass

from ..perception import Rect, changed_regions

DEFAULT_WIDTH = 960
DEFAULT_HEIGHT = 540
DEFAULT_TIMEOUT_S = 30
BGRA_PIXEL_BYTES = 4
_CAPTURE_PREFIX = "SAVVY-CAPTURE-V1 "

# Selected display -> downscaled 32bpp bitmap -> raw BGRA bytes -> Base64.
# A one-line JSON envelope records the exact display and source rectangle.
# Add-Type loads GDI+ and the Screen class; the source bitmap is 32bpp so the
# Stride is width*4, but visible rows are re-packed before emitting so a padded
# stride can never reach Python as a length mismatch.
_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Windows.Forms

$width = [int]$env:SAVVY_CAP_W
$height = [int]$env:SAVVY_CAP_H
if ($width -le 0 -or $height -le 0) { throw "SAVVY_CAP_W/SAVVY_CAP_H must be positive integers" }

$display = [string]$env:SAVVY_CAP_DISPLAY
if ([string]::IsNullOrWhiteSpace($display)) { $display = 'primary' }
if ($display -ieq 'virtual') {
    $bounds = [System.Windows.Forms.SystemInformation]::VirtualScreen
    $sourceId = 'virtual'
} else {
    if ($display -ieq 'primary') {
        $selected = @([System.Windows.Forms.Screen]::AllScreens | Where-Object { $_.Primary })
    } else {
        $selected = @([System.Windows.Forms.Screen]::AllScreens |
            Where-Object { $_.DeviceName -ieq $display })
    }
    if ($selected.Count -ne 1) { throw "display not found or ambiguous: $display" }
    $bounds = $selected[0].Bounds
    $sourceId = $selected[0].DeviceName
}
if ($bounds.Width -le 0 -or $bounds.Height -le 0) { throw "display has invalid bounds" }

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

$header = [pscustomobject]@{
    display_id = [string]$sourceId
    x = [int]$bounds.X
    y = [int]$bounds.Y
    width = [int]$bounds.Width
    height = [int]$bounds.Height
}
'SAVVY-CAPTURE-V1 ' + ($header | ConvertTo-Json -Compress)
[Convert]::ToBase64String($out)
"""

# Model-form adds a native, full-screen BGRA exchange to the same capture
# process. The text-form script above remains unchanged.
_PS_NATIVE_SCRIPT = _PS_SCRIPT + r"""

$native = New-Object System.Drawing.Bitmap $bounds.Width, $bounds.Height
$nativeGraphics = [System.Drawing.Graphics]::FromImage($native)
$nativeGraphics.CopyFromScreen($bounds.Location, [System.Drawing.Point]::Empty, $bounds.Size)
$nativeGraphics.Dispose()
$nativeRect = New-Object System.Drawing.Rectangle 0, 0, $bounds.Width, $bounds.Height
$nativeData = $native.LockBits($nativeRect, [System.Drawing.Imaging.ImageLockMode]::ReadOnly, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
$nativeStride = $nativeData.Stride
try {
    $nativeRaw = New-Object byte[] ($nativeStride * $bounds.Height)
    [System.Runtime.InteropServices.Marshal]::Copy($nativeData.Scan0, $nativeRaw, 0, $nativeRaw.Length)
} finally {
    $native.UnlockBits($nativeData)
    $native.Dispose()
}
$nativeRowBytes = $bounds.Width * 4
if ($nativeStride -eq $nativeRowBytes) { $nativeOut = $nativeRaw }
else {
    $nativeOut = New-Object byte[] ($nativeRowBytes * $bounds.Height)
    for ($y = 0; $y -lt $bounds.Height; $y++) {
        [Array]::Copy($nativeRaw, $y * $nativeStride, $nativeOut, $y * $nativeRowBytes, $nativeRowBytes)
    }
}
"`nNATIVE $($bounds.Width)x$($bounds.Height)`n" + [Convert]::ToBase64String($nativeOut)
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


@dataclass(frozen=True)
class CapturedFrame:
    """Gray pixels plus the physical virtual-desktop rectangle they represent."""

    frame: bytes
    width: int
    height: int
    display_id: str
    source: Rect


def _display_id(value: str) -> str:
    if not isinstance(value, str):
        raise CaptureError("display id must be a string")
    selected = value.strip()
    if not selected or len(selected) > 512 or "\x00" in selected:
        raise CaptureError("display id must be non-empty, at most 512 characters and NUL-free")
    lowered = selected.casefold()
    if lowered == "primary":
        return "primary"
    if lowered == "virtual":
        return "virtual"
    return selected


def _capture_metadata(line: str) -> tuple[str, Rect]:
    try:
        raw = json.loads(line[len(_CAPTURE_PREFIX):])
    except (TypeError, ValueError) as exc:
        raise CaptureError(f"capture geometry is not valid JSON: {exc}") from None
    if not isinstance(raw, dict):
        raise CaptureError("capture geometry must be a JSON object")
    actual_id = raw.get("display_id")
    if not isinstance(actual_id, str):
        raise CaptureError("capture geometry has an invalid display id")
    actual_id = _display_id(actual_id)
    values = []
    for name in ("x", "y", "width", "height"):
        value = raw.get(name)
        if isinstance(value, bool) or not isinstance(value, int):
            raise CaptureError(f"capture geometry field {name} must be an integer")
        values.append(value)
    x, y, width, height = values
    if width <= 0 or height <= 0:
        raise CaptureError("capture geometry has a non-positive source size")
    return actual_id, Rect(x, y, width, height)


def _run_capture(width: int, height: int, display_id: str, runner,
                 *, metadata_required: bool) -> tuple[bytes, str, Rect | None]:
    if width <= 0 or height <= 0:
        raise CaptureError(f"width and height must be positive, got {width}x{height}")
    selected = _display_id(display_id)
    run = runner or _run_powershell
    env = dict(os.environ)
    env["SAVVY_CAP_W"] = str(int(width))
    env["SAVVY_CAP_H"] = str(int(height))
    env["SAVVY_CAP_DISPLAY"] = selected
    try:
        proc = run(_PS_SCRIPT, env)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CaptureError(f"PowerShell capture did not run: {exc}") from exc
    returncode = getattr(proc, "returncode", 1)
    if returncode != 0:
        stderr = (getattr(proc, "stderr", "") or "").strip()
        raise CaptureError(f"PowerShell capture exited {returncode}: {stderr[:500]}")
    stdout = getattr(proc, "stdout", "") or ""
    if not isinstance(stdout, str):
        raise CaptureError("capture output must be text")
    lines = stdout.splitlines()
    first = next((i for i, line in enumerate(lines) if line.strip()), None)
    actual_id, source = selected, None
    if first is not None and lines[first].strip().startswith(_CAPTURE_PREFIX):
        actual_id, source = _capture_metadata(lines[first].strip())
        if selected != "primary" and actual_id.casefold() != selected.casefold():
            raise CaptureError(
                "capture geometry does not match the requested display")
        if selected == "primary" and actual_id.casefold() == "virtual":
            raise CaptureError("primary capture returned virtual-desktop geometry")
        payload = "".join(lines[first + 1:])
    else:
        if metadata_required:
            raise CaptureError("capture did not return display geometry")
        payload = stdout
    # Base64 never contains whitespace; stripping it lets validate=True stay
    # strict while tolerating the newline PowerShell appends to its output.
    try:
        bgra = base64.b64decode("".join(payload.split()), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise CaptureError(f"capture output is not valid Base64: {exc}") from exc
    expected = width * height * BGRA_PIXEL_BYTES
    if len(bgra) != expected:
        raise CaptureError(f"capture returned {len(bgra)} BGRA bytes, expected {expected}")
    return bgra_to_gray(bgra, width, height), actual_id, source


def capture_raw(width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT,
                runner=None, *, display_id: str = "primary") -> bytes:
    """Capture one display or the virtual desktop as a gray frame.

    ``display_id`` is ``"primary"`` (the default), ``"virtual"`` for the whole
    virtual desktop, or a case-insensitive Windows ``Screen.DeviceName``. The
    value is passed only through the environment, never interpolated into code.

    ``runner`` is injectable for tests. A legacy runner's bare Base64 response
    is accepted so existing tests and embedders remain compatible; production
    PowerShell responses also carry geometry for ``capture_raw_detailed``.
    """
    frame, _actual_id, _source = _run_capture(
        width, height, display_id, runner, metadata_required=False)
    return frame


def capture_raw_detailed(width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT,
                         runner=None, *, display_id: str = "primary") -> CapturedFrame:
    """Capture a gray frame and its actual display id and physical source bounds."""
    frame, actual_id, source = _run_capture(
        width, height, display_id, runner, metadata_required=True)
    if source is None:  # metadata_required makes this defensive, not a fallback
        raise CaptureError("capture did not return display geometry")
    return CapturedFrame(frame, width, height, actual_id, source)


def _decode_scaled_gray(payload: str, width: int, height: int) -> bytes:
    try:
        bgra = base64.b64decode("".join(payload.split()), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise CaptureError(f"capture output is not valid Base64: {exc}") from exc
    expected = width * height * BGRA_PIXEL_BYTES
    if len(bgra) != expected:
        raise CaptureError(f"capture returned {len(bgra)} BGRA bytes, expected {expected}")
    return bgra_to_gray(bgra, width, height)


class ColorCapture(tuple):
    """(gray, native, width, height) plus the display geometry of the capture."""

    def __new__(cls, gray: bytes, native: bytes, width: int, height: int,
                display_id: str | None = None, source: Rect | None = None):
        obj = super().__new__(cls, (gray, native, width, height))
        obj.display_id = display_id
        obj.source = source
        return obj


def capture_color(width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT,
                  runner=None, *, display_id: str = "primary") -> ColorCapture:
    """Return reduced gray pixels and native BGRA pixels from one process."""
    if width <= 0 or height <= 0:
        raise CaptureError(f"width and height must be positive, got {width}x{height}")
    selected = _display_id(display_id)
    run = runner or _run_powershell
    env = dict(os.environ)
    env.update(SAVVY_CAP_W=str(int(width)), SAVVY_CAP_H=str(int(height)),
               SAVVY_CAP_DISPLAY=selected)
    try:
        proc = run(_PS_NATIVE_SCRIPT, env)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CaptureError(f"PowerShell capture did not run: {exc}") from exc
    returncode = getattr(proc, "returncode", 1)
    if returncode != 0:
        stderr = (getattr(proc, "stderr", "") or "").strip()
        raise CaptureError(f"PowerShell capture exited {returncode}: {stderr[:500]}")
    lines = [line.strip() for line in (getattr(proc, "stdout", "") or "").splitlines()
             if line.strip()]
    actual_id, source = selected, None
    if lines and lines[0].startswith(_CAPTURE_PREFIX):
        actual_id, source = _capture_metadata(lines[0])
        if selected != "primary" and actual_id.casefold() != selected.casefold():
            raise CaptureError(
                "capture geometry does not match the requested display")
        if selected == "primary" and actual_id.casefold() == "virtual":
            raise CaptureError("primary capture returned virtual-desktop geometry")
        lines = lines[1:]
    if len(lines) != 3:
        raise CaptureError("PowerShell color capture did not return its native frame")
    gray, dimensions, native64 = lines
    size = dimensions.removeprefix("NATIVE ").split("x")
    if not gray.strip() or len(size) != 2:
        raise CaptureError("PowerShell color capture returned malformed metadata")
    try:
        native_width, native_height = (int(v) for v in size)
        native = base64.b64decode(native64, validate=True)
        gray_bytes = _decode_scaled_gray(gray, width, height)
    except (ValueError, binascii.Error) as exc:
        raise CaptureError(f"PowerShell color capture was not Base64: {exc}") from exc
    if native_width <= 0 or native_height <= 0:
        raise CaptureError("PowerShell color capture returned an invalid native size")
    if len(native) != native_width * native_height * BGRA_PIXEL_BYTES:
        raise CaptureError("native BGRA data has the wrong length")
    if len(gray_bytes) != width * height:
        raise CaptureError("gray data has the wrong length")
    return ColorCapture(gray_bytes, native, native_width, native_height,
                        actual_id, source)


def capture_changed(prev: bytes, width: int, height: int, block: int = 64,
                    exclude: tuple[Rect, ...] = (), runner=None, *,
                    display_id: str = "primary") -> tuple[bytes, list[tuple[int, int]]]:
    """Capture the selected display and diff one frame against ``prev``.

    Returns ``(frame, regions)``; ``regions`` are block origins (bx, by) that
    changed outside the excluded rectangles. ``runner`` and ``display_id`` are
    forwarded to ``capture_raw``.
    """
    frame = capture_raw(width, height, runner=runner, display_id=display_id)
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
                 capture_fn=capture_raw, display_id: str = "primary"):
        self.width = width
        self.height = height
        self.block = block
        self.exclude = tuple(exclude)
        self.capture_display_id = display_id
        self._capture_fn = capture_fn
        self.last_frame: bytes | None = None
        self.last_error: str | None = None

    def frame(self) -> bytes | None:
        try:
            selected = _display_id(self.capture_display_id)
            if selected == "primary":
                # Preserve the old injected-capture callable contract.
                frame = self._capture_fn(self.width, self.height)
            else:
                frame = self._capture_fn(
                    self.width, self.height, display_id=selected)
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
