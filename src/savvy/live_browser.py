"""Live browser acceptance gate: real Chrome via CDP, receipted like the live gate.

Serves a loopback fixture page, launches Chrome/Chromium with remote debugging,
works the page through Savvy's stdlib CDP transport and ``DomDriver``
(navigate, snapshot, fill, keypress, click), and requires every state change to read back
from the live DOM. Checks are ``live_gate`` steps, so they land in the same
hash-chained receipt log and fail closed on any missing tool, error or absent
readback. Dry-run by default; ``--live`` runs.

Profiles: by default a throwaway temp profile is created and removed on close.
Pass ``--profile DIR`` to reuse a persistent, logged-in profile; that directory
is never deleted and its contents are never recorded in receipts or evidence.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

from .browser_cdp import CdpError, CdpTransport, find_chromium, launch_chromium
from .browser_dom import DomDriver, DomError
from .live_gate import FAIL, PASS, Check, _digest, _named, run_gate

TEXTBOX_NAME = "Savvy name"
BUTTON_NAME = "Press Me"
TYPED = "ada"
PRESSED = TYPED[:-1]
CLICKED = f"clicked:{PRESSED}"
POLL_INTERVAL_S = 0.25
DEFAULT_TIMEOUT_S = 20.0

FIXTURE_HTML = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Savvy Browser Acceptance Fixture</title></head>
<body>
<h1>Savvy Browser Acceptance Fixture</h1>
<label for="name">Savvy name</label>
<input id="name" aria-label="Savvy name">
<button id="go" type="button" aria-label="Press Me">Press Me</button>
<div id="out" role="status">idle</div>
<script>
document.getElementById('go').addEventListener('click', function () {
  document.getElementById('out').textContent =
    'clicked:' + document.getElementById('name').value;
});
</script>
</body>
</html>
"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - stdlib handler name
        if self.path.split("?", 1)[0] not in ("/", "/fixture.html"):
            self.send_error(404)
            return
        body = FIXTURE_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def serve_fixture() -> tuple[ThreadingHTTPServer, int]:
    """Start the loopback fixture server; returns (server, port)."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, int(server.server_address[1])


def _find(elements: list[dict], name: str, role: str | None = None) -> dict | None:
    wanted = name.strip().casefold()
    for element in elements:
        if str(element.get("name", "")).strip().casefold() != wanted:
            continue
        if role is not None and element.get("role") != role:
            continue
        return element
    return None


def _has_text(elements: list[dict], needle: str) -> bool:
    wanted = needle.casefold()
    return any(wanted in str(el.get("name", "")).casefold()
               or wanted in str(el.get("value", "")).casefold()
               for el in elements)


