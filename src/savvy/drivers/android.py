"""Android driver over ADB (PhoneGo patterns, MIT): screenshots, UI dumps,
normalized taps and text entry through an injectable :class:`AdbRunner`.

The runner is the only way this module reaches a device: it receives an argv
list (``["adb", "-s", serial, ...]``) and returns ``(exit_code, stdout)``.
Importing the module spawns nothing, and tests script a fake runner instead
of talking to adb.

UI dumps are uiautomator XML. :meth:`AndroidDriver.elements` flattens every
node that carries ``bounds="[x1,y1][x2,y2]"`` into the same element schema
the UIA driver emits (``ref``/``role``/``name``/``bounds``/...), with bounds
normalized to ``[x, y, width, height]`` so planners can treat both trees
alike.

Fail closed and loud: every non-zero adb exit, empty screenshot and empty
dump raises :class:`AdbError` carrying the argv and exit code.
"""
from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from typing import Protocol, runtime_checkable

from savvy.devices import PhoneAction

DUMP_PATH = "/sdcard/window_dump.xml"

_BOUNDS_RE = re.compile(r"^\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]$")
_PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")


class AdbError(RuntimeError):
    """An adb command failed; carries the argv and exit code."""

    def __init__(self, argv: list[str], code: int, detail: str = ""):
        self.argv = [str(a) for a in argv]
        self.code = int(code)
        self.detail = detail
        message = f"{' '.join(self.argv) or 'adb'} failed (exit {self.code})"
        if detail:
            message += f": {detail}"
        super().__init__(message)


@runtime_checkable
class AdbRunner(Protocol):
    """Minimal adb transport: argv in, (exit code, stdout bytes) out."""

    def run(self, argv: list[str]) -> tuple[int, bytes]:
        ...


def _check_duration(duration_ms: int) -> int:
    """Validate a press/hold duration in milliseconds (1 ms .. 10 s)."""
    if (isinstance(duration_ms, bool) or not isinstance(duration_ms, int)
            or not 1 <= duration_ms <= 10_000):
        raise ValueError(f"duration_ms must be an integer in 1..10000, got {duration_ms!r}")
    return duration_ms


def _parse_bounds(value: str) -> list[int] | None:
    """``"[x1,y1][x2,y2]"`` -> ``[x, y, width, height]``; None if malformed."""
    match = _BOUNDS_RE.match((value or "").strip())
    if match is None:
        return None
    x1, y1, x2, y2 = (int(part) for part in match.groups())
    return [x1, y1, max(0, x2 - x1), max(0, y2 - y1)]


