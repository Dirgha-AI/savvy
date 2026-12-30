"""Live browser gate tests: hermetic fakes by default, real Chrome only with SAVVY_LIVE=1."""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy import live_browser, live_gate  # noqa: E402
from savvy.browser_cdp import CdpError, launch_chromium  # noqa: E402
from savvy.receipts import verify  # noqa: E402


class FakeServer:
    def __init__(self):
        self.shut = False
        self.closed = False

    def shutdown(self):
        self.shut = True

    def server_close(self):
        self.closed = True


class FakeProc:
    def __init__(self, fail_close=False):
        self.port = 9222
        self.profile_dir = None
        self.closed = False
        self.fail_close = fail_close

    def close(self):
        self.closed = True
        if self.fail_close:
            raise RuntimeError("chrome refused to die")


class FakeBrowserTransport:
    """Duck-typed CdpTransport for DomDriver over the fixture page."""

    def __init__(self, *, fill_works=True, click_works=True, press_works=True, present=True):
        self.fill_works = fill_works
        self.click_works = click_works
        self.press_works = press_works
        self.present = present
        self.value = ""
        self.clicked = False
        self.stale_click_readback = False
        self.calls: list[tuple[str, dict]] = []

    def call(self, method, params=None):
        params = dict(params or {})
        self.calls.append((method, params))
        if method == "navigate":
            return {"ok": True}
        if method == "snapshot":
            return {"elements": self._elements()}
        if method == "fill":
            if self.fill_works:
                self.value = str(params.get("text", ""))
            return {"ok": True}
        if method == "press":
            if self.press_works and params.get("key") == "Backspace":
                self.value = self.value[:-1]
            return {"ok": True}
        if method == "click":
            if self.click_works:
                self.clicked = True
            return {"ok": True}
        raise AssertionError(f"unexpected transport call {method}")

    def _elements(self):
        if not self.present:
            return []
        status = (("clicked:ada" if self.stale_click_readback else "clicked:" + self.value)
                  if self.clicked else "idle")
        return [
            {"role": "heading", "name": "Savvy Browser Acceptance Fixture", "value": ""},
            {"role": "textbox", "name": live_browser.TEXTBOX_NAME, "value": self.value},
            {"role": "button", "name": live_browser.BUTTON_NAME, "value": ""},
            {"role": "status", "name": status, "value": ""},
        ]

    def close(self):
        pass


class TickClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += 10.0
        return self.now


def session(transport=None, *, finder=None, launcher=None, timeout=1.0):
    proc = FakeProc()
    transport = transport or FakeBrowserTransport()
    server = FakeServer()
    s = live_browser.LiveBrowser(
        finder=finder or (lambda: "/usr/bin/chromium"),
        launcher=launcher or (lambda binary, **kw: proc),
        transport_factory=lambda p: transport,
        serve=lambda: (server, 8080),
        sleep=lambda _s: None, clock=TickClock(), timeout=timeout)
    return s, transport, proc, server


def by_name(report, name):
    return next(check for check in report.checks if check.name == name)


class LiveBrowserGateTests(unittest.TestCase):
    def test_full_path_passes_and_receipts_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipts = Path(tmp) / "receipts.jsonl"
            s, transport, proc, server = session()
            report = live_gate.run_gate("browser", s.steps(), receipts_path=receipts)
            self.assertTrue(report.passed)
            for name in ("browser_launch", "browser_perceive", "browser_fill",
                         "browser_press", "browser_click", "browser_cleanup", "receipts"):
                self.assertEqual(by_name(report, name).status, live_gate.PASS, name)
            self.assertEqual(by_name(report, "browser_fill").code,
                             "browser_fill_verified")
            self.assertEqual(by_name(report, "browser_press").code,
                             "browser_press_verified")
            self.assertEqual(by_name(report, "browser_click").code,
                             "browser_click_verified")
            for name in ("browser_launch", "browser_perceive", "browser_fill",
                         "browser_press", "browser_click"):
                self.assertEqual(len(by_name(report, name).evidence), 64, name)
            ok, message = verify(receipts)
            self.assertTrue(ok, message)
            self.assertTrue(proc.closed and server.shut and server.closed)
            self.assertEqual(transport.value, "ad")
            self.assertIn(("press", {"key": "Backspace"}), transport.calls)

    def test_fail_closed_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases = [
                ("browser_missing", "browser_launch", "browser_missing",
                 lambda: session(finder=lambda: None)),
                ("fill_broken", "browser_fill", "browser_fill_unverified",
                 lambda: session(FakeBrowserTransport(fill_works=False))),
                ("press_broken", "browser_press", "browser_press_unverified",
                 lambda: session(FakeBrowserTransport(press_works=False))),
                ("click_broken", "browser_click", "browser_click_unverified",
                 lambda: session(FakeBrowserTransport(click_works=False))),
                ("no_controls", "browser_perceive", "dom_perception_failed",
                 lambda: session(FakeBrowserTransport(present=False))),
            ]
            for label, check, code, factory in cases:
                with self.subTest(label):
                    s, *_ = factory()
                    report = live_gate.run_gate("browser", s.steps())
                    self.assertFalse(report.passed)
                    self.assertEqual(by_name(report, check).code, code)

            def launch_boom(binary, **kw):
                raise CdpError("launch", "chrome crashed on start")

            s, _, _, _ = session(launcher=launch_boom)
            report = live_gate.run_gate("browser", s.steps())
            self.assertFalse(report.passed)
            self.assertEqual(by_name(report, "browser_launch").code,
                             "browser_launch_failed")
            self.assertEqual(by_name(report, "browser_perceive").code,
                             "browser_unavailable")

            s, _, _, _ = session()
            proc = FakeProc(fail_close=True)
            s._launcher = lambda binary, **kw: proc
            s._transport_factory = lambda p: FakeBrowserTransport()
            report = live_gate.run_gate("browser", s.steps())
            self.assertFalse(report.passed)
            self.assertEqual(by_name(report, "browser_cleanup").code,
                             "browser_cleanup_failed")

    def test_click_rejects_a_stale_substring_readback(self):
        transport = FakeBrowserTransport()
        transport.stale_click_readback = True
        s, *_ = session(transport)
        report = live_gate.run_gate("browser", s.steps())
        # The keyboard readback passed, but clicked:ada is not the exact new
        # clicked:ad status. A substring match would falsely accept it.
        self.assertEqual(by_name(report, "browser_press").status, live_gate.PASS)
        self.assertEqual(by_name(report, "browser_click").status, live_gate.FAIL)
        self.assertEqual(by_name(report, "browser_click").code,
                         "browser_click_unverified")

    def test_tampered_receipts_fail_the_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipts = Path(tmp) / "receipts.jsonl"
            s = live_browser.LiveBrowser(
                finder=lambda: "/usr/bin/chromium",
                launcher=lambda binary, **kw: FakeProc(),
                transport_factory=lambda p: FakeBrowserTransport(),
                serve=lambda: (FakeServer(), 8080),
                sleep=lambda _s: None, clock=TickClock(), timeout=1.0)
            live_gate.run_gate("browser", s.steps(), receipts_path=receipts)
            lines = receipts.read_text(encoding="utf-8").splitlines()
            lines[0] = lines[0].replace('"browser_launched"', '"browser_launched_x"')
            receipts.write_text("\n".join(lines) + "\n", encoding="utf-8")
            s2 = live_browser.LiveBrowser(
                finder=lambda: "/usr/bin/chromium",
                launcher=lambda binary, **kw: FakeProc(),
                transport_factory=lambda p: FakeBrowserTransport(),
                serve=lambda: (FakeServer(), 8080),
                sleep=lambda _s: None, clock=TickClock(), timeout=1.0)
            report = live_gate.run_gate("browser", s2.steps(), receipts_path=receipts)
            self.assertFalse(report.passed)
            self.assertEqual(by_name(report, "receipts").status, live_gate.FAIL)


