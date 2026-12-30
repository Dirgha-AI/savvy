"""Live OS display and window probes (opt-in behind ``SAVVY_LIVE=1``).

Default probing stays fail-closed: nothing here runs unless ``SAVVY_LIVE=1``
is set. Linux uses ``xrandr --query`` (displays) and ``wmctrl -lpGx``
(windows); Windows uses one PowerShell 5.1 script each (``System.Windows.Forms``
screens, user32 window rectangles); macOS reads CoreGraphics for displays and
System Events via ``osascript`` for windows. Commands are argv lists with
``shell=False``; every parser is pure and the runner is injectable so tests
stay hermetic.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from typing import Any, Callable, Mapping, Sequence

LIVE_ENV = "SAVVY_LIVE"
COMMAND_TIMEOUT_S = 10
MAX_DISPLAYS = 16


class LiveProbeError(ValueError):
    """Base for live OS probe failures."""

    code = "live_probe_error"


class LiveDisabledError(LiveProbeError):
    """Live OS probing was attempted without ``SAVVY_LIVE=1``."""

    code = "live_required"


class LiveProbeUnavailable(LiveProbeError):
    """The OS tool or probe backend is missing or failed."""

    code = "live_probe_unavailable"


def live_enabled(env: Mapping[str, str] | None = None) -> bool:
    environ = os.environ if env is None else env
    return str(environ.get(LIVE_ENV, "")).strip() == "1"


def _require_live(env: Mapping[str, str] | None) -> None:
    if not live_enabled(env):
        raise LiveDisabledError(f"live OS probes require {LIVE_ENV}=1")


def platform_name(name: str | None = None) -> str:
    raw = str(name if name is not None else sys.platform).strip().lower()
    if raw.startswith("linux"):
        return "linux"
    return {"darwin": "macos", "win32": "windows"}.get(raw, raw)


def run_command(argv: Sequence[str]):
    """Default runner: one argv process, no shell, bounded timeout."""
    try:
        return subprocess.run(
            list(argv), capture_output=True, text=True,
            timeout=COMMAND_TIMEOUT_S, shell=False,
        )
    except FileNotFoundError:
        raise LiveProbeUnavailable(f"{argv[0]} is not installed") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise LiveProbeUnavailable(f"{argv[0]} failed: {type(exc).__name__}") from None


def _invoke(run: Callable[[Sequence[str]], Any], argv: Sequence[str],
            what: str) -> Any:
    try:
        return run(argv)
    except LiveProbeError:
        raise
    except FileNotFoundError:
        raise LiveProbeUnavailable(f"{argv[0]} is not installed") from None
    except Exception as exc:
        raise LiveProbeUnavailable(f"{what} failed: {type(exc).__name__}") from None


def _check(proc: Any, what: str) -> str:
    returncode = getattr(proc, "returncode", 1)
    if returncode != 0:
        detail = (getattr(proc, "stderr", "") or "").strip()[:200]
        raise LiveProbeUnavailable(f"{what} exited {returncode}: {detail}")
    return getattr(proc, "stdout", "") or ""


_XRANDR = re.compile(
    r"^\s*(\S+)\s+connected\s+(primary\s+)?(\d+)x(\d+)\+(-?\d+)\+(-?\d+)",
    re.MULTILINE,
)


def parse_xrandr(text: str) -> list[dict[str, Any]]:
    """Parse ``xrandr --query`` connected outputs into display rows."""
    rows: list[dict[str, Any]] = []
    for match in _XRANDR.finditer(text or ""):
        name, primary, width, height, x, y = match.groups()
        rows.append({
            "id": name, "name": name, "x": int(x), "y": int(y),
            "width": int(width), "height": int(height),
            "primary": bool(primary), "scale": 1.0,
        })
    return rows


def parse_windows_rows(text: str, *, kind: str) -> list[dict[str, Any]]:
    """Parse the PowerShell JSON rows for displays or windows."""
    raw = (text or "").strip()
    if not raw:
        return []
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise LiveProbeError(f"{kind} probe output is not JSON: {exc}") from None
    if isinstance(payload, Mapping):
        payload = [payload]
    if not isinstance(payload, list):
        raise LiveProbeError(f"{kind} probe output must be an object or list")
    rows: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        try:
            width, height = int(item["width"]), int(item["height"])
            x, y = int(item.get("x", 0)), int(item.get("y", 0))
        except (KeyError, TypeError, ValueError) as exc:
            raise LiveProbeError(
                f"{kind} probe row has non-integer geometry: {exc}") from None
        if width <= 0 or height <= 0:
            continue
        row: dict[str, Any] = {
            "id": str(item.get("id", "")), "title": str(item.get("title", "")),
            "app": str(item.get("app", "")),
            "x": x, "y": y, "width": width, "height": height,
        }
        if kind == "display":
            row["name"] = str(item.get("name", row["id"]))
            row["primary"] = bool(item.get("primary", False))
            row["scale"] = 1.0
        else:
            row["focused"] = bool(item.get("focused", False))
            row["visible"] = bool(item.get("visible", True))
            row["minimized"] = bool(item.get("minimized", False))
        rows.append(row)
    return rows


def parse_wmctrl(text: str) -> list[dict[str, Any]]:
    """Parse ``wmctrl -lpGx`` rows; hidden/minimized geometry is skipped."""
    rows: list[dict[str, Any]] = []
    for line in (text or "").splitlines():
        parts = line.strip().split(None, 8)
        if len(parts) != 9:
            continue
        wid, _desktop, _pid, x, y, w, h, wm_class, host_title = parts
        try:
            xi, yi, wi, hi = int(x), int(y), int(w), int(h)
        except ValueError:
            continue
        if wi <= 0 or hi <= 0 or xi < -10000 or yi < -10000:
            continue
        pieces = host_title.split(None, 1)
        title = pieces[1] if len(pieces) == 2 else ""
        app = wm_class.split(".")[-1] if wm_class else ""
        rows.append({
            "id": wid, "title": title, "app": app,
            "x": xi, "y": yi, "width": wi, "height": hi, "focused": False,
        })
    return rows


def parse_apple_windows(text: str) -> list[dict[str, Any]]:
    """Parse the tab-separated System Events window rows."""
    rows: list[dict[str, Any]] = []
    for index, line in enumerate((text or "").splitlines()):
        parts = line.split("\t")
        if len(parts) < 6:
            continue
        app, title = parts[0].strip(), parts[1].strip()
        try:
            x, y, width, height = (int(float(value)) for value in parts[2:6])
        except ValueError:
            continue
        if width <= 0 or height <= 0:
            continue
        rows.append({
            "id": f"ax-{index}", "title": title, "app": app,
            "x": x, "y": y, "width": width, "height": height, "focused": False,
        })
    return rows


_WINDOWS_DISPLAYS = [
    "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
    "Add-Type -AssemblyName System.Windows.Forms; "
    "[System.Windows.Forms.Screen]::AllScreens | ForEach-Object { "
    "[pscustomobject]@{id=$_.DeviceName; name=$_.DeviceName; "
    "x=$_.Bounds.X; y=$_.Bounds.Y; width=$_.Bounds.Width; height=$_.Bounds.Height; "
    "primary=$_.Primary} } | ConvertTo-Json -Compress",
]

_WINDOWS_WINDOWS = [
    "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
    "Add-Type @'\nusing System;\nusing System.Runtime.InteropServices;\n"
    "public class SavvyWinRect {\n"
    "  [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }\n"
    "  [DllImport(\"user32.dll\")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT r);\n"
    "  [DllImport(\"user32.dll\")] public static extern bool IsWindowVisible(IntPtr hWnd);\n"
    "  [DllImport(\"user32.dll\")] public static extern IntPtr GetForegroundWindow();\n"
    "}\n'@; $fg = [SavvyWinRect]::GetForegroundWindow(); "
    "Get-Process | Where-Object { $_.MainWindowHandle -ne 0 } | ForEach-Object { "
    "$r = New-Object SavvyWinRect+RECT; "
    "if ([SavvyWinRect]::GetWindowRect($_.MainWindowHandle, [ref]$r)) { "
    "$w = $r.Right - $r.Left; $h = $r.Bottom - $r.Top; if ($w -gt 0 -and $h -gt 0) { "
    "[pscustomobject]@{id=[string]$_.MainWindowHandle; title=$_.MainWindowTitle; "
    "app=$_.ProcessName; x=$r.Left; y=$r.Top; width=$w; height=$h; "
    "visible=[SavvyWinRect]::IsWindowVisible($_.MainWindowHandle); "
    "focused=($_.MainWindowHandle -eq $fg)} } } } | ConvertTo-Json -Compress",
]

_APPLESCRIPT_WINDOWS = (
    'tell application "System Events"\n'
    'set out to ""\n'
    'repeat with p in (every process whose visible is true)\n'
    '  try\n'
    '    repeat with w in (every window of p)\n'
    '      set pos to position of w\n'
    '      set sz to size of w\n'
    '      set out to out & (name of p) & tab & (name of w as text) & tab & '
    '(item 1 of pos) & tab & (item 2 of pos) & tab & (item 1 of sz) & tab & '
    '(item 2 of sz) & linefeed\n'
    '    end repeat\n'
    '  end try\n'
    'end repeat\n'
    'return out\n'
    'end tell'
)


def _macos_displays() -> list[dict[str, Any]]:
    import ctypes

    class CGPoint(ctypes.Structure):
        _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

    class CGSize(ctypes.Structure):
        _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

    class CGRect(ctypes.Structure):
        _fields_ = [("origin", CGPoint), ("size", CGSize)]

    lib = ctypes.CDLL(
        "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    lib.CGGetActiveDisplayList.argtypes = [
        ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_uint32)]
    lib.CGGetActiveDisplayList.restype = ctypes.c_int32
    lib.CGDisplayBounds.argtypes = [ctypes.c_uint32]
    lib.CGDisplayBounds.restype = CGRect
    lib.CGDisplayPixelsWide.argtypes = [ctypes.c_uint32]
    lib.CGDisplayPixelsWide.restype = ctypes.c_size_t
    lib.CGDisplayPixelsHigh.argtypes = [ctypes.c_uint32]
    lib.CGDisplayPixelsHigh.restype = ctypes.c_size_t
    lib.CGDisplayIsMain.argtypes = [ctypes.c_uint32]
    lib.CGDisplayIsMain.restype = ctypes.c_uint32  # boolean_t is int-sized

    ids = (ctypes.c_uint32 * MAX_DISPLAYS)()
    count = ctypes.c_uint32(0)
    if lib.CGGetActiveDisplayList(MAX_DISPLAYS, ids, ctypes.byref(count)) != 0:
        raise LiveProbeUnavailable("CoreGraphics display list failed")
    rows: list[dict[str, Any]] = []
    for index in range(int(count.value)):
        display_id = int(ids[index])
        bounds = lib.CGDisplayBounds(display_id)
        pixels_w = int(lib.CGDisplayPixelsWide(display_id))
        pixels_h = int(lib.CGDisplayPixelsHigh(display_id))
        logical_w = bounds.size.width or pixels_w or 1.0
        logical_h = bounds.size.height or pixels_h or 1.0
        scale = round(pixels_w / logical_w, 3) if logical_w else 1.0
        if not 0 < scale <= 8:
            scale = 1.0
        if pixels_w <= 0 or pixels_h <= 0:
            pixels_w = max(1, int(round(logical_w * scale)))
            pixels_h = max(1, int(round(logical_h * scale)))
        rows.append({
            "id": f"display-{display_id}", "name": f"display-{display_id}",
            "x": int(round(bounds.origin.x * scale)),
            "y": int(round(bounds.origin.y * scale)),
            "width": pixels_w, "height": pixels_h,
            "primary": bool(lib.CGDisplayIsMain(display_id)), "scale": scale,
        })
    return rows


def probe_displays(*, runner: Callable[[Sequence[str]], Any] | None = None,
                   platform: str | None = None,
                   env: Mapping[str, str] | None = None,
                   macos_probe: Callable[[], list[dict[str, Any]]] | None = None
                   ) -> list[dict[str, Any]]:
    """Probe the real OS displays; requires ``SAVVY_LIVE=1``."""
    _require_live(env)
    plat = platform_name(platform)
    if plat == "macos":
        try:
            rows = (macos_probe or _macos_displays)()
        except LiveProbeError:
            raise
        except Exception as exc:
            raise LiveProbeUnavailable(
                f"CoreGraphics probe failed: {type(exc).__name__}") from None
    elif plat == "windows":
        run = runner or run_command
        rows = parse_windows_rows(
            _check(_invoke(run, _WINDOWS_DISPLAYS, "display probe"),
                   "display probe"), kind="display")
    else:
        run = runner or run_command
        rows = parse_xrandr(
            _check(_invoke(run, ["xrandr", "--query"], "xrandr"), "xrandr"))
    if not isinstance(rows, list) or not rows:
        raise LiveProbeError("display probe returned no displays")
    return rows


def probe_windows(*, runner: Callable[[Sequence[str]], Any] | None = None,
                  platform: str | None = None,
                  env: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """Probe the real OS windows; requires ``SAVVY_LIVE=1``."""
    _require_live(env)
    plat = platform_name(platform)
    if plat == "windows":
        run = runner or run_command
        out = _check(_invoke(run, _WINDOWS_WINDOWS, "window probe"),
                     "window probe")
        return parse_windows_rows(out, kind="window")
    if plat == "macos":
        run = runner or run_command
        out = _check(_invoke(run, ["osascript", "-e", _APPLESCRIPT_WINDOWS],
                             "osascript"), "osascript")
        return parse_apple_windows(out)
    run = runner or run_command
    out = _check(_invoke(run, ["wmctrl", "-lpGx"], "wmctrl"), "wmctrl")
    return parse_wmctrl(out)
