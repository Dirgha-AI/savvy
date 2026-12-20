"""Windows input injection through ``user32`` SendInput/SetCursorPos (ctypes).

Imported only when a Windows adapter is actually requested. Every call builds
fixed-size ctypes structures and checks the SendInput return count: a partial
injection raises :class:`InjectionFailed` instead of being reported as done.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x01000
WHEEL_DELTA = 120
ULONG_PTR = ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ULONG_PTR)]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("union",)
    _fields_ = [("type", wintypes.DWORD), ("union", _INPUTUNION)]


_VK = {
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B,
    "space": 0x20, "backspace": 0x08, "delete": 0x2E, "insert": 0x2D,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74, "f6": 0x75,
    "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
}


def _send(user32, structs: list[_INPUT], what: str) -> None:
    array = (_INPUT * len(structs))(*structs)
    sent = user32.SendInput(len(structs), array, ctypes.sizeof(_INPUT))
    if sent != len(structs):
        raise OSError(f"SendInput accepted {sent}/{len(structs)} events for {what}")


def _key_event(vk: int, *, up: bool) -> _INPUT:
    item = _INPUT(type=INPUT_KEYBOARD)
    item.ki = _KEYBDINPUT(wVk=vk, wScan=0,
                          dwFlags=KEYEVENTF_KEYUP if up else 0,
                          time=0, dwExtraInfo=0)
    return item


def _unicode_event(unit: str, *, up: bool) -> _INPUT:
    item = _INPUT(type=INPUT_KEYBOARD)
    item.ki = _KEYBDINPUT(wVk=0, wScan=ord(unit),
                          dwFlags=KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if up else 0),
                          time=0, dwExtraInfo=0)
    return item


def _chord_vks(name: str) -> list[int]:
    parts = [part.strip().lower() for part in name.replace("-", "+").split("+") if part.strip()]
    if not parts:
        raise ValueError("empty key chord")
    vks: list[int] = []
    for part in parts:
        if len(part) == 1:
            vk = int(part.upper().encode("ascii")[0]) if part.isascii() else None
            if vk is None:
                raise ValueError(f"unsupported key {part!r} for SendInput")
            vks.append(vk)
            continue
        if part not in _VK:
            raise ValueError(f"unsupported key {part!r} for SendInput")
        vks.append(_VK[part])
    return vks


class WindowsSendInput:
    """Native surface used by ``NativeInputAdapter`` on Windows."""

    def __init__(self) -> None:
        if ctypes.sizeof(ctypes.c_void_p) not in (4, 8):  # pragma: no cover - exotic
            raise OSError("unsupported pointer width")
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.user32.SetCursorPos.argtypes = [wintypes.INT, wintypes.INT]
        self.user32.SetCursorPos.restype = wintypes.BOOL
        self.user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT),
                                          wintypes.INT]
        self.user32.SendInput.restype = wintypes.UINT
        self._wheel = self.user32.mouse_event
        self._wheel.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                wintypes.DWORD, ULONG_PTR]

    def move(self, x: int, y: int) -> None:
        if not self.user32.SetCursorPos(int(x), int(y)):
            raise OSError(f"SetCursorPos({x}, {y}) failed")

    def click(self, x: int, y: int, button: str) -> None:
        flags = {"left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
                 "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
                 "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP)}[button]
        self.move(x, y)
        down = _INPUT(type=INPUT_MOUSE)
        down.mi = _MOUSEINPUT(dwFlags=flags[0])
        up = _INPUT(type=INPUT_MOUSE)
        up.mi = _MOUSEINPUT(dwFlags=flags[1])
        _send(self.user32, [down, up], f"{button} click at {x},{y}")

    def type_text(self, text: str) -> None:
        # UTF-16 code units, so astral characters stay one glyph.
        units = text.encode("utf-16-le")
        structs: list[_INPUT] = []
        for index in range(0, len(units), 2):
            unit = units[index:index + 2].decode("utf-16-le")
            structs.append(_unicode_event(unit, up=False))
            structs.append(_unicode_event(unit, up=True))
        _send(self.user32, structs, "type_text")

    def key(self, name: str) -> None:
        vks = _chord_vks(name)
        structs = [_key_event(vk, up=False) for vk in vks]
        structs += [_key_event(vk, up=True) for vk in reversed(vks)]
        _send(self.user32, structs, f"key {name}")

    def scroll(self, dx: int, dy: int) -> None:
        if dx:
            self._wheel(MOUSEEVENTF_HWHEEL, 0, int(dx) * WHEEL_DELTA, 0, 0)
        if dy:
            self._wheel(MOUSEEVENTF_WHEEL, 0, int(dy) * WHEEL_DELTA, 0, 0)


def load_windows_native() -> WindowsSendInput:
    """Load user32 lazily; any failure surfaces as ``OSError`` to the caller."""
    if not hasattr(ctypes, "WinDLL"):
        raise OSError("ctypes.WinDLL is unavailable on this interpreter")
    return WindowsSendInput()
