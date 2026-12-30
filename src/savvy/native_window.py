"""Opt-in native window management with post-action readback.

There is no implicit live backend. :func:`live_window_manager` requires
``SAVVY_LIVE=1`` plus the separate ``SAVVY_WINDOW_DISPATCH=1`` opt-in before
installing a dispatcher. WindowManager still decides, validates, clamps and
receipts every mutation before this module receives its canonical request.

The adapters use argv-only subprocesses (never a shell), bounded execution and
bounded output. Native window ids, not titles, are interpolated into commands;
all ids are validated as integers first. A mutation is reported only when the
same native id still exists and a fresh observation verifies its state.
"""
from __future__ import annotations

import base64
import json
import os
import platform
import re
import subprocess
from typing import Any, Callable, Mapping, Sequence

from .display_topology import DisplayTopology, detect_topology
from .perception import Rect
from .window_manager import WindowError, WindowManager, WindowProviderError, WindowRequest, _int

MAX_COMMAND_OUTPUT = 1_000_000
COMMAND_TIMEOUT_SECONDS = 8.0
_WINDOW_ACTIONS = {"focus", "move", "resize", "minimize"}
_HEX_ID = re.compile(r"0x[0-9a-fA-F]+")


class NativeWindowError(WindowProviderError):
    """A native command or its post-action readback cannot be trusted."""


def _bounded_output(value: Any) -> str:
    if not isinstance(value, str) or len(value.encode("utf-8", "replace")) > MAX_COMMAND_OUTPUT:
        raise NativeWindowError("native command output is missing, not text, or too large")
    return value


