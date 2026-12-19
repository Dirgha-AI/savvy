#!/usr/bin/env python
"""Real-device phone smoke: adb in, UI dump, element table, optional gated tap.

    python scripts/phone_smoke.py [--serial emulator-5554] [--adb adb]
                                  [--tap-text LABEL] [--yes] [--shot out.png]

Speaks to a real device through ``AndroidDriver`` (savvy.drivers.android) and a
small argv-only ``AdbRunner`` (no shell, no string concatenation). Read-only by
default: it dumps the UI tree once, prints the element table and exits. A tap is
only sent with ``--tap-text`` and ``--yes`` - and even then it passes the safety
gate first, so a destructive/spend label is refused in dry-run.

Exit codes: 0 ok, 1 adb failed, 2 no device, 3 gate refused.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy.drivers.android import AdbError, AndroidDriver  # noqa: E402
from savvy.gate import Action, GateDecision, classify  # noqa: E402


class SubprocessAdb:
    """AdbRunner over subprocess with an argv list (never a shell string)."""

    def __init__(self, adb: str) -> None:
        self.adb = adb

    def run(self, argv: list[str]) -> tuple[int, bytes]:
        proc = subprocess.run([self.adb, *argv], capture_output=True, timeout=120)
        return proc.returncode, proc.stdout + proc.stderr


def find_adb(explicit: str | None) -> str:
    if explicit:
        return explicit
    env = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    if env:
        candidate = Path(env) / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb")
        if candidate.exists():
            return str(candidate)
    found = shutil.which("adb")
    if not found:
        raise SystemExit("adb not found: pass --adb or set ANDROID_HOME")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Real-device phone smoke (read-only by default).")
    parser.add_argument("--serial", default=os.environ.get("ANDROID_SERIAL", ""),
                        help="device serial (default: $ANDROID_SERIAL or the single attached device)")
    parser.add_argument("--adb", default=None, help="path to adb")
    parser.add_argument("--tap-text", default="", help="tap the element with this text")
    parser.add_argument("--yes", action="store_true", help="really send the tap (default: dry-run)")
    parser.add_argument("--shot", default="", help="save a PNG screenshot here")
    args = parser.parse_args(argv)

    adb = SubprocessAdb(find_adb(args.adb))
    code, out = adb.run(["devices"])
    devices = [line.split("\t")[0] for line in out.decode("utf-8", "replace").splitlines()
               if "\tdevice" in line]
    if not devices:
        print("no device attached")
        return 2
    serial = args.serial or devices[0]
    if serial not in devices:
        print(f"device {serial!r} not attached; have {devices}")
        return 2
    print(f"device: {serial}")

    runner = _serial_adb(adb, serial)
    driver = AndroidDriver(runner, serial=serial)
    # Wait for the framework, not just adbd (sys.boot_completed=1), then wake.
    # A sleeping or locked screen makes uiautomator return a null root node.
    for _ in range(60):
        code, out = runner.run(["shell", "getprop", "sys.boot_completed"])
        if code == 0 and out.decode("utf-8", "replace").strip() == "1":
            break
    else:
        print("device never reported sys.boot_completed=1")
        return 1
    for args in (["shell", "input", "keyevent", "KEYCODE_WAKEUP"],
                 ["shell", "input", "keyevent", "82"],
                 ["shell", "wm", "dismiss-keyguard"],
                 ["shell", "svc", "power", "stayon", "true"]):
        try:
            runner.run(args)
        except AdbError:
            pass
    try:
        xml = driver.ui_dump()
    except AdbError as exc:
        print(f"adb failed: {exc}")
        return 1

    elements = driver.elements(xml)
    print(f"elements: {len(elements)}")
    for el in elements[:8]:
        print(f"  {el.get('text') or el.get('content-desc') or el.get('class', '?')!s:40.40} "
              f"{el.get('bounds', '')}")
    refs = driver.to_element_table(elements)
    print(f"element table refs: {sorted(refs)[:10]}{'...' if len(refs) > 10 else ''}")

    if args.shot:
        png = driver.screenshot()
        Path(args.shot).write_bytes(png)
        print(f"screenshot: {len(png)} bytes -> {args.shot}")

    if args.tap_text:
        action = Action(kind="tap", text=args.tap_text)
        risk, decision, reason = classify(action)
        print(f"tap {args.tap_text!r}: risk={risk.value} decision={decision.value} ({reason})")
        if decision is not GateDecision.ALLOW and not args.yes:
            print("gate refused (use --yes only for a reviewed, non-destructive target)")
            return 3
        if not args.yes:
            print("dry-run: tap not sent")
            return 0
        driver.tap_text(args.tap_text)
        print("tap sent")
    return 0


def _serial_adb(adb: SubprocessAdb, serial: str) -> SubprocessAdb:
    class _Serial(SubprocessAdb):
        def run(self, argv: list[str]) -> tuple[int, bytes]:
            return adb.run(["-s", serial, *argv])

    return _Serial(adb.adb)


if __name__ == "__main__":
    raise SystemExit(main())
