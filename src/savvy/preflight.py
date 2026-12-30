"""Per-OS permission preflight for live perception and input.

Dry-run never needs OS permissions. Before a live run, the operator needs to
know whether the OS will actually deliver screenshots and input events: a
missing grant otherwise looks like a model failure. This module checks only
the OS-level preconditions that sit outside Savvy's gate, and it fails closed:

- **macOS** — Accessibility trust and Screen Recording permission.
- **Linux** — a display session, an AT-SPI/DBus session bus, and an input tool.
- **Windows** — an interactive session and a PowerShell capture path.

Every check is a pure function over injectable probes, so tests run on any
platform with fakes. Checks return ``pass`` / ``warn`` / ``fail`` with a stable
code and an operator fix; ``ready`` is true only when nothing failed.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import sys
from dataclasses import dataclass
from typing import Callable, Mapping

from .os_input import probe_capability

PASS = "pass"
WARN = "warn"
FAIL = "fail"
PLATFORMS = ("windows", "macos", "linux")


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str
    code: str
    detail: str
    fix: str = ""


@dataclass(frozen=True)
class PreflightReport:
    platform: str
    checks: tuple[CheckResult, ...]

    @property
    def ready(self) -> bool:
        return not any(check.status == FAIL for check in self.checks)

    @property
    def blockers(self) -> tuple[CheckResult, ...]:
        return tuple(check for check in self.checks if check.status == FAIL)

    def to_dict(self) -> dict:
        return {
            "platform": self.platform,
            "ready": self.ready,
            "checks": [
                {"name": c.name, "status": c.status, "code": c.code,
                 "detail": c.detail, "fix": c.fix}
                for c in self.checks
            ],
        }


def _macos_screen_recording() -> bool | None:
    """Query Screen Recording trust; ``None`` when the API cannot be asked."""
    try:
        core = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        preflight = core.CGPreflightScreenCaptureAccess
        preflight.restype = ctypes.c_bool
        return bool(preflight())
    except Exception:
        return None


def _normalise_platform(platform: str) -> str:
    name = str(platform).strip().lower()
    if name == "darwin":
        return "macos"
    if name == "win32":
        return "windows"
    return name


def _check_platform(name: str) -> CheckResult:
    if name in PLATFORMS:
        return CheckResult("platform", PASS, "platform_supported", f"{name} is supported")
    return CheckResult("platform", FAIL, "platform_unsupported",
                       f"no Savvy input or perception path for {name!r}",
                       "run on Windows, macOS or Linux")


def _check_input(name: str, capability_probe: Callable[[str], object]) -> CheckResult:
    try:
        capability = capability_probe(name)
    except Exception as exc:  # a failed probe never counts as ready
        return CheckResult("input", FAIL, "input_probe_error", f"probe failed: {exc}",
                           "re-run `savvy preflight` and check the OS input tool")
    available = bool(getattr(capability, "available", False))
    reason = str(getattr(capability, "reason", ""))
    if available:
        return CheckResult("input", PASS, "input_ready", reason or "OS input path available")
    fixes = {
        "linux": "install xdotool (X11) or ydotool (Wayland)",
        "macos": "grant Accessibility to the terminal or app running Savvy",
        "windows": "run inside an interactive desktop session",
    }
    return CheckResult("input", FAIL, "input_unavailable",
                       reason or "no OS input path", fixes[name])


def _check_screen(name: str, screen_probe: Callable[[str], bool | None]) -> CheckResult:
    try:
        verdict = screen_probe(name)
    except Exception as exc:
        return CheckResult("screen_capture", FAIL, "screen_probe_error",
                           f"probe failed: {exc}",
                           "re-run `savvy preflight` and check the OS capture permission")
    if verdict is True:
        return CheckResult("screen_capture", PASS, "screen_capture_ready",
                           "screen capture path is available")
    if verdict is None:
        if name == "macos":
            return CheckResult("screen_capture", FAIL, "screen_recording_unknown",
                               "could not query the Screen Recording permission",
                               "enable Screen Recording in System Settings > Privacy & Security "
                               "and restart the app")
        return CheckResult("screen_capture", WARN, "screen_driver_partial",
                           "no live screenshot driver for this platform yet",
                           "perceive through the accessibility or browser channel")
    if name == "macos":
        return CheckResult("screen_capture", FAIL, "screen_recording_denied",
                           "Screen Recording permission is not granted",
                           "enable Screen Recording in System Settings > Privacy & Security "
                           "and restart the app")
    return CheckResult("screen_capture", FAIL, "screen_capture_unavailable",
                       "the Windows capture driver needs PowerShell on PATH",
                       "install PowerShell or add it to PATH")


def _check_linux_session(env: Mapping[str, str], which: Callable[[str], str | None]) -> list[CheckResult]:
    display = env.get("DISPLAY")
    wayland = env.get("WAYLAND_DISPLAY")
    if display or wayland:
        session = CheckResult("display_session", PASS, "display_session_present",
                              "Wayland session" if wayland else "X11 session")
    else:
        session = CheckResult("display_session", FAIL, "no_display_session",
                              "neither DISPLAY nor WAYLAND_DISPLAY is set",
                              "run inside a graphical login session")
    if env.get("AT_SPI_BUS_ADDRESS") or env.get("DBUS_SESSION_BUS_ADDRESS"):
        bus = CheckResult("accessibility_bus", PASS, "atspi_bus_present",
                          "session bus is available for AT-SPI perception")
    else:
        bus = CheckResult("accessibility_bus", WARN, "atspi_bus_missing",
                          "no session bus in the environment; AT-SPI trees may be empty",
                          "start Savvy inside the desktop session")
    if display and wayland:
        candidates = ("xdotool", "ydotool")
    else:
        candidates = ("xdotool",) if display else ("ydotool",)
    found = next((tool for tool in candidates if which(tool)), None)
    if found:
        tool_check = CheckResult("input_tool", PASS, "input_tool_present", f"{found} is available")
    else:
        tool_check = CheckResult("input_tool", FAIL, "input_tool_missing",
                                 f"{' or '.join(candidates)} is not on PATH",
                                 f"install {' or '.join(candidates)} or add it to PATH")
    return [session, bus, tool_check]


def _check_windows_session(env: Mapping[str, str]) -> list[CheckResult]:
    session_name = env.get("SESSIONNAME", "")
    if session_name.lower() == "services":
        session = CheckResult("desktop_session", FAIL, "non_interactive_session",
                              "this process runs in a non-interactive service session",
                              "start Savvy in the signed-in desktop session")
    else:
        session = CheckResult("desktop_session", PASS, "desktop_session_ok",
                              f"session {session_name!r}" if session_name else "desktop session")
    if env.get("USERPROFILE"):
        profile = CheckResult("user_profile", PASS, "user_profile_ok", "user profile present")
    else:
        profile = CheckResult("user_profile", WARN, "user_profile_missing",
                              "USERPROFILE is not set", "run as a desktop user")
    return [session, profile]


def run_preflight(*, platform: str | None = None, env: Mapping[str, str] | None = None,
                  capability_probe: Callable[[str], object] | None = None,
                  screen_probe: Callable[[str], bool | None] | None = None,
                  which: Callable[[str], str | None] | None = None) -> PreflightReport:
    """Run the per-OS checks with injectable probes (safe on any host)."""
    name = _normalise_platform(platform if platform is not None else sys.platform)
    environment = dict(os.environ if env is None else env)
    finder = shutil.which if which is None else which
    probe = capability_probe or (lambda p: probe_capability(p, env=environment, which=finder))

    def default_screen(p: str) -> bool | None:
        if p == "macos":
            return _macos_screen_recording()
        if p == "windows":
            return bool(finder("powershell") or finder("pwsh"))
        return None

    screen = screen_probe or default_screen
    checks: list[CheckResult] = [_check_platform(name)]
    if name not in PLATFORMS:
        return PreflightReport(name, tuple(checks))
    checks.append(_check_input(name, probe))
    checks.append(_check_screen(name, screen))
    if name == "linux":
        checks.extend(_check_linux_session(environment, finder))
    elif name == "windows":
        checks.extend(_check_windows_session(environment))
    return PreflightReport(name, tuple(checks))


def format_report(report: PreflightReport) -> str:
    lines = [f"preflight: {report.platform}: {'READY' if report.ready else 'NOT READY'}"]
    for check in report.checks:
        lines.append(f"  [{check.status}] {check.name}: {check.detail} ({check.code})")
        if check.fix:
            lines.append(f"         fix: {check.fix}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="savvy preflight",
        description="Check OS permissions and prerequisites for a live Savvy run.")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    report = run_preflight()
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(format_report(report))
    return 0 if report.ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
