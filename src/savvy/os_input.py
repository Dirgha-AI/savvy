"""Opt-in real OS input adapters behind the ``input_adapters`` seam.

The default adapter stays the recording fake; nothing here is imported or
loaded until a caller asks for a real platform adapter. Availability is
*probed*, never assumed:

* Windows -- requires a loadable ``user32`` exposing ``SendInput``.
* macOS   -- requires the ApplicationServices framework *and* Accessibility
  trust; posting events without trust is silently dropped by the OS, which is
  exactly the fake-success this module refuses to report.
* Linux   -- requires ``ydotool`` (X11 or Wayland) or ``xdotool`` (X11 only,
  needs ``DISPLAY``); every injection is an argv vector, never a shell string.

Fail closed: a missing tool, an untrusted session, a non-zero exit or a
rejected coordinate raises a typed :class:`OsInputError` with a stable
``code`` -- no adapter ever pretends a click happened.
"""
from __future__ import annotations

import ctypes.util
import math
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Protocol, Sequence, runtime_checkable

PLATFORMS = ("windows", "macos", "linux")
_BUTTONS = ("left", "middle", "right")
_REQUIRED_NATIVE = ("move", "click", "key", "type_text", "scroll")
_MAX_REASON = 240


class OsInputError(RuntimeError):
    """Base class for every typed OS input failure."""

    code = "os_input_error"


class OsUnavailable(OsInputError):
    """The platform backend or its OS tool/library is absent."""

    code = "os_input_unavailable"


class InjectionFailed(OsInputError):
    """The backend was available but the injection did not succeed."""

    code = "input_injection_failed"


class InvalidCoordinate(OsInputError, ValueError):
    """A coordinate or metric is not a finite number."""

    code = "invalid_coordinate"


@dataclass(frozen=True)
class Capability:
    """Probe result: what was found, where, and why a platform is unusable."""

    platform: str
    available: bool
    reason: str
    backend: str = ""
    detail: str = ""

    def require(self) -> "Capability":
        if not self.available:
            raise OsUnavailable(f"{self.platform} input unavailable: {self.reason}")
        return self


@dataclass(frozen=True)
class DisplayMetrics:
    """Logical -> device pixel mapping (DPI / HiDPI scale plus screen origin).

    Coordinates from vision and accessibility trees are logical points;
    injection APIs take device pixels. Callers pass the measured scale; the
    identity default is only correct on a 100% display, so the reason is
    surfaced in :attr:`Capability.detail` rather than hidden.
    """

    scale_x: float = 1.0
    scale_y: float = 1.0
    origin_x: int = 0
    origin_y: int = 0

    def __post_init__(self) -> None:
        for name, value in (("scale_x", self.scale_x), ("scale_y", self.scale_y)):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise InvalidCoordinate(f"{name} must be a number, got {type(value).__name__}")
            if not math.isfinite(float(value)) or float(value) <= 0:
                raise InvalidCoordinate(f"{name} must be positive and finite, got {value!r}")

    def to_device(self, x: float, y: float) -> tuple[int, int]:
        for label, value in (("x", x), ("y", y)):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise InvalidCoordinate(f"{label} must be a number, got {type(value).__name__}")
            if not math.isfinite(float(value)):
                raise InvalidCoordinate(f"{label} must be finite, got {value!r}")
        return (int(round(float(x) * float(self.scale_x))) + int(self.origin_x),
                int(round(float(y) * float(self.scale_y))) + int(self.origin_y))


@runtime_checkable
class ArgvRunner(Protocol):
    """Run one argv vector; implementations must never build a shell string."""

    def run(self, argv: Sequence[str], *, timeout: float = 5.0) -> int: ...


