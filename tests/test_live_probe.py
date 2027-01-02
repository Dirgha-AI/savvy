"""Live OS display/window probe tests: SAVVY_LIVE gate, parsers, injected backends."""
from __future__ import annotations

import contextlib
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.display_topology import TopologyError, detect_topology  # noqa: E402
from savvy.live_probe import (  # noqa: E402
    LiveDisabledError, LiveProbeError, LiveProbeUnavailable, parse_apple_windows,
    parse_windows_rows, parse_wmctrl, parse_xrandr, probe_displays, probe_windows,
)
from savvy.window_manager import WindowError, WindowManager  # noqa: E402

LIVE = {"SAVVY_LIVE": "1"}
XRANDR = """\
Screen 0: minimum 8 x 8, current 4480 x 1440, maximum 32767 x 32767
HDMI-1 connected primary 1920x1080+0+0 (normal left inverted right) 527mm x 296mm
DP-1 connected 2560x1440+1920+0 (normal left inverted right) 597mm x 336mm
eDP-1 disconnected (normal left inverted right x axis y axis)
"""
WMCTRL = """\
0x03a00001  0 1234   0   0 1920 1080 Navigator.Firefox   host Inbox - Mail
0x03a00002  0 5678 -32000 -32000 100 100 Code.Code host scratch
0x03a00003  0  999 200 100  800  600 Code.Code        host Notes
"""


class FakeProc:
    def __init__(self, stdout: str = "", returncode: int = 0,
                 stderr: str = "") -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = stderr


class ProbeGateTests(unittest.TestCase):
    def test_live_env_required_for_both_probes(self):
        for env in ({}, {"SAVVY_LIVE": "0"}, {"SAVVY_LIVE": "true"}):
            with self.subTest(env=env):
                with self.assertRaises(LiveDisabledError) as ctx:
                    probe_displays(env=env, platform="linux")
                self.assertEqual(ctx.exception.code, "live_required")
                with self.assertRaises(LiveDisabledError):
                    probe_windows(env=env, platform="linux")

    def test_missing_tool_and_failed_command_are_typed(self):
        def missing(argv):
            raise FileNotFoundError(argv[0])

        with self.assertRaises(LiveProbeUnavailable):
            probe_displays(runner=missing, env=LIVE, platform="linux")
        with self.assertRaises(LiveProbeUnavailable):
            probe_windows(runner=lambda argv: FakeProc("", 1, "cannot open display"),
                          env=LIVE, platform="linux")
        with self.assertRaises(LiveProbeError):
            probe_displays(runner=lambda argv: FakeProc(""),
                           env=LIVE, platform="linux")


class DisplayProbeTests(unittest.TestCase):
    def test_linux_xrandr_parse_and_argv(self):
        calls = []

        def runner(argv):
            calls.append(list(argv))
            return FakeProc(XRANDR)

        rows = probe_displays(runner=runner, env=LIVE, platform="linux")
        self.assertEqual(calls, [["xrandr", "--query"]])
        self.assertEqual([row["id"] for row in rows], ["HDMI-1", "DP-1"])
        self.assertTrue(rows[0]["primary"])
        self.assertFalse(rows[1]["primary"])
        self.assertEqual((rows[1]["x"], rows[1]["y"]), (1920, 0))
        self.assertEqual((rows[1]["width"], rows[1]["height"]), (2560, 1440))
        self.assertEqual(parse_xrandr("disconnected only"), [])

    def test_windows_display_json_single_and_list(self):
        one = json.dumps({"id": "\\\\.\\DISPLAY1", "name": "Primary",
                          "x": 0, "y": 0, "width": 1920, "height": 1080,
                          "primary": True})
        rows = probe_displays(runner=lambda argv: FakeProc(one),
                              env=LIVE, platform="windows")
        self.assertEqual(rows[0]["id"], "\\\\.\\DISPLAY1")
        self.assertTrue(rows[0]["primary"])
        two = json.dumps([
            {"id": "A", "x": 0, "y": 0, "width": 100, "height": 100, "primary": True},
            {"id": "B", "x": 100, "y": 0, "width": 200, "height": 100},
        ])
        rows = probe_displays(runner=lambda argv: FakeProc(two),
                              env=LIVE, platform="windows")
        self.assertEqual([row["primary"] for row in rows], [True, False])
        self.assertEqual(rows[1]["x"], 100)

    def test_macos_display_injected_probe(self):
        rows = probe_displays(
            env=LIVE, platform="darwin",
            macos_probe=lambda: [
                {"id": "display-1", "x": 0, "y": 0, "width": 2880,
                 "height": 1800, "primary": True, "scale": 2.0}
            ])
        self.assertEqual(rows[0]["scale"], 2.0)

    def test_windows_rows_reject_malformed(self):
        with self.assertRaises(LiveProbeError):
            parse_windows_rows("not json", kind="display")
        with self.assertRaises(LiveProbeError):
            parse_windows_rows(
                json.dumps({"id": "x", "x": "bad", "y": 0,
                            "width": 10, "height": 10}), kind="display")
        self.assertEqual(parse_windows_rows("[]", kind="display"), [])
        self.assertEqual(parse_windows_rows(
            json.dumps({"id": "x", "width": 0, "height": 10}), kind="display"), [])