class AndroidDriver:
    """ADB-backed Android driver: perceive via XML, act via ``input`` commands."""

    def __init__(self, runner: AdbRunner, serial: str | None = None,
                 width: int = 1080, height: int = 2400):
        self._runner = runner
        self.serial = serial
        self.width = int(width)
        self.height = int(height)

    # -- plumbing ---------------------------------------------------------
    def _argv(self, *args: str) -> list[str]:
        argv = ["adb"]
        if self.serial:
            argv += ["-s", str(self.serial)]
        return argv + [str(a) for a in args]

    def _adb(self, *args: str) -> tuple[int, bytes]:
        """Run one adb command; the serial is spliced in when set."""
        return self._runner.run(self._argv(*args))

    def _run(self, *args: str) -> bytes:
        """Run one adb command; non-zero exits raise AdbError."""
        argv = self._argv(*args)
        code, out = self._runner.run(argv)
        if code != 0:
            raise AdbError(argv, code)
        return out

    def _shell(self, command: str) -> bytes:
        """Run one rendered shell command (``devices.to_adb`` output)."""
        return self._run("shell", command)

    def _action(self, action: PhoneAction) -> None:
        self._shell(action.to_adb(self.width, self.height))

    # -- reads ------------------------------------------------------------
    def screenshot(self) -> bytes:
        """Raw PNG bytes from ``exec-out screencap -p``."""
        data = self._run("exec-out", "screencap", "-p")
        if not data:
            raise AdbError(self._argv("exec-out", "screencap", "-p"), 0,
                           "empty screenshot")
        return data

    def ui_dump(self, attempts: int = 3, delay_s: float = 1.0) -> str:
        """Current window hierarchy as uiautomator XML text.

        ``uiautomator dump`` fails with a null root node while the window is
        still animating (right after a wake or a screen change), so it is
        retried a few times before the error is real.
        """
        last: AdbError | None = None
        for attempt in range(max(1, attempts)):
            try:
                self._run("shell", "uiautomator", "dump", DUMP_PATH)
                break
            except AdbError as exc:
                last = exc
                if attempt + 1 < attempts:
                    time.sleep(delay_s)
        else:
            raise last  # type: ignore[misc] - attempts >= 1 keeps it non-None
        data = self._run("exec-out", "cat", DUMP_PATH)
        if not data:
            raise AdbError(self._argv("exec-out", "cat", DUMP_PATH), 0,
                           "empty UI dump")
        return data.decode("utf-8", "replace")

    def elements(self, xml: str | None = None) -> list[dict]:
        """Flatten uiautomator XML into ref-addressable elements.

        Dumps the screen when ``xml`` is None. Nodes without a parseable
        ``bounds`` attribute are skipped; refs are renumbered 1..N in
        document order.
        """
        if xml is None:
            xml = self.ui_dump()
        try:
            root = ET.fromstring(xml)
        except ET.ParseError as exc:
            raise AdbError(["uiautomator", "dump"], 0,
                           f"malformed UI XML: {exc}") from exc
        out: list[dict] = []
        for node in root.iter():
            bounds = _parse_bounds(node.get("bounds", ""))
            if bounds is None:
                continue
            cls = node.get("class") or ""
            out.append({
                "ref": len(out) + 1,
                "role": cls.rsplit(".", 1)[-1] if cls else "",
                "name": (node.get("text") or node.get("content-desc")
                         or node.get("resource-id") or ""),
                "bounds": bounds,
                "clickable": node.get("clickable") == "true",
                "enabled": node.get("enabled") == "true",
            })
        return out

    def find(self, xml: str | list[dict] | None, name: str,
             role: str | None = None) -> dict | None:
        """First element whose name matches exactly (case-insensitive), optionally by role."""
        tree = xml if isinstance(xml, list) else self.elements(xml)
        target = str(name).strip().casefold()
        role_cf = role.strip().casefold() if isinstance(role, str) else None
        for el in tree:
            if not isinstance(el, dict):
                continue
            if str(el.get("name", "")).strip().casefold() != target:
                continue
            if role_cf is not None and str(el.get("role", "")).strip().casefold() != role_cf:
                continue
            return el
        return None

    def to_element_table(self, xml: str | list[dict] | None = None) -> set[int]:
        """Refs the planner was shown; grammar validates ``press #N`` against this."""
        tree = xml if isinstance(xml, list) else self.elements(xml)
        refs: set[int] = set()
        for el in tree:
            if isinstance(el, dict):
                ref = el.get("ref")
                if isinstance(ref, int) and not isinstance(ref, bool):
                    refs.add(ref)
        return refs

    # -- gestures (normalized 0-1000 in, pixels out) -----------------------
    def tap(self, rx: int, ry: int) -> None:
        """Tap normalized (0-1000) coordinates."""
        self._action(PhoneAction("tap", rx=rx, ry=ry))

    def tap_text(self, label: str) -> None:
        """Tap the center of the first element named ``label``."""
        el = self.find(None, label)
        if el is None:
            raise AdbError(["find", str(label)], 0, "no matching element")
        x, y, w, h = el["bounds"]
        self._shell(f"input tap {x + w // 2} {y + h // 2}")

    def type_text(self, text: str) -> None:
        """Type text; quoting is ``PhoneAction.to_adb``'s job, not ours."""
        self._action(PhoneAction("type", text=text))

    def back(self) -> None:
        self._action(PhoneAction("back"))

    def home(self) -> None:
        self._action(PhoneAction("home"))

    def swipe(self, rx1: int, ry1: int, rx2: int, ry2: int,
              duration_ms: int = 300) -> None:
        """Swipe between normalized (0-1000) points."""
        self._action(PhoneAction("swipe", rx=rx1, ry=ry1, rx2=rx2, ry2=ry2,
                                 duration_ms=duration_ms))

    def tap_pixels(self, x: int, y: int) -> None:
        """Tap absolute device pixels (for element bounds centers)."""
        for label, value in (("x", x), ("y", y)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{label} must be a non-negative integer, got {value!r}")
        self._shell(f"input tap {x} {y}")

    def long_press(self, rx: int, ry: int, duration_ms: int = 600) -> None:
        """Long-press normalized (0-1000) coordinates (a zero-distance swipe)."""
        self._action(PhoneAction("long_press", rx=rx, ry=ry,
                                 duration_ms=_check_duration(duration_ms)))

    def long_press_pixels(self, x: int, y: int, duration_ms: int = 600) -> None:
        """Long-press absolute device pixels (for element bounds centers)."""
        for label, value in (("x", x), ("y", y)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{label} must be a non-negative integer, got {value!r}")
        duration = _check_duration(duration_ms)
        self._shell(f"input swipe {x} {y} {x} {y} {duration}")

    def keyevent(self, keycode: int) -> None:
        """Send a raw Android key event code."""
        if isinstance(keycode, bool) or not isinstance(keycode, int) or keycode < 0:
            raise ValueError(f"keycode must be a non-negative integer, got {keycode!r}")
        self._shell(f"input keyevent {keycode}")

    def launch(self, package: str) -> None:
        """Launch an installed app by bare package id (validated)."""
        if not isinstance(package, str) or not _PACKAGE_RE.match(package):
            raise ValueError(f"unsafe package id {package!r}")
        self._shell(PhoneAction("launch", text=package).to_adb(self.width, self.height))