class ProfileLifecycleTests(unittest.TestCase):
    class FakePopen:
        def __init__(self):
            self.stopped = False

        def poll(self):
            return 0 if self.stopped else None

        def terminate(self):
            self.stopped = True

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.stopped = True

    def test_ephemeral_profile_is_removed_and_persistent_profile_is_kept(self):
        proc = launch_chromium(
            binary="/bin/true", popen=lambda argv, **kw: self.FakePopen(),
            probe=lambda port: True, sleep=lambda _s: None,
            monotonic=lambda: 0.0, timeout=1.0)
        path = Path(proc.profile_dir)
        self.assertTrue(path.is_dir())
        proc.close()
        self.assertFalse(path.exists())

        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "chrome-profile"
            proc = launch_chromium(
                binary="/bin/true", profile_dir=str(profile),
                popen=lambda argv, **kw: self.FakePopen(),
                probe=lambda port: True, sleep=lambda _s: None,
                monotonic=lambda: 0.0, timeout=1.0)
            (profile / "Cookies").write_text("x", encoding="utf-8")
            proc.close()
            self.assertTrue((profile / "Cookies").is_file())


class CliTests(unittest.TestCase):
    def _run(self, argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = live_browser.main(argv)
        return code, buf.getvalue()

    def test_dry_run_and_live_verdict_paths(self):
        code, out = self._run([])
        self.assertEqual(code, 0)
        self.assertIn("dry run", out)
        self.assertIn("browser_launch", out)
        self.assertNotIn("PASSED", out)
        passing = live_gate._named(
            "step", lambda: live_gate.Check("step", live_gate.PASS, "ok", "fine"))
        failing = live_gate._named(
            "step", lambda: live_gate.Check("step", live_gate.FAIL, "no", "broken"))
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            with mock.patch.object(live_browser.LiveBrowser, "steps",
                                   return_value=[passing]):
                code, text = self._run(["--live", "--out", str(out_dir), "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(text)["passed"])
            saved = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
            self.assertTrue(saved["passed"])
            self.assertTrue((out_dir / "receipts.jsonl").is_file())
            with mock.patch.object(live_browser.LiveBrowser, "steps",
                                   return_value=[failing]):
                code, _ = self._run(["--live", "--out", str(out_dir)])
            self.assertEqual(code, 1)

    def test_live_gate_browser_flag_appends_browser_steps(self):
        with tempfile.TemporaryDirectory() as tmp:
            steps = live_gate.steps_for("plan9", Path(tmp), browser=True)
            self.assertEqual([s.__name__ for s in steps], [
                "browser_launch", "browser_perceive", "browser_fill", "browser_press",
                "browser_click", "browser_cleanup"])
            self.assertEqual(live_gate.steps_for("plan9", Path(tmp)), [])


@unittest.skipUnless(os.environ.get("SAVVY_LIVE") == "1" and shutil.which("chromium"),
                     "set SAVVY_LIVE=1 with a Chrome/Chromium binary to run the real smoke")
class RealChromeSmokeTests(unittest.TestCase):
    def test_real_chrome_live_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            code = live_browser.main(["--live", "--out", str(out), "--timeout", "20"])
            report = json.loads((out / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(code, 0, report)
            self.assertTrue(report["passed"])
            ok, message = verify(out / "receipts.jsonl")
            self.assertTrue(ok, message)


if __name__ == "__main__":
    unittest.main()
