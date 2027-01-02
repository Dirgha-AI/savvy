"""All-machines device layer (PhoneGo patterns, MIT): PhoneDevice protocol,
macro-neutral steps, normalized coords, typed handover outcomes, round-0 routing.
Mirrors rust/src/devices.rs. Execution backends (ADB/WDA/UIA/...) are plugs;
this module only maps + renders commands — it executes nothing itself.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class DeviceKind(Enum):
    DESKTOP = "desktop"
    PHONE = "phone"
    BROWSER = "browser"
    CLI = "cli"
    TERMINAL = "terminal"
    EMBODIED = "embodied"


class DeviceOutcome(Enum):
    DONE = "done"
    NEEDS_HANDOVER = "needs_handover"  # e.g. captcha/slider: human acts, task resumes
    LAUNCH_REFUSED = "launch_refused"
    UNSUPPORTED = "unsupported"


SUPPORTED_PHONE_ACTIONS = frozenset({
    "tap", "long_press", "swipe", "type", "tap_text", "scroll", "launch",
    "back", "home", "wait", "hand_over", "shell", "finish",
})


@dataclass(frozen=True)
class PhoneAction:
    name: str
    rx: int = 0
    ry: int = 0
    rx2: int = 0
    ry2: int = 0
    duration_ms: int = 300
    text: str = ""

    def to_adb(self, width: int, height: int) -> str:
        def s(v: int, dim: int) -> int:
            return max(0, min(dim - 1, v * dim // 1000))
        if self.name == "tap":
            return f"input tap {s(self.rx, width)} {s(self.ry, height)}"
        if self.name == "swipe":
            return (f"input swipe {s(self.rx, width)} {s(self.ry, height)} "
                    f"{s(self.rx2, width)} {s(self.ry2, height)} {self.duration_ms}")
        if self.name == "long_press":
            return (f"input swipe {s(self.rx, width)} {s(self.ry, height)} "
                    f"{s(self.rx, width)} {s(self.ry, height)} {self.duration_ms}")
        if self.name == "type":
            return "input text '" + self.text.replace("'", "'\\''") + "'"
        if self.name == "launch":
            return f"monkey -p {self.text} -c android.intent.category.LAUNCHER 1"
        if self.name == "back":
            return "input keyevent 4"
        if self.name == "home":
            return "input keyevent 3"
        if self.name == "shell":
            return self.text
        return f"{self.name}:{self.text}"


@dataclass(frozen=True)
class MacroStep:
    action: str
    package: str = ""  # Android package or iOS bundle_id (both accepted downstream)
    x: int = 0
    y: int = 0
    wait_ms: int = 0

    def validate(self) -> None:
        if self.action not in SUPPORTED_PHONE_ACTIONS:
            raise ValueError(f"unsupported macro action {self.action!r}")


def route_macro(task: str, library: dict[str, list[str]]) -> str | None:
    """Round-0 macro-first routing (PhoneGo): text match before any vision call."""
    t = task.lower()
    for name, keywords in library.items():
        if name.lower() in t or any(k.lower() in t for k in keywords):
            return name
    return None


def cli_hub_command(verb: str, cli_name: str) -> str:
    """CLI-Anything rung (Apache-2.0): sanitized cli-hub install/launch commands."""
    if verb not in ("install", "launch", "info", "update", "uninstall"):
        raise ValueError(f"unsupported cli-hub verb {verb!r}")
    if not cli_name or not all(c.isalnum() or c in "-_" for c in cli_name):
        raise ValueError(f"unsafe cli name {cli_name!r}")
    return f"cli-hub {verb} {cli_name}"
