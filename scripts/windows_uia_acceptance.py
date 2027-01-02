#!/usr/bin/env python
"""Windows UIA live acceptance: WinForms fixture -> live UIA dump -> Savvy driver.

Starts scripts/windows_uia_fixture.ps1, polls the live UI Automation tree via
savvy.drivers.uia, clicks "Press Me" through Savvy's SendInput layer and waits
for "Button clicked" inside the fixture window. CI / throwaway hosts only: it
moves the real mouse cursor over the TopMost fixture window.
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
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))
from a11y_observer_acceptance import verify_observer  # noqa: E402
from savvy.a11y_live import LiveA11y  # noqa: E402

from savvy.drivers.uia import dump_text, find, parse_dump  # noqa: E402

FIXTURE = ROOT / "scripts" / "windows_uia_fixture.ps1"
WINDOW_TITLE = "Savvy UIA Acceptance Fixture"
EXPECTED = (WINDOW_TITLE, "Hello from Windows UIA", "Press Me", "A checkbox")
CLICKED_TEXT = "Button clicked"
DEFAULT_POLL_SECONDS = 45


def _start_fixture(seconds: int) -> subprocess.Popen:
    return subprocess.Popen(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-STA",
         "-WindowStyle", "Hidden", "-File", str(FIXTURE), "-Seconds", str(seconds)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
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


def _fixture_elements(elements: list[dict]) -> list[dict]:
    """Elements inside the fixture window's bounds; [] when the window is absent."""
    window = find(elements, WINDOW_TITLE, role="Window")
    if window is None:
        return []
    wx, wy, ww, wh = window["bounds"]
    if ww <= 0 or wh <= 0:
        return []
    return [e for e in elements
            if e["bounds"][2] > 0 and e["bounds"][3] > 0
            and e["bounds"][0] >= wx and e["bounds"][1] >= wy
            and e["bounds"][0] + e["bounds"][2] <= wx + ww
            and e["bounds"][1] + e["bounds"][3] <= wy + wh]


def _missing(elements: list[dict]) -> list[str]:
    names = {e["name"].strip().casefold() for e in _fixture_elements(elements)}
    return [name for name in EXPECTED if name.casefold() not in names]


def _label_clicked(elements: list[dict]) -> bool:
    return any(CLICKED_TEXT in e["name"] for e in _fixture_elements(elements))


def _click_button(elements: list[dict]) -> str:
    button = find(_fixture_elements(elements), "Press Me")
    if not button:
        return "no 'Press Me' control inside the fixture window"
    x, y, w, h = button["bounds"]
    if w <= 0 or h <= 0 or not button.get("enabled") or button.get("offscreen"):
        return f"'Press Me' is not clickable: {button}"
    try:
        from savvy.os_input_win import load_windows_native

        load_windows_native().click(x + w // 2, y + h // 2, "left")
    except OSError as exc:
        return f"SendInput click failed: {exc}"
    return ""


def _poll(name: str, predicate, deadline: float, interval: float,
          state: dict) -> dict | None:
    while time.monotonic() < deadline:
        budget = max(5, min(state["timeout"], int(deadline - time.monotonic()) + 1))
        raw = dump_text(max_depth=state["depth"], timeout_s=budget)
        elements = parse_dump(raw)
        state["raw"] = raw
        state["elements"] = elements
        if predicate(elements):
            print(f"found: {name}")
            return {"elements": elements, "raw": raw}
        time.sleep(interval)
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Live Windows UIA acceptance against scripts/windows_uia_fixture.ps1")
    parser.add_argument("--out", type=Path,
                        default=Path(tempfile.gettempdir()) / "savvy-uia-acceptance",
                        help="directory for the dump and smoke log")
    parser.add_argument("--seconds", type=int, default=120,
                        help="fixture lifetime in seconds (default 120)")
    parser.add_argument("--timeout", type=int, default=DEFAULT_POLL_SECONDS,
                        help=f"seconds per wait step (default {DEFAULT_POLL_SECONDS})")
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

    def fail(message: str) -> int:
        print(f"FAIL: {message}", file=sys.stderr)
        (out_dir / "smoke.txt").write_text(f"FAIL: {message}\n", encoding="utf-8")
        return 1

    proc = None
    state = {"depth": args.depth, "timeout": min(args.timeout, 30),
             "raw": "", "elements": []}
    try:
        print("step 1/5: starting WinForms fixture window")
        proc = _start_fixture(args.seconds)
        print("step 2/5: polling the live UIA tree for the fixture controls")
        found = _poll("fixture controls", lambda els: not _missing(els),
                      time.monotonic() + args.timeout, 1.5, state)
        (out_dir / "uia-dump.json").write_text(state["raw"], encoding="utf-8")
        if not found:
            if proc.poll() is not None:
                err = (proc.stderr.read() or b"").decode("utf-8", "replace")[:200]
                return fail(f"fixture exited {proc.returncode}: {err!r}")
            return fail(f"live UIA dump is missing {_missing(state['elements'])} "
                        f"after {args.timeout}s")
        elements = found["elements"]
        window = find(elements, WINDOW_TITLE, role="Window")
        print(f"step 3/5: PASS observation: {len(elements)} elements; "
              f"window={window['bounds'] if window else None}")

        try:
            live = LiveA11y(platform="windows", env={"SAVVY_LIVE": "1"},
                            max_depth=args.depth, timeout=args.timeout)
            print(json.dumps(verify_observer(live, EXPECTED), sort_keys=True))
        except Exception as exc:
            return fail(f"LiveA11y -> Observer: {exc}")

        if not args.no_click:
            print("step 4/5: clicking 'Press Me' through Savvy SendInput")
            error = _click_button(elements)
            if error:
                return fail(error)
            clicked = _poll("label change after click", _label_clicked,
                            time.monotonic() + args.timeout, 1.0, state)
            (out_dir / "uia-after-click.json").write_text(state["raw"], encoding="utf-8")
            if not clicked:
                return fail(f"label did not change to {CLICKED_TEXT!r} after the click")
            print(f"step 5/5: PASS click: label is now {CLICKED_TEXT!r}")

        summary = "\n".join([
            f"elements: {len(state['elements'])}",
            *(f"#{e['ref']} {e['role']} {e['name']!r} bounds={e['bounds']}"
              for e in state["elements"][:20]),
            "PASS: live Windows UIA acceptance" if not args.no_click
            else "PASS: live Windows UIA observation (--no-click)",
        ])
        (out_dir / "smoke.txt").write_text(summary + "\n", encoding="utf-8")
        print(summary.splitlines()[-1])
        print(f"dump saved at {out_dir / 'uia-dump.json'}")
        return 0
    finally:
        _stop_fixture(proc)


if __name__ == "__main__":
    raise SystemExit(main())