class WindowProbeTests(unittest.TestCase):
    def test_linux_wmctrl_parse_skips_minimized(self):
        calls = []

        def runner(argv):
            calls.append(list(argv))
            return FakeProc(WMCTRL)

        rows = probe_windows(runner=runner, env=LIVE, platform="linux")
        self.assertEqual(calls, [["wmctrl", "-lpGx"]])
        self.assertEqual([row["id"] for row in rows], ["0x03a00001", "0x03a00003"])
        self.assertEqual(rows[0]["title"], "Inbox - Mail")
        self.assertEqual(rows[0]["app"], "Firefox")
        self.assertEqual((rows[0]["x"], rows[0]["y"], rows[0]["width"], rows[0]["height"]),
                         (0, 0, 1920, 1080))
        self.assertEqual(rows[1]["app"], "Code")
        self.assertEqual(parse_wmctrl("bad line"), [])

    def test_windows_window_json(self):
        payload = json.dumps([
            {"id": "111", "title": "Notes", "app": "notepad", "x": 10, "y": 20,
             "width": 800, "height": 600, "visible": True, "focused": True},
            {"id": "222", "title": "Hidden", "app": "x", "x": 0, "y": 0,
             "width": 10, "height": 10, "visible": False, "focused": False},
        ])
        rows = probe_windows(runner=lambda argv: FakeProc(payload),
                             env=LIVE, platform="win32")
        self.assertEqual([row["id"] for row in rows], ["111", "222"])
        self.assertTrue(rows[0]["focused"])
        self.assertFalse(rows[1]["visible"])

    def test_macos_osascript_rows(self):
        out = "Firefox\tInbox - Mail\t0\t0\t1920\t1080\nSafari\tDocs\t100\t50\t800\t600\n"
        calls = []

        def runner(argv):
            calls.append(list(argv))
            return FakeProc(out)

        rows = probe_windows(runner=runner, env=LIVE, platform="darwin")
        self.assertEqual(calls[0][0], "osascript")
        self.assertEqual([row["app"] for row in rows], ["Firefox", "Safari"])
        self.assertEqual(rows[1]["title"], "Docs")
        self.assertEqual(rows[0]["width"], 1920)
        self.assertEqual(parse_apple_windows("short\trow"), [])


@contextlib.contextmanager
def _linux_probe(runner_patch):
    """Pin the live probe to the Linux (xrandr/wmctrl) path on every OS.

    The default probe follows the host platform: on macOS it calls
    osascript/CoreGraphics and on Windows PowerShell, so a test that injects
    the xrandr runner must also pin the platform to stay deterministic.
    """
    with mock.patch("savvy.live_probe.platform_name", lambda name=None: "linux"),             runner_patch:
        yield


class LiveDefaultsTests(unittest.TestCase):
    def test_detect_topology_uses_live_probe_only_when_enabled(self):
        with self.assertRaises(TopologyError):
            detect_topology(env={})
        with _linux_probe(mock.patch("savvy.live_probe.run_command",
                                     lambda argv: FakeProc(XRANDR))):
            topology = detect_topology(env=LIVE)
        self.assertEqual(topology.primary.display_id, "HDMI-1")
        self.assertEqual(len(topology.displays), 2)

    def test_live_display_probe_failure_fails_closed(self):
        with _linux_probe(mock.patch("savvy.live_probe.run_command",
                                     side_effect=FileNotFoundError("xrandr"))):
            with self.assertRaises(TopologyError):
                detect_topology(env=LIVE)

    def test_window_manager_requires_lister_unless_live(self):
        topology = detect_topology(env={"SAVVY_DISPLAYS": json.dumps(
            [{"id": "main", "x": 0, "y": 0, "width": 1920, "height": 1080,
              "primary": True}])})
        with self.assertRaises(WindowError):
            WindowManager(topology, env={})
        with _linux_probe(mock.patch("savvy.live_probe.run_command",
                                     lambda argv: FakeProc(WMCTRL))):
            manager = WindowManager(topology, env=LIVE)
            windows = manager.list_windows()
        self.assertEqual([w.window_id for w in windows], ["0x03a00003", "0x03a00001"])
        self.assertEqual(windows[0].display_id, "main")

    def test_window_probe_failure_is_a_provider_error(self):
        topology = detect_topology(env={"SAVVY_DISPLAYS": json.dumps(
            [{"id": "main", "x": 0, "y": 0, "width": 1920, "height": 1080,
              "primary": True}])})
        manager = WindowManager(
            topology, env=LIVE,
            live_runner=lambda argv: FakeProc("", 1, "no display"))
        with self.assertRaises(Exception) as ctx:
            manager.list_windows()
        self.assertEqual(getattr(ctx.exception, "code", ""), "window_provider_error")


if __name__ == "__main__":
    unittest.main()