class SubprocessRunner:
    """Default runner: ``subprocess.run(argv, shell=False)``, fail closed."""

    def __init__(self, default_timeout: float = 5.0) -> None:
        self.default_timeout = float(default_timeout)

    def run(self, argv: Sequence[str], *, timeout: float = 5.0) -> int:
        vector = list(argv)
        if not vector or not all(isinstance(part, str) and part for part in vector):
            raise InjectionFailed("argv must be a non-empty vector of non-empty strings")
        try:
            completed = subprocess.run(
                vector, shell=False, capture_output=True, text=True,
                timeout=timeout or self.default_timeout, check=False)
        except FileNotFoundError as exc:  # tool disappeared after the probe
            raise InjectionFailed(f"{vector[0]} not found: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise InjectionFailed(f"{vector[0]} timed out") from exc
        except OSError as exc:
            raise InjectionFailed(f"{vector[0]} could not start: {exc}") from exc
        if completed.returncode != 0:
            stderr = (completed.stderr or "").strip().replace("\n", " ")[:_MAX_REASON]
            raise InjectionFailed(
                f"{vector[0]} exited {completed.returncode}: {stderr or 'no stderr'}")
        return int(completed.returncode)


@runtime_checkable
class NativeInput(Protocol):
    """ctypes-backed injection surface; platform modules implement this."""

    def move(self, x: int, y: int) -> None: ...

    def click(self, x: int, y: int, button: str) -> None: ...

    def key(self, name: str) -> None: ...

    def type_text(self, text: str) -> None: ...

    def scroll(self, dx: int, dy: int) -> None: ...


# --- probes ----------------------------------------------------------------

def probe_capability(
    platform: str, *, env: dict[str, str] | None = None,
    which=shutil.which, sys_platform: str | None = None,
    find_library=ctypes.util.find_library, native: NativeInput | None = None,
    trust_check=None,
) -> Capability:
    """Probe a platform honestly; injection parameters exist for tests."""
    name = str(platform).strip().lower()
    if name not in PLATFORMS:
        return Capability(name, False, f"no OS input adapter for {name!r}")
    if name == "windows":
        return _probe_windows(sys_platform or sys.platform, native=native)
    if name == "macos":
        return _probe_macos(sys_platform or sys.platform, find_library=find_library,
                            trust_check=trust_check)
    return _probe_linux(env if env is not None else dict(os.environ), which)


def _probe_windows(sys_platform: str, *, native: NativeInput | None) -> Capability:
    if sys_platform != "win32":
        return Capability("windows", False, f"not a Windows host (sys.platform={sys_platform})")
    if native is not None:
        missing = _missing_surface(native)
        if missing:
            return Capability("windows", False, f"native surface missing: {missing}")
        return Capability("windows", True, "SendInput surface injected", backend="sendinput")
    try:
        import ctypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
    except (OSError, AttributeError) as exc:
        return Capability("windows", False, f"user32 unavailable: {exc}")
    if not hasattr(user32, "SendInput") or not hasattr(user32, "SetCursorPos"):
        return Capability("windows", False, "user32 lacks SendInput/SetCursorPos")
    return Capability("windows", True, "user32 SendInput available", backend="sendinput")


def _probe_macos(sys_platform: str, *, find_library, trust_check) -> Capability:
    if sys_platform != "darwin":
        return Capability("macos", False, f"not a macOS host (sys.platform={sys_platform})")
    framework = find_library("ApplicationServices")
    if not framework:
        return Capability("macos", False, "ApplicationServices framework not found")
    if trust_check is None:
        trust_check = _macos_accessibility_trusted
    try:
        trusted = bool(trust_check(framework))
    except OSError as exc:
        return Capability("macos", False, f"accessibility trust probe failed: {exc}")
    if not trusted:
        # Without trust CGEventPost is dropped silently by the OS.
        return Capability(
            "macos", False,
            "accessibility permission not granted (System Settings > Privacy & "
            "Security > Accessibility)")
    return Capability("macos", True, "CGEvent with accessibility trust", backend="cgevent")


def _macos_accessibility_trusted(framework: str) -> bool:
    import ctypes
    lib = ctypes.cdll.LoadLibrary(framework)
    lib.AXIsProcessTrusted.restype = ctypes.c_bool
    lib.AXIsProcessTrusted.argtypes = []
    return bool(lib.AXIsProcessTrusted())


def _probe_linux(env: dict[str, str], which) -> Capability:
    ydotool = which("ydotool")
    if ydotool:
        return Capability("linux", True, f"ydotool at {ydotool}", backend="ydotool",
                          detail="wayland or x11 via uinput")
    xdotool = which("xdotool")
    display = env.get("DISPLAY") or ""
    if xdotool and display:
        return Capability("linux", True, f"xdotool at {xdotool}", backend="xdotool",
                          detail=f"X11 display {display}")
    if xdotool:
        return Capability("linux", False, "xdotool needs an X11 DISPLAY (none set)")
    return Capability(
        "linux", False, "neither ydotool nor xdotool on PATH (install ydotool for "
                        "Wayland or xdotool for X11)")


def _missing_surface(native: object) -> list[str]:
    return [name for name in _REQUIRED_NATIVE
            if not callable(getattr(native, name, None))]


# --- adapters --------------------------------------------------------------

class _MappedAdapter:
    """Shared front end: validate, map logical -> device coordinates, delegate."""

    platform = ""

    def __init__(self, capability: Capability, metrics: DisplayMetrics | None = None) -> None:
        capability.require()
        if capability.platform != self.platform:
            raise OsUnavailable(
                f"{self.platform} adapter given a {capability.platform} capability")
        self.capability = capability
        self.metrics = metrics if metrics is not None else DisplayMetrics()

    def _point(self, x: float, y: float) -> tuple[int, int]:
        return self.metrics.to_device(x, y)

    @staticmethod
    def _button(button: str) -> str:
        if button not in _BUTTONS:
            raise InjectionFailed(f"unsupported mouse button {button!r}; one of {_BUTTONS}")
        return button

    @staticmethod
    def _text(text: str) -> str:
        if not isinstance(text, str) or not text:
            raise InjectionFailed("text must be a non-empty string")
        return text

    @staticmethod
    def _key(name: str) -> str:
        if not isinstance(name, str) or not name.strip():
            raise InjectionFailed("key name must be a non-empty string")
        return name.strip()


class LinuxInputAdapter(_MappedAdapter):
    """argv-only Linux injection through ydotool or xdotool."""

    platform = "linux"

    def __init__(self, capability: Capability, runner: ArgvRunner | None = None,
                 metrics: DisplayMetrics | None = None) -> None:
        super().__init__(capability, metrics)
        if capability.backend not in ("ydotool", "xdotool"):
            raise OsUnavailable(
                f"unsupported Linux backend {capability.backend!r}; "
                "probed backends are ydotool and xdotool")
        self.backend = capability.backend
        self.runner = runner if runner is not None else SubprocessRunner()

    def _run(self, argv: list[str]) -> None:
        if not all(isinstance(part, str) for part in argv):
            raise InjectionFailed("argv elements must be strings")
        try:
            self.runner.run(argv)
        except OsInputError:
            raise
        except Exception as exc:  # a runner hiccup is never silent success
            raise InjectionFailed(f"{self.backend} injection failed: {exc}") from exc

    def click(self, x: float, y: float, *, button: str = "left") -> None:
        name = self._button(button)
        px, py = self._point(x, y)
        if self.backend == "ydotool":
            code = {"left": "0xC0", "middle": "0xC2", "right": "0xC1"}[name]
            self._run(["ydotool", "mousemove", "--absolute", "-x", str(px), "-y", str(py)])
            self._run(["ydotool", "click", code])
        else:
            self._run(["xdotool", "mousemove", str(px), str(py)])
            self._run(["xdotool", "click", {"left": "1", "middle": "2", "right": "3"}[name]])

    def move(self, x: float, y: float) -> None:
        px, py = self._point(x, y)
        if self.backend == "ydotool":
            self._run(["ydotool", "mousemove", "--absolute", "-x", str(px), "-y", str(py)])
        else:
            self._run(["xdotool", "mousemove", str(px), str(py)])

    def type_text(self, text: str) -> None:
        value = self._text(text)
        if self.backend == "ydotool":
            self._run(["ydotool", "type", "--", value])
        else:
            self._run(["xdotool", "type", "--clearmodifiers", "--", value])

    def key(self, key: str) -> None:
        name = self._key(key)
        if self.backend == "ydotool":
            self._run(["ydotool", "key", name])
        else:
            self._run(["xdotool", "key", "--clearmodifiers", "--", name])

    def scroll(self, dx: int, dy: int) -> None:
        dx, dy = int(dx), int(dy)
        if self.backend == "ydotool":
            if dx or dy:
                self._run(["ydotool", "mousemove", "--wheel",
                           "-x", str(dx), "-y", str(dy)])
            return
        # X11 wheel buttons: 4 up, 5 down, 6 left, 7 right.
        for amount, up, down in ((dy, "4", "5"), (dx, "6", "7")):
            if amount:
                button = up if amount < 0 else down
                self._run(["xdotool", "click", "--repeat", str(abs(int(amount))), button])


class NativeInputAdapter(_MappedAdapter):
    """Windows/macOS front end over an injected ctypes native surface."""

    platform = "windows"

    def __init__(self, platform: str, capability: Capability, native: NativeInput,
                 metrics: DisplayMetrics | None = None) -> None:
        self.platform = platform
        super().__init__(capability, metrics)
        missing = _missing_surface(native)
        if missing:
            raise OsUnavailable(f"{platform} native surface missing: {missing}")
        self.native = native

    def _call(self, name: str, *args) -> None:
        try:
            getattr(self.native, name)(*args)
        except OsInputError:
            raise
        except Exception as exc:
            raise InjectionFailed(f"{self.platform} {name} failed: {exc}") from exc

    def click(self, x: float, y: float, *, button: str = "left") -> None:
        name = self._button(button)
        px, py = self._point(x, y)
        self._call("click", px, py, name)

    def move(self, x: float, y: float) -> None:
        px, py = self._point(x, y)
        self._call("move", px, py)

    def type_text(self, text: str) -> None:
        self._call("type_text", self._text(text))

    def key(self, key: str) -> None:
        self._call("key", self._key(key))

    def scroll(self, dx: int, dy: int) -> None:
        self._call("scroll", int(dx), int(dy))


def create_os_adapter(platform: str, *, capability: Capability | None = None,
                      runner: ArgvRunner | None = None,
                      metrics: DisplayMetrics | None = None,
                      native: NativeInput | None = None,
                      env: dict[str, str] | None = None):
    """Build a real adapter, probing first and failing closed when unusable."""
    name = str(platform).strip().lower()
    if name not in PLATFORMS:
        raise OsUnavailable(f"no OS input adapter for {name!r}")
    cap = capability if capability is not None else probe_capability(
        name, env=env, native=native)
    cap.require()
    if name == "linux":
        return LinuxInputAdapter(cap, runner=runner, metrics=metrics)
    if native is None:
        try:
            if name == "windows":
                from .os_input_win import load_windows_native
                native = load_windows_native()
            else:
                from .os_input_mac import load_macos_native
                native = load_macos_native()
        except OSError as exc:  # absent tool/library is typed, not a crash
            raise OsUnavailable(f"{name} input unavailable: {exc}") from exc
    return NativeInputAdapter(name, cap, native, metrics=metrics)