class LiveBrowser:
    """One live Chrome session behind the gate; steps are lazy and self-cleaning."""

    def __init__(self, *, binary: str | None = None, headless: bool = True,
                 profile_dir: str | None = None, timeout: float = DEFAULT_TIMEOUT_S,
                 launcher: Callable[..., object] = launch_chromium,
                 transport_factory: Callable[[object], object] | None = None,
                 serve: Callable[[], tuple[object, int]] = serve_fixture,
                 finder: Callable[[], str | None] = find_chromium,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.binary = binary
        self.headless = bool(headless)
        self.profile_dir = profile_dir
        self.timeout = float(timeout)
        self._launcher, self._serve, self._finder = launcher, serve, finder
        self._transport_factory = transport_factory or (
            lambda proc: CdpTransport(port=proc.port, timeout=self.timeout))
        self._sleep, self._clock = sleep, clock
        self._server = None
        self._proc = None
        self._cdp = None
        self._dom: DomDriver | None = None
        self.url = ""

    def steps(self) -> list[Callable[[], Check]]:
        return [
            _named("browser_launch", self.launch),
            _named("browser_perceive", self.perceive),
            _named("browser_fill", self.fill),
            _named("browser_press", self.press),
            _named("browser_click", self.click),
            _named("browser_cleanup", self.close),
        ]

    def _wait(self, predicate: Callable[[list[dict]], bool], what: str) -> list[dict]:
        assert self._dom is not None
        deadline = self._clock() + self.timeout
        while True:
            elements = self._dom.snapshot()
            if predicate(elements):
                return elements
            if self._clock() >= deadline:
                raise TimeoutError(f"waited {self.timeout:.0f}s for {what}")
            self._sleep(POLL_INTERVAL_S)

    def launch(self) -> Check:
        binary = self.binary or self._finder()
        if not binary:
            return Check("browser_launch", FAIL, "browser_missing",
                         "no Chrome/Chromium binary found; set SAVVY_CHROMIUM or install chromium")
        try:
            self._server, port = self._serve()
            self.url = f"http://127.0.0.1:{port}/fixture.html"
            self._proc = self._launcher(
                binary, headless=self.headless, profile_dir=self.profile_dir,
                timeout=30.0)
            self._cdp = self._transport_factory(self._proc)
            self._dom = DomDriver(self._cdp)
            self._dom._call("navigate", {"url": self.url})
        except (CdpError, DomError, OSError, ValueError) as exc:
            self.close()
            return Check("browser_launch", FAIL, "browser_launch_failed",
                         f"{type(exc).__name__}: {exc}"[:200])
        kind = "persistent" if self.profile_dir else "ephemeral"
        evidence = _digest({"headless": self.headless, "profile_kind": kind,
                            "binary": Path(binary).name})
        return Check("browser_launch", PASS, "browser_launched",
                     f"{Path(binary).name} on CDP; {kind} profile", evidence)

    def _unavailable(self, name: str, code: str) -> Check | None:
        if self._dom is not None:
            return None
        return Check(name, FAIL, code, "Chrome was not launched; run browser_launch first")

    def perceive(self) -> Check:
        missing = self._unavailable("browser_perceive", "browser_unavailable")
        if missing is not None:
            return missing

        def ready(elements: list[dict]) -> bool:
            return (_find(elements, TEXTBOX_NAME, "textbox") is not None
                    and _find(elements, BUTTON_NAME, "button") is not None)

        try:
            elements = self._wait(ready, "the fixture DOM controls")
        except (TimeoutError, CdpError, DomError) as exc:
            return Check("browser_perceive", FAIL, "dom_perception_failed", str(exc)[:200])
        return Check("browser_perceive", PASS, "dom_perceive_ok",
                     f"{len(elements)} DOM elements; fixture controls present",
                     _digest(elements))

    def fill(self) -> Check:
        missing = self._unavailable("browser_fill", "browser_fill_unverified")
        if missing is not None:
            return missing
        try:
            elements = self._wait(
                lambda els: _find(els, TEXTBOX_NAME, "textbox") is not None,
                "the fixture textbox")
            textbox = _find(elements, TEXTBOX_NAME, "textbox")
            assert textbox is not None
            assert self._dom is not None
            self._dom.fill(textbox["ref"], TYPED)
            after = self._dom.snapshot()
        except (TimeoutError, CdpError, DomError) as exc:
            return Check("browser_fill", FAIL, "browser_fill_unverified", str(exc)[:200])
        filled = _find(after, TEXTBOX_NAME, "textbox")
        if filled is None or filled.get("value") != TYPED:
            return Check("browser_fill", FAIL, "browser_fill_unverified",
                         f"textbox did not read back {TYPED!r}")
        return Check("browser_fill", PASS, "browser_fill_verified",
                     f"textbox read back {TYPED!r}", _digest(after))

    def press(self) -> Check:
        missing = self._unavailable("browser_press", "browser_press_unverified")
        if missing is not None:
            return missing
        try:
            # Fill focused this input. Editing it through a real CDP key event,
            # rather than Runtime.evaluate, exercises the keyboard input path.
            self._wait(
                lambda els: (_find(els, TEXTBOX_NAME, "textbox") or {}).get("value")
                == TYPED,
                f"the filled fixture value {TYPED!r}")
            assert self._dom is not None
            self._dom.press("Backspace")
            after = self._wait(
                lambda els: (_find(els, TEXTBOX_NAME, "textbox") or {}).get("value")
                == PRESSED,
                f"the edited fixture value {PRESSED!r}")
        except (TimeoutError, CdpError, DomError) as exc:
            return Check("browser_press", FAIL, "browser_press_unverified", str(exc)[:200])
        return Check("browser_press", PASS, "browser_press_verified",
                     f"Backspace changed the textbox to {PRESSED!r}", _digest(after))

    def click(self) -> Check:
        missing = self._unavailable("browser_click", "browser_click_unverified")
        if missing is not None:
            return missing
        try:
            elements = self._wait(
                lambda els: _find(els, BUTTON_NAME, "button") is not None,
                "the fixture button")
            button = _find(elements, BUTTON_NAME, "button")
            assert button is not None
            assert self._dom is not None
            self._dom.click(button["ref"])
            after = self._wait(
                lambda els: _find(els, CLICKED, "status") is not None,
                f"the exact status readback {CLICKED!r}")
        except (TimeoutError, CdpError, DomError) as exc:
            return Check("browser_click", FAIL, "browser_click_unverified", str(exc)[:200])
        return Check("browser_click", PASS, "browser_click_verified",
                     f"DOM read back {CLICKED!r}", _digest(after))

    def close(self) -> Check:
        errors: list[str] = []
        cdp, self._cdp = self._cdp, None
        if cdp is not None:
            try:
                cdp.close()
            except Exception as exc:  # cleanup must still stop the rest
                errors.append(f"cdp: {exc}")
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                proc.close()
            except Exception as exc:
                errors.append(f"chrome: {exc}")
        server, self._server = self._server, None
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception as exc:
                errors.append(f"fixture: {exc}")
        self._dom = None
        if errors:
            return Check("browser_cleanup", FAIL, "browser_cleanup_failed",
                         "; ".join(errors)[:200])
        kind = "persistent profile kept" if self.profile_dir else "ephemeral profile removed"
        return Check("browser_cleanup", PASS, "browser_stopped",
                     f"Chrome, CDP transport and loopback fixture stopped; {kind}")


def build_steps(**kwargs) -> list[Callable[[], Check]]:
    return LiveBrowser(**kwargs).steps()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="savvy live-browser",
        description="Live browser acceptance: real Chrome via CDP behind the gate.")
    parser.add_argument("--live", action="store_true",
                        help="run the real browser probe (default: list the checks only)")
    parser.add_argument("--out", type=Path,
                        default=Path(tempfile.gettempdir()) / "savvy-live-browser",
                        help="directory for report.json and evidence")
    parser.add_argument("--receipts", type=Path,
                        help="receipts path (default <out>/receipts.jsonl)")
    parser.add_argument("--chrome", help="Chrome/Chromium binary override")
    parser.add_argument("--headed", action="store_true", help="run a visible Chrome window")
    parser.add_argument("--profile", help="persistent profile directory (kept after close)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S,
                        help="seconds to wait for each DOM state")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)

    session = LiveBrowser(binary=args.chrome, headless=not args.headed,
                          profile_dir=args.profile, timeout=args.timeout)
    steps = session.steps()
    if not args.live:
        print("live browser: dry run (pass --live to run)")
        for step in steps:
            print(f"  - {getattr(step, '__name__', 'step')}")
        return 0

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    receipts_path = Path(args.receipts) if args.receipts else out_dir / "receipts.jsonl"
    report = run_gate("browser", steps, receipts_path=receipts_path)
    (out_dir / "report.json").write_text(json.dumps(report.to_dict()) + "\n",
                                         encoding="utf-8")
    if args.json:
        print(json.dumps(report.to_dict()))
    else:
        for check in report.checks:
            print(f"[{check.status}] {check.name}: {check.code} {check.detail}".rstrip())
        print("PASSED" if report.passed else "FAILED")
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
