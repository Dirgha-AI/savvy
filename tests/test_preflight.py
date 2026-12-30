"""Preflight tests: per-OS checks, blockers, warnings, report serialization."""
from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy import preflight as preflight_mod  # noqa: E402
from savvy.preflight import (  # noqa: E402
    FAIL, PASS, WARN, format_report, run_preflight,
)


class Capability:
    def __init__(self, available, reason=""):
        self.available = available
        self.reason = reason


def by_code(report):
    return {check.code: check for check in report.checks}


class PlatformTests(unittest.TestCase):
    def test_unsupported_platform_fails_closed(self):
        report = run_preflight(platform="plan9")
        self.assertFalse(report.ready)
        self.assertEqual([c.code for c in report.blockers], ["platform_unsupported"])

    def test_platform_aliases(self):
        self.assertEqual(run_preflight(platform="darwin", capability_probe=lambda p: Capability(True),
                                       screen_probe=lambda p: True).platform, "macos")
        self.assertEqual(run_preflight(platform="win32", capability_probe=lambda p: Capability(True),
                                       screen_probe=lambda p: True, env={}).platform, "windows")


class MacosTests(unittest.TestCase):
    def test_ready_when_trusted_and_screen_granted(self):
        report = run_preflight(platform="macos",
                               capability_probe=lambda p: Capability(True, "trusted"),
                               screen_probe=lambda p: True)
        self.assertTrue(report.ready)
        self.assertEqual(by_code(report)["input_ready"].status, PASS)
        self.assertEqual(by_code(report)["screen_capture_ready"].status, PASS)

    def test_screen_denied_is_blocker_with_fix(self):
        report = run_preflight(platform="macos",
                               capability_probe=lambda p: Capability(True),
                               screen_probe=lambda p: False)
        self.assertFalse(report.ready)
        blocker = by_code(report)["screen_recording_denied"]
        self.assertEqual(blocker.status, FAIL)
        self.assertIn("Screen Recording", blocker.fix)

    def test_untrusted_input_is_blocker(self):
        report = run_preflight(platform="macos",
                               capability_probe=lambda p: Capability(False, "not trusted"),
                               screen_probe=lambda p: True)
        self.assertFalse(report.ready)
        blocker = by_code(report)["input_unavailable"]
        self.assertEqual(blocker.detail, "not trusted")
        self.assertIn("Accessibility", blocker.fix)

    def test_raising_probe_is_blocker(self):
        def boom(_p):
            raise RuntimeError("no framework")

        report = run_preflight(platform="macos", capability_probe=boom,
                               screen_probe=lambda p: True)
        self.assertFalse(report.ready)
        self.assertIn("input_probe_error", by_code(report))

    def test_unknown_screen_status_fails_closed(self):
        report = run_preflight(platform="macos", capability_probe=lambda p: Capability(True),
                               screen_probe=lambda p: None)
        self.assertFalse(report.ready)
        self.assertIn("screen_recording_unknown", by_code(report))

    def test_raising_screen_probe_is_blocker(self):
        def boom(_p):
            raise RuntimeError("cg denied")

        report = run_preflight(platform="macos", capability_probe=lambda p: Capability(True),
                               screen_probe=boom)
        self.assertFalse(report.ready)
        self.assertIn("screen_probe_error", by_code(report))


