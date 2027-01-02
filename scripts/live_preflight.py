#!/usr/bin/env python3
"""Live-gate preflight: fail the job when a required binary or display is absent.

The live acceptance gates would otherwise skip themselves when a binary,
display or accessibility bridge is missing and the job would pass with zero
live checks. This preflight runs *before* the gate on every platform and exits
non-zero with one remedy line per missing item.

    python3 scripts/live_preflight.py --platform linux|macos|windows [--json]

Stdlib only; no network, no OS probing beyond the named executables.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Callable, Sequence

PLATFORMS = ("linux", "macos", "windows")


@dataclass(frozen=True)
class Probe:
    """One required prerequisite: an executable, an import or a command."""

    name: str
    kind: str  # "which" | "import" | "command"
    targets: tuple[str, ...]
    remedy: str


@dataclass(frozen=True)
class ProbeResult:
    name: str
    ok: bool
    detail: str
    remedy: str = ""

    def to_dict(self) -> dict:
        return {"name": self.name, "ok": self.ok, "detail": self.detail,
                "remedy": self.remedy}


_CHROME_PATHS = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
)

PROBES: dict[str, tuple[Probe, ...]] = {
    "linux": (
        Probe("xvfb", "which", ("Xvfb",),
              "sudo apt-get install -y xvfb"),
        Probe("xdotool", "which", ("xdotool",),
              "sudo apt-get install -y xdotool"),
        Probe("dbus", "which", ("dbus-run-session",),
              "sudo apt-get install -y dbus dbus-x11"),
        Probe("at_spi", "import", ("gi",),
              "sudo apt-get install -y python3-gi gir1.2-atspi-2.0"),
    ),
    "macos": (
        Probe("osascript", "which", ("osascript",),
              "macOS ships osascript; grant Accessibility (TCC) to the runner shell"),
        Probe("python3", "which", ("python3",),
              "install the Xcode command line tools (python3)"),
    ),
    "windows": (
        Probe("powershell", "which", ("powershell", "pwsh"),
              "windows-latest ships PowerShell; ensure it is on PATH"),
        Probe("chrome", "which", ("google-chrome", "chrome", "chromium", *_CHROME_PATHS),
              "install Google Chrome or set CHROME_PATH"),
        Probe("uiautomation", "command",
              ("powershell", "-NoProfile", "-Command",
               "Add-Type -AssemblyName UIAutomationClient; Write-Output ok"),
              "enable the .NET UIAutomationClient assembly in Windows PowerShell"),
    ),
}


def probes_for(platform: str) -> tuple[Probe, ...]:
    if platform not in PROBES:
        raise ValueError(f"unknown platform {platform!r}: expected one of {PLATFORMS}")
    return PROBES[platform]


def _default_runner(argv: Sequence[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(list(argv), capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, f"{type(exc).__name__}: {exc}"
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _importable(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def run_checks(
    platform: str,
    *,
    which: Callable[[str], str | None] = shutil.which,
    importer: Callable[[str], bool] = _importable,
    runner: Callable[[Sequence[str]], tuple[int, str]] = _default_runner,
) -> list[ProbeResult]:
    """Every prerequisite for ``platform``; a check that cannot run is a fail."""
    results: list[ProbeResult] = []
    for probe in probes_for(platform):
        if probe.kind == "which":
            found = next((t for t in probe.targets if which(t)), "")
            results.append(ProbeResult(
                probe.name, bool(found),
                found or f"{probe.targets[0]} not found on PATH",
                "" if found else probe.remedy))
        elif probe.kind == "import":
            module = probe.targets[0]
            ok = bool(importer(module))
            results.append(ProbeResult(
                probe.name, ok,
                f"python module {module} importable" if ok
                else f"python module {module} is not importable",
                "" if ok else probe.remedy))
        elif probe.kind == "command":
            code, output = runner(probe.targets)
            ok = code == 0 and "ok" in output.lower()
            results.append(ProbeResult(
                probe.name, ok,
                f"{probe.targets[0]} command ok" if ok
                else f"{probe.targets[0]} command failed (exit {code})",
                "" if ok else probe.remedy))
        else:  # pragma: no cover - guards a typo in PROBES
            raise ValueError(f"unknown probe kind {probe.kind!r}")
    return results


def main(argv: list[str] | None = None, **checks) -> int:
    parser = argparse.ArgumentParser(description="Live-gate preflight checks.")
    parser.add_argument("--platform", required=True)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    platform = str(args.platform).strip().lower()
    if platform not in PLATFORMS:
        print(f"live-preflight: unsupported platform {platform!r}", file=sys.stderr)
        return 2
    results = run_checks(platform, **checks)
    failed = [r for r in results if not r.ok]
    if args.json:
        print(json.dumps({"platform": platform, "passed": not failed,
                          "checks": [r.to_dict() for r in results]}, indent=2))
    else:
        verdict = "PASSED" if not failed else "FAILED"
        print(f"live-preflight: {platform}: {verdict} "
              f"({len(results) - len(failed)}/{len(results)} checks)")
        for result in failed:
            print(f"  [fail] {result.name}: {result.detail}", file=sys.stderr)
            print(f"         fix: {result.remedy}", file=sys.stderr)
    if failed:
        print(f"live-preflight: {platform}: refusing to run the gate with "
              f"{len(failed)} missing prerequisite(s); live checks would skip",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