def run_native_command(argv: Sequence[str]) -> str:
    """Run one fixed-argument command without a shell or inherited stdin."""
    try:
        completed = subprocess.run(
            list(argv), stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", errors="replace", timeout=COMMAND_TIMEOUT_SECONDS,
            check=False, shell=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise NativeWindowError(f"native command unavailable: {type(exc).__name__}") from None
    if completed.returncode != 0:
        raise NativeWindowError(f"native command failed with status {completed.returncode}")
    return _bounded_output(completed.stdout)


class _LinuxBackend:
    def __init__(self, runner: Callable[[Sequence[str]], Any], topology: DisplayTopology) -> None:
        self.runner = runner
        self.topology = topology

    def _run(self, argv: Sequence[str]) -> str:
        result = self.runner(argv)
        if hasattr(result, "returncode"):
            if result.returncode != 0:
                raise NativeWindowError(f"native command failed with status {result.returncode}")
            result = result.stdout
        return _bounded_output(result)

    @staticmethod
    def _native_id(window_id: str) -> str:
        value = int(window_id, 0) if _HEX_ID.fullmatch(window_id) else 0
        if value <= 0 or value > 0xFFFFFFFF:
            raise NativeWindowError("native Linux window id must be a positive hexadecimal id")
        return hex(value)

    def _focused_id(self) -> str | None:
        text = self._run(("xprop", "-root", "_NET_ACTIVE_WINDOW"))
        match = re.search(r"window id\s*#\s*(0x[0-9a-fA-F]+)", text)
        return self._native_id(match.group(1)) if match else None

    def _window_metadata(self, window_id: str) -> tuple[bool, bool, str | None]:
        text = self._run(("xprop", "-id", self._native_id(window_id),
                          "_NET_WM_STATE", "_NET_WM_DISPLAY"))
        minimized = "_NET_WM_STATE_HIDDEN" in text
        visible = not minimized
        match = re.search(r'_NET_WM_DISPLAY(?:\(DEVICE\))?\s*=\s*"([^"\r\n]+)"', text)
        return visible, minimized, match.group(1) if match else None

    def snapshots(self) -> list[dict[str, Any]]:
        focused = self._focused_id()
        output = self._run(("wmctrl", "-lGx"))
        windows: list[dict[str, Any]] = []
        for line in output.splitlines():
            fields = line.split(None, 8)
            if len(fields) < 8 or not _HEX_ID.fullmatch(fields[0]):
                raise NativeWindowError("wmctrl returned malformed window geometry")
            window_id = fields[0].lower()
            try:
                geometry = [_int(int(v, 10), "geometry") for v in fields[2:6]]
            except ValueError:
                raise NativeWindowError("wmctrl returned non-integer geometry") from None
            x, y, width, height = geometry
            if width <= 0 or height <= 0:
                raise NativeWindowError("wmctrl returned non-positive window geometry")
            visible, minimized, reported_display = self._window_metadata(window_id)
            shape = (x + width // 2, y + height // 2)
            observed = self.topology.display_for_point(*shape)
            if observed is not None:
                display_id = observed.display_id
            elif reported_display is not None:
                expected = self.topology.get(reported_display)
                if expected.display_id != reported_display:
                    raise NativeWindowError("native monitor id is not in the canonical topology")
                display_id = reported_display
            else:
                display_id = None
            row = {
                "id": window_id, "title": fields[8] if len(fields) == 9 else "",
                "app": fields[7], "bounds": [x, y, width, height],
                "visible": visible, "minimized": minimized,
                "focused": focused is not None and self._native_id(window_id) == focused,
            }
            if display_id is not None:
                row["display_id"] = display_id
            windows.append(row)
        return windows

    def dispatch(self, request: WindowRequest) -> None:
        window_id = self._native_id(request.window_id)
        args = {
            "focus": ["-i", "-a", window_id],
            "move": ["-i", "-r", window_id, "-e", f"0,{request.bounds.x},{request.bounds.y},-1,-1"],
            "resize": ["-i", "-r", window_id, "-e",
                       f"0,-1,-1,{request.bounds.w},{request.bounds.h}"],
            "minimize": ["-i", "-r", window_id, "-b", "add,hidden"],
        }[request.action]
        self._run(("wmctrl", *args))


_WINDOWS_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class SavvyWindowNative {
  [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
  [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)]
  public struct MONITORINFO { public int cbSize; public RECT Monitor, Work; public uint Flags;
    [MarshalAs(UnmanagedType.ByValTStr, SizeConst=32)] public string Device; }
  public delegate bool EnumProc(IntPtr window, IntPtr data);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc callback, IntPtr data);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr window);
  [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr window);
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] public static extern int GetWindowTextLength(IntPtr window);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr window, System.Text.StringBuilder text, int count);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr window, out uint pid);
  [DllImport("user32.dll")] public static extern IntPtr MonitorFromWindow(IntPtr window, uint flags);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern bool GetMonitorInfo(IntPtr monitor, ref MONITORINFO info);
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr window, out RECT rect);
  [DllImport("user32.dll", SetLastError=true)] public static extern bool SetForegroundWindow(IntPtr window);
  [DllImport("user32.dll", SetLastError=true)] public static extern bool SetWindowPos(IntPtr window, IntPtr after, int x, int y, int w, int h, uint flags);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr window, int command);
  [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
}
'@
if ($Action -eq 'list') {
  [void][SavvyWindowNative]::SetProcessDPIAware()
  $items = [System.Collections.Generic.List[object]]::new()
  $active = [SavvyWindowNative]::GetForegroundWindow()
  $callback = [SavvyWindowNative+EnumProc]{
    param($window, $data)
    if (-not [SavvyWindowNative]::IsWindowVisible($window) -and
        -not [SavvyWindowNative]::IsIconic($window)) { return $true }
    $rect = [SavvyWindowNative+RECT]::new()
    if (-not [SavvyWindowNative]::GetWindowRect($window, [ref]$rect)) { return $true }
    $length = [SavvyWindowNative]::GetWindowTextLength($window)
    $text = [System.Text.StringBuilder]::new($length + 1)
    [void][SavvyWindowNative]::GetWindowText($window, $text, $text.Capacity)
    [uint32]$pid = 0
    [void][SavvyWindowNative]::GetWindowThreadProcessId($window, [ref]$pid)
    $monitor = [SavvyWindowNative]::MonitorFromWindow($window, 2)
    $info = [SavvyWindowNative+MONITORINFO]::new(); $info.cbSize = [Runtime.InteropServices.Marshal]::SizeOf($info)
    if (-not [SavvyWindowNative]::GetMonitorInfo($monitor, [ref]$info)) { throw 'GetMonitorInfo failed' }
    $iconic = [SavvyWindowNative]::IsIconic($window)
    $items.Add(@{ id = $window.ToInt64().ToString(); title = $text.ToString(); app = $pid.ToString();
      x = $rect.Left; y = $rect.Top; width = $rect.Right - $rect.Left; height = $rect.Bottom - $rect.Top;
      display_id = $info.Device; visible = -not $iconic; minimized = $iconic; focused = $window -eq $active })
    return $true
  }
  if (-not [SavvyWindowNative]::EnumWindows($callback, [IntPtr]::Zero)) { throw 'EnumWindows failed' }
  if ($items.Count -eq 0) { '[]' } else { ConvertTo-Json -Compress -InputObject @($items) }
  exit 0
}
$window = [IntPtr]::new([long]$Id)
if ($Action -eq 'focus') {
  if (-not [SavvyWindowNative]::SetForegroundWindow($window)) { throw 'SetForegroundWindow refused' }
} elseif ($Action -eq 'minimize') {
  [void][SavvyWindowNative]::ShowWindow($window, 6)
} elseif ($Action -eq 'move' -or $Action -eq 'resize') {
  if ([SavvyWindowNative]::IsIconic($window)) { [void][SavvyWindowNative]::ShowWindow($window, 9) }
  if ($Action -eq 'move') { $W = 0; $H = 0; $flags = 0x0001 -bor 0x0004 -bor 0x0010 }
  else { $X = 0; $Y = 0; $flags = 0x0002 -bor 0x0004 -bor 0x0010 }
  if (-not [SavvyWindowNative]::SetWindowPos($window, [IntPtr]::Zero, $X, $Y, $W, $H, $flags)) {
    throw ([ComponentModel.Win32Exception]::new([Runtime.InteropServices.Marshal]::GetLastWin32Error()))
  }
} else { throw 'unsupported native window action' }
'''


class _WindowsBackend:
    def __init__(self, runner: Callable[[Sequence[str]], Any], topology: DisplayTopology) -> None:
        self.runner = runner
        self.topology = topology

    def _run(self, operation: str, *args: str) -> str:
        # -Command does not provide reliable positional binding for a param()
        # block from native argv. Encode a fixed, validated script instead.
        # The id and every coordinate are integers, not caller-supplied code.
        if operation not in {"list", *_WINDOW_ACTIONS}:
            raise NativeWindowError("unsupported native Windows operation")
        if operation == "list":
            window_id = "0"
            geometry = [0, 0, 0, 0]
        else:
            if len(args) != 5:
                raise NativeWindowError("invalid native Windows argument count")
            geometry = [_int(int(value, 10), f"native {name}")
                        for name, value in zip(("x", "y", "width", "height"), args[1:])]
            if operation != "list" and (geometry[2] <= 0 or geometry[3] <= 0):
                raise NativeWindowError("native window dimensions must be positive")
            window_id = self._native_id(args[0])
        metadata = {"operation": operation, "id": window_id, "geometry": geometry}
        prefix = f"# SAVVY {json.dumps(metadata, separators=(',', ':'))}\n"
        # This fixed script has no external parameters. Keep param() first,
        # then bind only validated enum/integer values after its declaration.
        assignments = (
            f"$Action = '{operation}'\n$Id = '{window_id}'\n"
            + "".join(f"${name} = {value}\n"
                      for name, value in zip(("X", "Y", "W", "H"), geometry))
        )
        script = prefix + "param()\n" + assignments + _WINDOWS_SCRIPT.split("\n", 1)[1]
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        argv = ("powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded)
        result = self.runner(argv)
        if hasattr(result, "returncode"):
            if result.returncode != 0:
                raise NativeWindowError(f"native command failed with status {result.returncode}")
            result = result.stdout
        return _bounded_output(result)

    @staticmethod
    def _native_id(window_id: str) -> str:
        if not window_id.isascii() or not window_id.isdigit():
            raise NativeWindowError("native Windows window id must be a decimal integer")
        # HWND is a pointer-sized opaque id, not a screen coordinate. The
        # generic 1,000,000 geometry limit must not reject ordinary handles.
        value = int(window_id, 10)
        if value <= 0 or value > 0x7FFFFFFFFFFFFFFF:
            raise NativeWindowError("native window id must be positive")
        return str(value)

    def snapshots(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self._run("list"))
        except (ValueError, RecursionError):
            raise NativeWindowError("PowerShell returned invalid window JSON") from None
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            raise NativeWindowError("PowerShell window JSON must be an array")
        for row in data:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                raise NativeWindowError("PowerShell returned an invalid window")
            self._native_id(row["id"])
        return data

    def dispatch(self, request: WindowRequest) -> None:
        window_id = self._native_id(request.window_id)
        bounds = request.bounds
        self._run(request.action, window_id, str(bounds.x), str(bounds.y),
                  str(bounds.w), str(bounds.h))


_MACOS_SCRIPT = r'''
function run(argv) {
  const operation = argv[0], windowId = Number(argv[1]);
  const events = Application('System Events');
  const ids = events.processes.windows.id();
  const titles = events.processes.windows.name();
  const positions = events.processes.windows.position();
  const sizes = events.processes.windows.size();
  const minimized = events.processes.windows.valueOfAttribute('AXMinimized');
  const focusedWindow = events.processes.windows.valueOfAttribute('AXFocused');
  const frontmost = events.processes.frontmost();
  const items = [];
  for (let p = 0; p < ids.length; p++) {
    for (let w = 0; w < ids[p].length; w++) {
      items.push({ id: String(ids[p][w]), title: String(titles[p][w] || ''),
        app: String(events.processes[p].name()), x: Number(positions[p][w][0]),
        y: Number(positions[p][w][1]), width: Number(sizes[p][w][0]),
        height: Number(sizes[p][w][1]), visible: !minimized[p][w],
        minimized: !!minimized[p][w], focused: !!frontmost[p] && !!focusedWindow[p][w] });
    }
  }
  if (operation === 'list') return JSON.stringify(items);
  const matches = items.filter(item => item.id === String(windowId));
  if (matches.length !== 1) throw new Error('native window id is missing or ambiguous');
  for (let p = 0; p < ids.length; p++) {
    const w = ids[p].indexOf(windowId);
    if (w < 0) continue;
    const process = events.processes[p], win = process.windows[w];
    if (operation === 'focus') {
      process.frontmost = true;
      win.actions['AXRaise'].perform();
    } else if (operation === 'minimize') {
      win.attributes.byName('AXMinimized').value = true;
    } else if (operation === 'move') {
      win.position = [Number(argv[2]), Number(argv[3])];
    } else if (operation === 'resize') {
      win.size = [Number(argv[4]), Number(argv[5])];
    } else throw new Error('unsupported native window action');
    return '';
  }
  throw new Error('native window disappeared before mutation');
}
'''


class _MacOSBackend(_WindowsBackend):
    def _one_to_one(self) -> None:
        # AX positions use logical points. Savvy canonical coordinates are
        # physical pixels. Do not infer a display-local offset: that can map a
        # window onto the wrong mixed-DPI display. Until native screen/scale
        # calibration is available, only an unambiguous 1:1 mapping is safe.
        if any(display.scale != 1 for display in self.topology.displays):
            raise NativeWindowError(
                "native macOS mutations require a verified 1:1 AX/pixel topology; "
                "scaled displays need native screen calibration",
            )

    def _run(self, operation: str, *args: str) -> str:
        self._one_to_one()
        result = self.runner(("osascript", "-l", "JavaScript", "-e", _MACOS_SCRIPT,
                              operation, *(args or ("0", "0", "0", "0", "0"))))
        if hasattr(result, "returncode"):
            if result.returncode != 0:
                raise NativeWindowError(f"native command failed with status {result.returncode}")
            result = result.stdout
        return _bounded_output(result)

    def _native_id(self, window_id: str) -> str:
        if not window_id.isascii() or not window_id.isdigit():
            raise NativeWindowError("native macOS window id must be a decimal integer")
        return super()._native_id(window_id)

    def snapshots(self) -> list[dict[str, Any]]:
        self._one_to_one()
        return super().snapshots()

    def dispatch(self, request: WindowRequest) -> None:
        self._one_to_one()
        window_id = self._native_id(request.window_id)
        bounds = request.bounds
        self._run(request.action, window_id, str(bounds.x), str(bounds.y),
                  str(bounds.w), str(bounds.h))


class NativeWindowDispatcher:
    """Callable adapter for WindowManager; never constructs a live default."""

    requires_readback_verification = True

    def __init__(self, topology: DisplayTopology, *, env: Mapping[str, str] | None = None,
                 system: str | None = None,
                 runner: Callable[[Sequence[str]], Any] = run_native_command) -> None:
        environ = os.environ if env is None else env
        if str(environ.get("SAVVY_LIVE", "")).strip() != "1":
            raise WindowError("SAVVY_LIVE=1 is required for native window observation")
        if not isinstance(topology, DisplayTopology):
            raise WindowError("a verified display topology is required for native window actions")
        self.topology = topology
        name = platform.system() if system is None else system
        cls = {"Linux": _LinuxBackend, "Windows": _WindowsBackend, "Darwin": _MacOSBackend}.get(name)
        if cls is None:
            raise WindowError(f"native window management is unavailable on {name!r}")
        self.backend = cls(runner, topology)
        self.system = name

    def list_windows(self) -> Sequence[Mapping[str, Any]]:
        return self.backend.snapshots()

    def _by_id(self, window_id: str) -> Mapping[str, Any]:
        # Reuse the strict provider validation and native/native-display match.
        windows = WindowManager(self.topology, self.list_windows).list_windows(include_hidden=True)
        matches = [window for window in windows if window.window_id == window_id]
        if len(matches) != 1:
            raise NativeWindowError("native window id is missing or ambiguous")
        return matches[0]

    def __call__(self, request: WindowRequest) -> Mapping[str, Any]:
        if not isinstance(request, WindowRequest) or request.action not in _WINDOW_ACTIONS:
            return {"ok": False, "detail": "invalid native window request"}
        if request.action in {"move", "resize"} and request.display_id is None:
            return {"ok": False, "detail": "native move/resize requires a canonical display"}
        try:
            if not isinstance(request.bounds, Rect):
                raise NativeWindowError("native request bounds must be a Rect")
            for name in ("x", "y", "w", "h"):
                _int(getattr(request.bounds, name), name, allow_negative=name in {"x", "y"})
            if request.bounds.w <= 0 or request.bounds.h <= 0:
                raise NativeWindowError("native request geometry must be positive")
            if request.display_id is not None:
                self.topology.get(request.display_id)
            before = self._by_id(request.window_id)
            original = before.bounds
            x, y = request.bounds.x, request.bounds.y
            width, height = request.bounds.w, request.bounds.h
            if request.action == "move":
                width, height = original.w, original.h
            elif request.action == "resize":
                x, y = original.x, original.y
            target_display = before.display_id
            if request.action in {"move", "resize"}:
                if request.display_id is None:
                    raise NativeWindowError("move/resize requires a canonical target display")
                display = self.topology.get(request.display_id)
                center = (x + width // 2, y + height // 2)
                if not display.contains(*center):
                    raise NativeWindowError("target geometry is outside its declared display")
                if any(item.display_id != display.display_id
                       for item in self.topology.displays if item.contains(*center)):
                    raise NativeWindowError("target geometry is ambiguous between displays")
                target_display = display.display_id
            elif target_display is not None:
                self.topology.get(target_display)
            native_request = WindowRequest(request.action, request.window_id,
                                           Rect(x, y, width, height), target_display)
            self.backend.dispatch(native_request)
            after = self._by_id(request.window_id)
            if after.title != before.title or after.app != before.app:
                raise NativeWindowError("native window identity changed during dispatch")
            if request.action == "focus":
                verified = after.focused
            elif request.action == "minimize":
                verified = after.minimized
            elif request.action == "move":
                verified = (after.bounds.x, after.bounds.y) == (request.bounds.x, request.bounds.y)
            else:
                verified = (after.bounds.w, after.bounds.h) == (native_request.bounds.w,
                                                                native_request.bounds.h)
            if after.display_id != target_display:
                raise NativeWindowError("post-action display does not match the validated target display")
            if not verified:
                raise NativeWindowError("post-action observation did not confirm the requested state")
            return {"ok": True, "readback": "verified",
                    "detail": f"verified {request.action}",
                    "display_id": after.display_id, "bounds": dict(
                        x=after.bounds.x, y=after.bounds.y, w=after.bounds.w, h=after.bounds.h)}
        except Exception as exc:
            # No command stderr, title, path, or other host text is exposed.
            return {"ok": False, "detail": f"native window failure: {type(exc).__name__}"}


def live_window_manager(*, topology: DisplayTopology | None = None,
                        receipts=None, env: Mapping[str, str] | None = None,
                        system: str | None = None,
                        runner: Callable[[Sequence[str]], Any] = run_native_command,
                        approval_authority=None) -> WindowManager:
    """Build a gated, hash-receipting operator path after explicit opt-in.

    Observation and mutation have distinct switches. With only SAVVY_LIVE=1
    operations are still dry-run plans. No environment variable disables the
    safety gate; confirmation requires an ApprovalAuthority that consumes a
    host-issued token bound to the exact action and geometry.
    """
    environ = os.environ if env is None else env
    if str(environ.get("SAVVY_LIVE", "")).strip() != "1":
        raise WindowError("SAVVY_LIVE=1 is required for a live window manager")
    if topology is None:
        from .live_probe import probe_displays

        def display_runner(argv):
            result = runner(argv)
            if isinstance(result, str):
                return subprocess.CompletedProcess(argv, 0, result, "")
            return result

        topology = detect_topology(
            env=environ, probe=lambda: probe_displays(env=environ, runner=display_runner))
    dispatch = None
    if str(environ.get("SAVVY_WINDOW_DISPATCH", "")).strip() == "1":
        dispatch = NativeWindowDispatcher(topology, env=environ, system=system, runner=runner)
    if dispatch is None:
        # Read-only probe output is not sufficient evidence for a mutation.
        # Use the complete native snapshot for listing; retain a dry-run manager.
        backend = NativeWindowDispatcher(topology, env=environ, system=system, runner=runner)
        lister = backend.list_windows
        reason = "SAVVY_WINDOW_DISPATCH is not enabled; dry-run plan only"
    else:
        lister = dispatch.list_windows
        reason = "native dispatch enabled"
    return WindowManager(topology, lister, dispatcher=dispatch, receipts=receipts,
                         approval_authority=approval_authority, live_reason=reason)
