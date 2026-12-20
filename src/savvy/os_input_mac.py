"""macOS input injection through CoreGraphics CGEvent (ctypes).

Imported only when a macOS adapter is requested. Requires Accessibility trust:
CGEventPost is accepted by the API but dropped by WindowServer when the
process is untrusted, so the probe checks ``AXIsProcessTrusted`` first.
"""
from __future__ import annotations

import ctypes

KCG_HID_EVENT_TAP = 0
KCG_MOUSE_LEFT_DOWN = 1
KCG_MOUSE_LEFT_UP = 2
KCG_MOUSE_RIGHT_DOWN = 3
KCG_MOUSE_RIGHT_UP = 4
KCG_MOUSE_MOVED = 5
KCG_SCROLL_UNIT_PIXEL = 1
KCG_EVENT_FLAG_SHIFT = 0x00020000
KCG_EVENT_FLAG_CONTROL = 0x00040000
KCG_EVENT_FLAG_ALTERNATE = 0x00080000
KCG_EVENT_FLAG_COMMAND = 0x00100000

_KEYCODES = {
    "enter": 36, "return": 36, "tab": 48, "esc": 53, "escape": 53,
    "space": 49, "backspace": 51, "delete": 117, "home": 115, "end": 119,
    "pageup": 116, "pagedown": 121, "left": 123, "right": 124, "down": 125,
    "up": 126, "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97,
    "f7": 98, "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111,
}
_FLAGS = {"cmd": KCG_EVENT_FLAG_COMMAND, "command": KCG_EVENT_FLAG_COMMAND,
          "ctrl": KCG_EVENT_FLAG_CONTROL, "control": KCG_EVENT_FLAG_CONTROL,
          "alt": KCG_EVENT_FLAG_ALTERNATE, "option": KCG_EVENT_FLAG_ALTERNATE,
          "shift": KCG_EVENT_FLAG_SHIFT}


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


def _chord(name: str) -> tuple[int, int]:
    parts = [p.strip().lower() for p in name.replace("-", "+").split("+") if p.strip()]
    if not parts:
        raise ValueError("empty key chord")
    flags = 0
    key = parts[-1]
    for part in parts[:-1]:
        if part not in _FLAGS:
            raise ValueError(f"unsupported modifier {part!r}")
        flags |= _FLAGS[part]
    if len(key) == 1 and key.isascii():
        # CGEventCreateKeyboardEvent takes a virtual keycode; ASCII letters and
        # digits are layout-dependent, so text goes through type_text instead.
        raise ValueError(f"use type_text for the character {key!r}")
    if key not in _KEYCODES:
        raise ValueError(f"unsupported key {key!r} for CGEvent")
    return _KEYCODES[key], flags


class MacCgEvent:
    """Native surface used by ``NativeInputAdapter`` on macOS."""

    def __init__(self, framework: str) -> None:
        self.cg = ctypes.cdll.LoadLibrary(framework)
        cg = self.cg
        cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
        cg.CGEventCreateMouseEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
                                               _CGPoint, ctypes.c_uint32]
        cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
        cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16,
                                                  ctypes.c_bool]
        cg.CGEventKeyboardSetUnicodeString.restype = None
        cg.CGEventKeyboardSetUnicodeString.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_uint16)]
        cg.CGEventCreateScrollWheelEvent.restype = ctypes.c_void_p
        cg.CGEventCreateScrollWheelEvent.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int32]
        cg.CGEventSetFlags.restype = None
        cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
        cg.CGEventPost.restype = None
        cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        cg.CFRelease.restype = None
        cg.CFRelease.argtypes = [ctypes.c_void_p]

    def _post(self, event) -> None:
        if not event:
            raise OSError("CGEvent creation returned NULL")
        try:
            self.cg.CGEventPost(KCG_HID_EVENT_TAP, event)
        finally:
            self.cg.CFRelease(event)

    def move(self, x: int, y: int) -> None:
        event = self.cg.CGEventCreateMouseEvent(
            None, KCG_MOUSE_MOVED, _CGPoint(float(x), float(y)), 0)
        self._post(event)

    def click(self, x: int, y: int, button: str) -> None:
        down_type, up_type, cg_button = {
            "left": (KCG_MOUSE_LEFT_DOWN, KCG_MOUSE_LEFT_UP, 0),
            "right": (KCG_MOUSE_RIGHT_DOWN, KCG_MOUSE_RIGHT_UP, 1),
            "middle": (KCG_MOUSE_LEFT_DOWN, KCG_MOUSE_LEFT_UP, 2),
        }[button]
        point = _CGPoint(float(x), float(y))
        self.move(x, y)
        self._post(self.cg.CGEventCreateMouseEvent(None, down_type, point, cg_button))
        self._post(self.cg.CGEventCreateMouseEvent(None, up_type, point, cg_button))

    def type_text(self, text: str) -> None:
        # CGEvent takes UTF-16 code units; astral characters stay one glyph.
        units = text.encode("utf-16-le")
        count = len(units) // 2
        buffer = (ctypes.c_uint16 * count).from_buffer_copy(units)
        event = self.cg.CGEventCreateKeyboardEvent(None, 0, True)
        if not event:
            raise OSError("CGEvent creation returned NULL")
        try:
            self.cg.CGEventKeyboardSetUnicodeString(event, count, buffer)
            self.cg.CGEventPost(KCG_HID_EVENT_TAP, event)
        finally:
            self.cg.CFRelease(event)

    def key(self, name: str) -> None:
        keycode, flags = _chord(name)
        for down in (True, False):
            event = self.cg.CGEventCreateKeyboardEvent(None, keycode, down)
            if not event:
                raise OSError("CGEvent creation returned NULL")
            try:
                if flags:
                    self.cg.CGEventSetFlags(event, flags)
                self.cg.CGEventPost(KCG_HID_EVENT_TAP, event)
            finally:
                self.cg.CFRelease(event)

    def scroll(self, dx: int, dy: int) -> None:
        # Positive wheel1 scrolls up; a screen dy>0 means content moves down.
        self._post(self.cg.CGEventCreateScrollWheelEvent(
            None, KCG_SCROLL_UNIT_PIXEL, 2, int(-dy), int(dx)))


def load_macos_native(framework: str = "") -> MacCgEvent:
    """Load the CGEvent surface; failure surfaces as ``OSError``."""
    import ctypes.util
    path = framework or ctypes.util.find_library("ApplicationServices")
    if not path:
        raise OSError("ApplicationServices framework not found")
    return MacCgEvent(path)