class LinuxTests(unittest.TestCase):
    def test_ready_with_x11_and_tool(self):
        report = run_preflight(
            platform="linux",
            env={"DISPLAY": ":0", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus"},
            capability_probe=lambda p: Capability(True, "xdotool"),
            screen_probe=lambda p: None,
            which=lambda name: "/usr/bin/xdotool" if name == "xdotool" else None,
        )
        self.assertTrue(report.ready)
        self.assertEqual(by_code(report)["screen_driver_partial"].status, WARN)
        self.assertEqual(by_code(report)["input_tool_present"].status, PASS)

    def test_no_display_is_blocker(self):
        report = run_preflight(
            platform="linux", env={},
            capability_probe=lambda p: Capability(False, "no display"),
            screen_probe=lambda p: None, which=lambda name: "/usr/bin/xdotool",
        )
        self.assertFalse(report.ready)
        self.assertIn("no_display_session", by_code(report))
        self.assertIn("atspi_bus_missing", by_code(report))

    def test_missing_input_tool_is_blocker(self):
        report = run_preflight(
            platform="linux", env={"WAYLAND_DISPLAY": "wayland-0", "DBUS_SESSION_BUS_ADDRESS": "x"},
            capability_probe=lambda p: Capability(False, "ydotool missing"),
            screen_probe=lambda p: None, which=lambda name: None,
        )
        self.assertFalse(report.ready)
        blocker = by_code(report)["input_tool_missing"]
        self.assertIn("ydotool", blocker.detail)

    def test_xwayland_accepts_either_tool(self):
        report = run_preflight(
            platform="linux",
            env={"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0", "DBUS_SESSION_BUS_ADDRESS": "x"},
            capability_probe=lambda p: Capability(True, "ydotool"),
            screen_probe=lambda p: None,
            which=lambda name: "/usr/bin/ydotool" if name == "ydotool" else None,
        )
        self.assertTrue(report.ready)
        self.assertIn("ydotool", by_code(report)["input_tool_present"].detail)


class WindowsTests(unittest.TestCase):
    def test_ready_session(self):
        report = run_preflight(
            platform="windows",
            env={"SESSIONNAME": "Console", "USERPROFILE": "C:\\Users\\op"},
            capability_probe=lambda p: Capability(True, "user32"),
            screen_probe=lambda p: True,
        )
        self.assertTrue(report.ready)
        self.assertEqual(by_code(report)["desktop_session_ok"].status, PASS)

    def test_service_session_is_blocker(self):
        report = run_preflight(
            platform="windows",
            env={"SESSIONNAME": "Services"},
            capability_probe=lambda p: Capability(True, "user32"),
            screen_probe=lambda p: True,
        )
        self.assertFalse(report.ready)
        self.assertIn("non_interactive_session", by_code(report))
        self.assertIn("user_profile_missing", by_code(report))

    def test_missing_shell_is_blocker(self):
        report = run_preflight(
            platform="windows",
            env={"SESSIONNAME": "Console", "USERPROFILE": "C:\\Users\\op"},
            capability_probe=lambda p: Capability(True, "user32"),
            screen_probe=lambda p: False,
        )
        self.assertFalse(report.ready)
        self.assertIn("screen_capture_unavailable", by_code(report))


class ReportTests(unittest.TestCase):
    def test_to_dict_and_format(self):
        report = run_preflight(platform="linux", env={},
                               capability_probe=lambda p: Capability(False, "none"),
                               screen_probe=lambda p: None, which=lambda n: None)
        payload = report.to_dict()
        self.assertFalse(payload["ready"])
        self.assertEqual(payload["platform"], "linux")
        self.assertTrue(all({"name", "status", "code", "detail", "fix"} <= set(c)
                            for c in payload["checks"]))
        text = format_report(report)
        self.assertIn("NOT READY", text)
        self.assertIn("fix:", text)

    def test_warnings_do_not_block_ready(self):
        report = run_preflight(platform="linux",
                               env={"DISPLAY": ":0"},
                               capability_probe=lambda p: Capability(True),
                               screen_probe=lambda p: None,
                               which=lambda n: "/usr/bin/xdotool")
        self.assertTrue(report.ready)
        self.assertTrue(any(c.status == WARN for c in report.checks))
        self.assertEqual(report.blockers, ())


class CliTests(unittest.TestCase):
    def test_exit_codes_and_json(self):
        ready = preflight_mod.PreflightReport(
            "linux", (preflight_mod.CheckResult("x", PASS, "ok", "fine"),))
        blocked = preflight_mod.PreflightReport(
            "linux", (preflight_mod.CheckResult("x", FAIL, "no", "bad", "fix it"),))
        with mock.patch.object(preflight_mod, "run_preflight", return_value=ready):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(preflight_mod.main(["--json"]), 0)
            self.assertTrue(json.loads(out.getvalue())["ready"])
        with mock.patch.object(preflight_mod, "run_preflight", return_value=blocked):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(preflight_mod.main([]), 1)
            self.assertIn("NOT READY", out.getvalue())


if __name__ == "__main__":
    unittest.main()
