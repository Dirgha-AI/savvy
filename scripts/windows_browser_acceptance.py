#!/usr/bin/env python
"""Windows browser acceptance: real Chrome through Savvy's CDP transport + DomDriver.

Serves a deterministic local fixture page on loopback, launches Chrome with
remote debugging, then works the page with Savvy's own drivers: CdpTransport
-> DomDriver finds the labelled text box and the button, fills "ada", clicks
and waits for the status element to read "clicked:ada".
Usage: python scripts/windows_browser_acceptance.py [--out DIR] [--chrome PATH]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from savvy.browser_cdp import CdpTransport, find_chromium, launch_chromium  # noqa: E402
from savvy.browser_dom import DomDriver  # noqa: E402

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

TEXTBOX_NAME = "Savvy name"
BUTTON_NAME = "Press Me"
TYPED = "ada"
CLICKED = f"clicked:{TYPED}"

WINDOWS_CHROME_PATHS = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Chromium\Application\chrome.exe",
)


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


def _serve_fixture() -> tuple[ThreadingHTTPServer, int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, int(server.server_address[1])


def find_chrome(override: str | None = None) -> str | None:
    if override and os.path.isfile(override):
        return override
    override = os.environ.get("SAVVY_CHROMIUM", "").strip()
    if override and os.path.isfile(override):
        return override
    found = find_chromium()
    if found:
        return found
    for path in WINDOWS_CHROME_PATHS:
        if os.path.isfile(path):
            return path
    local = os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe")
    return local if os.path.isfile(local) else None


def _find(elements: list[dict], name: str, role: str | None = None) -> dict | None:
    wanted = name.casefold()
    for element in elements:
        if element["name"].strip().casefold() == wanted and (
                role is None or element["role"] == role):
            return element
    return None


def _wait_for_snapshot(dom: DomDriver, predicate, timeout: float) -> list[dict]:
    deadline = time.monotonic() + timeout
    elements: list[dict] = []
    while time.monotonic() < deadline:
        elements = dom.snapshot()
        if predicate(elements):
            return elements
        time.sleep(0.5)
    return elements


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Live Chrome acceptance through Savvy's CDP transport")
    parser.add_argument("--out", type=Path,
                        default=Path(tempfile.gettempdir()) / "savvy-browser-acceptance")
    parser.add_argument("--chrome", help="Chrome/Chromium binary override")
    parser.add_argument("--headed", action="store_true", help="run a visible Chrome window")
    parser.add_argument("--timeout", type=float, default=20.0,
                        help="seconds to wait for DOM state (default 20)")
    args = parser.parse_args(argv)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    chrome = find_chrome(args.chrome)
    if not chrome:
        print("FAIL: no Chrome/Chromium binary found (set SAVVY_CHROMIUM or --chrome)",
              file=sys.stderr)
        return 1

    server, port = _serve_fixture()
    url = f"http://127.0.0.1:{port}/fixture.html"
    try:
        print(f"step 1/5: launching Chrome ({chrome}) headless={not args.headed}")
        with launch_chromium(binary=chrome, headless=not args.headed,
                             timeout=30.0) as proc:
            cdp = CdpTransport(port=proc.port, timeout=args.timeout)
            try:
                dom = DomDriver(cdp)
                print(f"step 2/5: navigating to {url}")
                cdp.call("navigate", {"url": url})
                elements = _wait_for_snapshot(
                    dom, lambda els: _find(els, TEXTBOX_NAME, "textbox") is not None,
                    args.timeout)
                textbox = _find(elements, TEXTBOX_NAME, "textbox")
                if textbox is None:
                    print("FAIL: textbox %r not in DOM snapshot" % TEXTBOX_NAME,
                          file=sys.stderr)
                    return 1
                print(f"step 3/5: filling textbox #{textbox['ref']} with {TYPED!r}")
                dom.fill(textbox["ref"], TYPED)
                elements = dom.snapshot()
                button = _find(elements, BUTTON_NAME, "button")
                if button is None:
                    print("FAIL: button %r not in DOM snapshot" % BUTTON_NAME,
                          file=sys.stderr)
                    return 1
                print(f"step 4/5: clicking button #{button['ref']}")
                dom.click(button["ref"])
                elements = _wait_for_snapshot(
                    dom, lambda els: any(CLICKED in el["name"] for el in els),
                    args.timeout)
                (out_dir / "dom-snapshot.json").write_text(
                    json.dumps(elements, indent=2), encoding="utf-8")
                if not any(CLICKED in el["name"] for el in elements):
                    print(f"FAIL: DOM did not show {CLICKED!r} after the click",
                          file=sys.stderr)
                    return 1
                print(f"step 5/5: PASS: DOM shows {CLICKED!r}")
                (out_dir / "smoke.txt").write_text(
                    "\n".join([f"elements: {len(elements)}",
                               *(f"#{e['ref']} {e['role']} {e['name']!r}"
                                 for e in elements[:20]),
                               "PASS: live Windows browser acceptance"]) + "\n",
                    encoding="utf-8")
                return 0
            finally:
                cdp.close()
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
