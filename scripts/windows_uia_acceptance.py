#!/usr/bin/env python
"""Windows UIA live acceptance: WinForms fixture -> live UIA dump -> Savvy driver.

Runs only on Windows. Starts scripts/windows_uia_fixture.ps1 (a real WinForms
window), polls the live UI Automation tree through ``savvy.drivers.uia`` until
the fixture's controls appear, saves the raw dump, then clicks "Press Me"
through Savvy's Windows SendInput layer and waits for "Button clicked".

CI / THROWAWAY HOSTS ONLY: it moves the real mouse cursor over the fixture
window (which is TopMost). Usage:
    python scripts/windows_uia_acceptance.py [--out DIR] [--no-click]
"""
from __future__ import annotations

import argparse
import json
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from savvy.drivers.uia import dump_text, find, parse_dump  # noqa: E402

FIXTURE = ROOT / "scripts" / "windows_uia_fixture.ps1"
WINDOW_TITLE = "Savvy UIA Acceptance Fixture"
EXPECTED = (
    WINDOW_TITLE,
    "Hello from Windows UIA",
    "Press Me",
    "A checkbox",
)
CLICKED_TEXT = "Button clicked"
DEFAULT_POLL_SECONDS = 45


def _start_fixture(seconds: int) -> subprocess.Popen:
    return subprocess.Popen(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-STA",
         "-WindowStyle", "Hidden", "-File", str(FIXTURE), "-Seconds", str(seconds)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _stop_fixture(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
    except OSError:
        pass


def _poll(name: str, predicate, deadline: float, interval: float,
          state: dict) -> dict | None:
    while time.monotonic() < deadline:
        raw = dump_text(max_depth=state["depth"], timeout_s=state["timeout"])
        elements = parse_dump(raw)
        state["raw"] = raw
        state["elements"] = elements
        if predicate(elements, raw):
            print(f"found: {name}")
            return {"elements": elements, "raw": raw}
        time.sleep(interval)
    return None


def _missing(elements: list[dict]) -> list[str]:
    text = json.dumps(elements)
    return [name for name in EXPECTED if name not in text]


def _click_button(elements: list[dict]) -> str:
    button = find(elements, "Press Me", role="Button") or find(elements, "Press Me")
    if not button:
        return "no 'Press Me' button in the live UIA dump"
    x, y, w, h = button["bounds"]
    if w <= 0 or h <= 0:
        return f"'Press Me' has no clickable bounds: {button['bounds']}"
    from savvy.os_input_win import load_windows_native

    load_windows_native().click(x + w // 2, y + h // 2, "left")
    return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Live Windows UIA acceptance against scripts/windows_uia_fixture.ps1")
    parser.add_argument("--out", type=Path,
                        default=Path(tempfile.gettempdir()) / "savvy-uia-acceptance",
                        help="directory for the dump and smoke log")
    parser.add_argument("--seconds", type=int, default=120,
                        help="fixture lifetime in seconds (default 120)")
    parser.add_argument("--timeout", type=int, default=DEFAULT_POLL_SECONDS,
                        help=f"seconds to wait for the fixture (default {DEFAULT_POLL_SECONDS})")
    parser.add_argument("--depth", type=int, default=4, help="UIA walk depth cap")
    parser.add_argument("--no-click", action="store_true",
                        help="observe only; skip the real SendInput click")
    args = parser.parse_args(argv)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    if platform.system() != "Windows":
        print("live UIA acceptance needs Windows (got %s)" % platform.system(),
              file=sys.stderr)
        return 2

    proc = None
    state = {"depth": args.depth, "timeout": 30, "raw": "", "elements": []}
    try:
        print("step 1/5: starting WinForms fixture window")
        proc = _start_fixture(args.seconds)
        deadline = time.monotonic() + args.timeout
        print("step 2/5: polling the live UIA tree for the fixture controls")
        found = _poll("fixture controls", lambda els, raw: not _missing(els),
                      deadline, 1.5, state)
        (out_dir / "uia-dump.json").write_text(state["raw"], encoding="utf-8")
        if not found:
            missing = _missing(state["elements"])
            print(f"FAIL: live UIA dump is missing {missing} after {args.timeout}s",
                  file=sys.stderr)
            (out_dir / "smoke.txt").write_text(
                f"FAIL: missing {missing}\n", encoding="utf-8")
            return 1
        elements = found["elements"]
        window = find(elements, WINDOW_TITLE, role="Window")
        print(f"step 3/5: PASS observation: {len(elements)} elements; "
              f"window={window['bounds'] if window else None}")

        if not args.no_click:
            print("step 4/5: clicking 'Press Me' through Savvy SendInput")
            error = _click_button(elements)
            if error:
                print(f"FAIL: {error}", file=sys.stderr)
                return 1
            clicked = _poll("label change after click",
                            lambda els, raw: CLICKED_TEXT in json.dumps(els),
                            time.monotonic() + 20, 1.0, state)
            (out_dir / "uia-after-click.json").write_text(state["raw"], encoding="utf-8")
            if not clicked:
                print(f"FAIL: label did not change to {CLICKED_TEXT!r} after the click",
                      file=sys.stderr)
                return 1
            print(f"step 5/5: PASS click: label is now {CLICKED_TEXT!r}")

        summary = "\n".join([
            f"elements: {len(elements)}",
            *(f"#{e['ref']} {e['role']} {e['name']!r} bounds={e['bounds']}"
              for e in elements[:20]),
            "PASS: live Windows UIA acceptance",
        ])
        (out_dir / "smoke.txt").write_text(summary + "\n", encoding="utf-8")
        print(summary.splitlines()[-1])
        print(f"dump saved at {out_dir / 'uia-dump.json'}")
        return 0
    finally:
        _stop_fixture(proc)


if __name__ == "__main__":
    raise SystemExit(main())
