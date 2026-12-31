"""Live acceptance gate: real OS input + perception on a real desktop.

Reads the accessibility tree, injects real OS input, reads the state change
back, receipts every check (hash-chained digests) and exits non-zero unless
all passed. Linux: GTK fixture + AT-SPI + xdotool/ydotool; Windows/macOS: the
UIA, Chrome CDP and AX acceptance scripts. Dry-run by default; ``--live`` runs.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .os_input import OsInputError, create_os_adapter
from .preflight import run_preflight
from .receipts import ReceiptLog, verify

PASS, FAIL, SKIP = "pass", "fail", "skip"
DEFAULT_TIMEOUT_S = 25.0
POLL_INTERVAL_S = 0.25

FIXTURE_TITLE = "AT-SPI Acceptance Fixture"
FIXTURE_LABEL = "Hello from AT-SPI"
FIXTURE_BUTTON = "Press Me"
FIXTURE_CHECK = "A checkbox"
FIXTURE_CLICKED = "Button clicked"
FIXTURE_ENTRY_TEXT = "savvy live gate"
FIXTURE_TYPED = f"Entry: {FIXTURE_ENTRY_TEXT}"
FIXTURE_CONTROLS = (FIXTURE_TITLE, FIXTURE_LABEL, FIXTURE_BUTTON, FIXTURE_CHECK)

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
# Perception here is the accessibility tree, not pixels: a screen-capture
# grant is not exercised by this gate, so that preflight blocker is advisory.
_ADVISORY = frozenset({"screen_capture"})


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    code: str
    detail: str = ""
    evidence: str = ""

    def to_dict(self) -> dict:
        return {"name": self.name, "status": self.status, "code": self.code,
                "detail": self.detail, "evidence": self.evidence}


@dataclass(frozen=True)
class GateReport:
    platform: str
    checks: tuple[Check, ...]
    receipts: str = ""

    @property
    def passed(self) -> bool:
        return (bool(self.checks)
                and all(c.status != FAIL for c in self.checks)
                and any(c.status == PASS for c in self.checks))

    def to_dict(self) -> dict:
        return {"platform": self.platform, "passed": self.passed,
                "receipts": self.receipts,
                "checks": [c.to_dict() for c in self.checks]}


def _named(name: str, step: Callable[[], Check]) -> Callable[[], Check]:
    def wrapped() -> Check:
        return step()

    wrapped.__name__ = name
    return wrapped


def _digest(value: object) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), default=list)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _file_digest(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def platform_name(name: str | None = None) -> str:
    raw = str(name if name is not None else sys.platform).strip().lower()
    return {"darwin": "macos", "win32": "windows"}.get(raw, raw)


def preflight_step(platform: str, preflight: Callable[..., object] | None = None
                   ) -> Callable[[], Check]:
    probe = preflight or run_preflight

    def step() -> Check:
        report = probe(platform=platform)
        blockers = [c for c in report.blockers if c.name not in _ADVISORY]
        advisory = [c.code for c in report.blockers if c.name in _ADVISORY]
        evidence = _digest(report.to_dict())
        if blockers:
            return Check("preflight", FAIL, "preflight_blocked",
                         "blocked: " + ", ".join(c.code for c in blockers), evidence)
        detail = "OS preflight ready" + (f" (advisory: {', '.join(advisory)})"
                                         if advisory else "")
        return Check("preflight", PASS, "preflight_ready", detail, evidence)

    return _named("preflight", step)


def screen_step(platform: str, *, capture: Callable[..., object] | None = None,
                width: int = 320, height: int = 180) -> Callable[[], Check]:
    """Capture one live full-screen frame and check its size and content digest."""
    from .drivers import screen as screen_driver

    def step() -> Check:
        grab = capture or (
            lambda w, h: screen_driver.capture_with(w, h, platform=platform, gate=False))
        try:
            result = grab(width, height)
        except Exception as exc:
            return Check("perceive_screen", FAIL, "screen_capture_failed",
                         f"{type(exc).__name__}: {exc}"[:200])
        frame = getattr(result, "frame", result)
        tool = getattr(result, "tool", "injected")
        if not isinstance(frame, (bytes, bytearray)) or len(frame) != width * height:
            size = len(frame) if isinstance(frame, (bytes, bytearray)) else -1
            return Check("perceive_screen", FAIL, "screen_capture_failed",
                         f"expected {width * height} gray bytes, got {size}")
        distinct = len(set(frame))
        if distinct < 2:
            return Check("perceive_screen", FAIL, "screen_capture_blank",
                         "captured frame is a single flat value")
        digest = hashlib.sha256(bytes(frame)).hexdigest()
        return Check("perceive_screen", PASS, "screen_capture_ok",
                     f"{width}x{height} gray frame via {tool}; "
                     f"{distinct} distinct values", digest)

    return _named("perceive_screen", step)


def _spawn_fixture(seconds: int, script: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, str(script), "--seconds", str(seconds)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _atspi_elements() -> list:
    """One live AT-SPI walk through scripts/atspi_smoke.py, parsed by the driver."""
    from .drivers.atspi import parse_atspi_dump, to_elements

    with tempfile.TemporaryDirectory() as tmp:
        dump_path = Path(tmp) / "dump.json"
        argv = [sys.executable, str(_SCRIPTS / "atspi_smoke.py"),
                "--live", "--save", str(dump_path), "--limit", "0"]
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30,
                              check=False)
        if proc.returncode != 0 or not dump_path.is_file():
            detail = (proc.stderr or proc.stdout or "live AT-SPI dump failed").strip()
            raise RuntimeError(detail.splitlines()[-1][:200])
        return to_elements(parse_atspi_dump(json.loads(dump_path.read_text("utf-8"))))


def _by_name(elements, name: str, role: str | None = None):
    target = name.strip().casefold()
    for element in elements:
        if element.name.strip().casefold() != target:
            continue
        if role is not None and element.role != role:
            continue
        if element.bounds and element.bounds[2] > 0 and element.bounds[3] > 0:
            return element
    return None


def _first_input(elements):
    return next((e for e in elements if e.role == "input"
                 and e.bounds and e.bounds[2] > 0), None)


def _centre(element) -> tuple[int, int]:
    x, y, w, h = element.bounds
    return int(x + w // 2), int(y + h // 2)


def _tree_digest(elements) -> str:
    return _digest([(e.role, e.name, list(e.bounds) if e.bounds else None)
                    for e in elements])


class LinuxDesktop:
    def __init__(self, *, timeout: float = DEFAULT_TIMEOUT_S, fixture_seconds: int = 60,
                 spawn=None, elements=None, adapter=None, preflight=None,
                 sleep=time.sleep, clock=time.monotonic):
        self.timeout = float(timeout)
        self.fixture_seconds = int(fixture_seconds)
        self._spawn = spawn or (lambda seconds: _spawn_fixture(
            seconds, _SCRIPTS / "gtk_fixture.py"))
        self._elements = elements or _atspi_elements
        self._adapter, self._preflight = adapter, preflight
        self._sleep, self._clock = sleep, clock
        self._proc = None

    def steps(self) -> list[Callable[[], Check]]:
        return [preflight_step("linux", self._preflight),
                _named("perceive_atspi", self.perceive), _named("input_click", self.click),
                _named("input_type", self.type), _named("fixture_cleanup", self.close)]

    def _wait(self, predicate, what: str) -> list:
        deadline = self._clock() + self.timeout
        while True:
            elements = list(self._elements())
            if predicate(elements):
                return elements
            if self._clock() >= deadline:
                raise TimeoutError(f"waited {self.timeout:.0f}s for {what}")
            self._sleep(POLL_INTERVAL_S)

    def perceive(self) -> Check:
        if self._proc is None:
            self._proc = self._spawn(self.fixture_seconds)

        def ready(elements):
            names = {e.name.strip().casefold() for e in elements}
            return all(name.casefold() in names for name in FIXTURE_CONTROLS)

        try:
            elements = self._wait(ready, "the AT-SPI fixture controls")
        except TimeoutError as exc:
            return Check("perceive_atspi", FAIL, "perception_missing", str(exc))
        return Check("perceive_atspi", PASS, "perceive_ok",
                     f"{len(elements)} visible elements; fixture controls present",
                     _tree_digest(elements))

    def click(self) -> Check:
        return self._roundtrip(
            "input_click", "input_click_verified",
            lambda items: _by_name(items, FIXTURE_BUTTON, "button"),
            lambda adapter, button: adapter.click(*_centre(button)),
            lambda items: _by_name(items, FIXTURE_CLICKED) is not None,
            f"real click read back as {FIXTURE_CLICKED!r}")

    def type(self) -> Check:
        def act(adapter, entry):
            adapter.click(*_centre(entry))
            adapter.type_text(FIXTURE_ENTRY_TEXT)

        return self._roundtrip(
            "input_type", "input_type_verified", _first_input, act,
            lambda items: _by_name(items, FIXTURE_TYPED) is not None,
            f"typed {FIXTURE_ENTRY_TEXT!r} read back as {FIXTURE_TYPED!r}")

    def _roundtrip(self, name, verified, find, act, expect, detail) -> Check:
        try:
            elements = self._wait(lambda items: find(items) is not None,
                                  f"the {name} target")
            adapter = self._adapter or create_os_adapter("linux")
            act(adapter, find(elements))
            after = self._wait(lambda items: expect(items), f"the {name} readback")
        except OsInputError as exc:
            return Check(name, FAIL, "input_unavailable", str(exc))
        except TimeoutError as exc:
            return Check(name, FAIL, f"{name}_unverified", str(exc))
        return Check(name, PASS, verified, detail, _tree_digest(after))

    def close(self) -> Check:
        proc, self._proc = self._proc, None
        if proc is None:
            return Check("fixture_cleanup", PASS, "fixture_stopped", "no fixture started")
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except OSError as exc:
            return Check("fixture_cleanup", FAIL, "fixture_cleanup_failed", str(exc))
        return Check("fixture_cleanup", PASS, "fixture_stopped", "GTK fixture terminated")


def _script_step(name: str, argv: list[str], out_dir: Path, evidence: str,
                 run=subprocess.run, timeout: float = 600.0) -> Callable[[], Check]:
    def step() -> Check:
        out_dir.mkdir(parents=True, exist_ok=True)
        proc = run(argv, cwd=str(_SCRIPTS.parent), capture_output=True,
                   text=True, timeout=timeout, check=False)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            return Check(name, FAIL, "acceptance_failed",
                         detail[-1][:200] if detail else f"exit {proc.returncode}")
        digest = _file_digest(out_dir / evidence)
        if not digest:
            return Check(name, FAIL, "evidence_missing", f"{evidence} was not written")
        return Check(name, PASS, "acceptance_passed", f"evidence: {evidence}", digest)

    return _named(name, step)


def windows_steps(out_dir: Path, *, run=subprocess.run,
                  python: str = sys.executable) -> list[Callable[[], Check]]:
    steps = []
    for name, script, evidence in (
        ("windows_uia", "windows_uia_acceptance.py", "uia-after-click.json"),
        ("windows_browser", "windows_browser_acceptance.py", "dom-snapshot.json"),
    ):
        out = Path(out_dir) / name
        steps.append(_script_step(
            name, [python, str(_SCRIPTS / script), "--out", str(out)], out,
            evidence, run=run))
    return steps


def macos_steps(out_dir: Path, *, run=subprocess.run) -> list[Callable[[], Check]]:
    out = Path(out_dir) / "macos_ax"
    return [_script_step(
        "macos_ax_input", ["bash", str(_SCRIPTS / "macos_ax_acceptance.sh"), str(out)],
        out, "ax-after-input.json", run=run)]


def steps_for(platform: str, out_dir: Path, *, timeout: float = DEFAULT_TIMEOUT_S,
              run=subprocess.run, browser: bool = False) -> list[Callable[[], Check]]:
    if platform == "linux":
        steps = LinuxDesktop(timeout=timeout).steps()
        # After perceive_atspi: the fixture window is on screen, so the frame is real.
        steps.insert(2, screen_step("linux"))
    elif platform == "windows":
        steps = [preflight_step("windows"), screen_step("windows"),
                 *windows_steps(out_dir, run=run)]
    elif platform == "macos":
        steps = [preflight_step("macos"), screen_step("macos"),
                 *macos_steps(out_dir, run=run)]
    else:
        steps = []
    if browser:
        from .live_browser import build_steps

        steps = [*steps, *build_steps(timeout=timeout)]
    return steps


def run_gate(platform: str, steps: list[Callable[[], Check]], *,
             receipts_path: Path | None = None) -> GateReport:
    log = ReceiptLog(receipts_path) if receipts_path is not None else None
    checks: list[Check] = []
    short_circuited = False
    for step in steps:
        name = getattr(step, "__name__", "step")
        if short_circuited and not name.endswith("cleanup"):
            check = Check(name, SKIP, "skipped_after_failure",
                          "skipped after an earlier failed check")
        else:
            try:
                check = step()
            except Exception as exc:  # a raising probe is never a pass
                check = Check(name, FAIL, "probe_error",
                              f"{type(exc).__name__}: {exc}"[:240])
            if check.status == FAIL and check.name == "preflight":
                short_circuited = True
        checks.append(check)
        if log is not None:
            log.append("live_gate.check", {"name": check.name, "status": check.status,
                                           "code": check.code, "evidence": check.evidence,
                                           "platform": platform})
    if receipts_path is not None:
        ok, message = verify(receipts_path)
        checks.append(Check("receipts", PASS if ok else FAIL,
                            "receipts_verified" if ok else "receipts_broken", message))
    return GateReport(platform, tuple(checks),
                      str(receipts_path) if receipts_path is not None else "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="savvy live-gate", description="Live OS input + perception acceptance gate.")
    parser.add_argument("--live", action="store_true",
                        help="run the real OS probes (default: list the checks only)")
    parser.add_argument("--out", type=Path, default=Path(tempfile.gettempdir()) / "savvy-live-gate",
                        help="directory for report.json and evidence")
    parser.add_argument("--receipts", type=Path, help="receipts path (default <out>/receipts.jsonl)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S,
                        help="seconds to wait for each UI state")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--browser", action="store_true",
                        help="also run the live Chrome CDP browser checks")
    args = parser.parse_args(argv)

    platform = platform_name()
    out_dir = Path(args.out)
    steps = steps_for(platform, out_dir, timeout=args.timeout, browser=args.browser)
    if not args.live:
        print(f"live gate: {platform}: dry run (pass --live to run)")
        for step in steps:
            print(f"  - {getattr(step, '__name__', 'step')}")
        if not steps:
            print(f"  no live checks for platform {platform!r}")
        return 0

    out_dir.mkdir(parents=True, exist_ok=True)
    receipts_path = Path(args.receipts) if args.receipts else out_dir / "receipts.jsonl"
    report = run_gate(platform, steps, receipts_path=receipts_path)
    (out_dir / "report.json").write_text(json.dumps(report.to_dict()) + "\n", encoding="utf-8")
    verdict = "PASSED" if report.passed else "FAILED"
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(f"live gate: {report.platform}: {verdict}")
        for check in report.checks:
            print(f"  [{check.status}] {check.name}: {check.detail} ({check.code})")
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
