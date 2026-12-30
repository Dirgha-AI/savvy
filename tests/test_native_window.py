"""Native window actions: gated, argv-only, readback-verified, no real desktop."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.window_cli import main  # noqa: E402
from savvy.display_topology import Display, DisplayTopology  # noqa: E402
from savvy.native_window import (  # noqa: E402
    NativeWindowDispatcher, NativeWindowError, live_window_manager, run_native_command,
)
from savvy.perception import Rect  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402
from savvy.window_manager import (  # noqa: E402
    WindowError, WindowManager, WindowProviderError, WindowRequest,
)

LIVE = {"SAVVY_LIVE": "1"}
EXECUTE = {"SAVVY_LIVE": "1", "SAVVY_WINDOW_DISPATCH": "1"}


def topology():
    return DisplayTopology((
        Display("left", 0, 0, 1920, 1080, primary=True),
        Display("right", 1920, 0, 2560, 1440, scale=2.0),
    ))


class Host:
    """Small stateful script for a native adapter; no OS calls are made."""

    def __init__(self, system="Linux", verify=True):
        self.system = system
        self.verify = verify
        self.active = "0x01000003" if system == "Linux" else "42"
        self.snapshot = {
            "id": self.active, "title": "Private document title", "app": "editor",
            "bounds": [100, 100, 800, 600], "visible": True,
            "minimized": False, "focused": False,
        }
        self.calls = []

    def dispatch(self, argv):
        operation = argv[-6] if self.system != "Linux" else argv[-1]
        if self.system == "Linux":
            action = {"-a": "focus", "-b": "minimize"}.get(argv[-2])
            if argv[-2] == "-e":
                fields = argv[-1].split(",")
                action = "move" if fields[1] != "-1" else "resize"
            else:
                fields = None
        else:
            action = operation
            fields = argv[-4:]
        if not self.verify:
            return action
        if action == "focus":
            self.snapshot["focused"] = True
        elif action == "minimize":
            self.snapshot["minimized"] = True
            self.snapshot["visible"] = False
        elif action == "move":
            x, y = (int(fields[1]), int(fields[2])) if self.system == "Linux" else (
                int(fields[0]), int(fields[1]))
            self.snapshot["bounds"][:2] = [x, y]
        elif action == "resize":
            width, height = ((int(fields[3]), int(fields[4])) if self.system == "Linux"
                             else (int(fields[2]), int(fields[3])))
            self.snapshot["bounds"][2:] = [width, height]
        return action

    def native_snapshot(self, x, y, width, height):
        shape = dict(self.snapshot)
        bounds = self.snapshot["bounds"]
        display = topology().display_for_point(
            bounds[0] + bounds[2] // 2, bounds[1] + bounds[3] // 2)
        if self.system == "Darwin" and display is not None:
            display_id = display.display_id
        else:
            display_id = "left" if x + width / 2 < 1920 else "right"
        shape.update(x=x, y=y, width=width, height=height, display_id=display_id)
        shape.pop("bounds")
        return shape

    def __call__(self, argv):
        argv = tuple(argv)
        self.calls.append(argv)
        if self.system == "Linux":
            if argv[:2] == ("xrandr", "--query"):
                return ("left connected primary 1920x1080+0+0\n"
                        "right connected 2560x1440+1920+0\n")
            if argv[:2] == ("xprop", "-root"):
                active = self.snapshot["focused"]
                return "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x01000003\n" if active else "_NET_ACTIVE_WINDOW: not found\n"
            if argv[:2] == ("xprop", "-id"):
                state = "_NET_WM_STATE(ATOM) = _NET_WM_STATE_HIDDEN" if self.snapshot["minimized"] else "_NET_WM_STATE(ATOM) ="
                return f'{state}\n_NET_WM_DISPLAY(DEVICE) = "left"\n'
            if argv == ("wmctrl", "-lGx"):
                x, y, width, height = self.snapshot["bounds"]
                return f"0x01000003  0 {x} {y} {width} {height} editor.host example {self.snapshot['title']}\n"
            self.dispatch(argv)
            return ""
        operation, arguments = argv[-6], argv[-5:]
        if operation == "list":
            return json.dumps([self.native_snapshot(*self.snapshot["bounds"])])
        self.dispatch(argv)
        return ""


class NativeDispatcherTests(unittest.TestCase):
    def test_opt_ins_are_separate_and_topology_is_required(self):
        host = Host()
        with self.assertRaises(WindowError):
            live_window_manager(env={}, topology=topology(), system="Linux", runner=host)
        manager = live_window_manager(env=LIVE, topology=topology(), system="Linux", runner=host)
        self.assertIsNone(manager.dispatcher)
        self.assertEqual(len(manager.list_windows()), 1)
        self.assertEqual(manager.focus("0x01000003").status, "planned")
        self.assertFalse(any(call[:2] == ("wmctrl", "-i") for call in host.calls))
        with self.assertRaises(WindowError):
            NativeWindowDispatcher(None, env=LIVE, system="Linux", runner=host)
        with self.assertRaises(WindowError):
            NativeWindowDispatcher(topology(), env=LIVE, system="Plan9", runner=host)

    def test_all_four_actions_execute_then_verify_with_hash_only_receipt(self):
        host = Host()
        with tempfile.TemporaryDirectory() as tmp:
            log = ReceiptLog(Path(tmp) / "receipts.jsonl")
            manager = live_window_manager(env=EXECUTE, topology=topology(), system="Linux",
                                          runner=host, receipts=log)
            self.assertEqual(manager.focus("0x01000003").status, "executed")
            self.assertEqual(manager.minimize("0x01000003").status, "executed")
            moved = manager.move("0x01000003", 1500, 100, display_id="right")
            self.assertEqual(moved.status, "executed")
            self.assertEqual(moved.display_id, "right")
            self.assertEqual(moved.after["x"], 3420)
            resized = manager.resize("0x01000003", 500, 500)
            self.assertEqual(resized.status, "executed")
            self.assertEqual(resized.after["w"], 500)
            self.assertTrue(host.snapshot["focused"])
            self.assertTrue(host.snapshot["minimized"])
            self.assertTrue(verify(log.path)[0])
            self.assertNotIn(host.snapshot["title"], log.path.read_text(encoding="utf-8"))
        mutates = [call for call in host.calls if call[:2] == ("wmctrl", "-i")]
        self.assertEqual(len(mutates), 4)
        for call in host.calls:
            self.assertIsInstance(call, tuple)
            self.assertNotIn("sh", call[:1])
            for arg in call:
                self.assertNotIn(host.snapshot["title"], arg)

    def test_failed_readback_is_refused_not_executed(self):
        host = Host(verify=False)
        manager = live_window_manager(env=EXECUTE, topology=topology(), system="Linux", runner=host)
        for action in (lambda: manager.focus("0x01000003"),
                       lambda: manager.minimize("0x01000003"),
                       lambda: manager.move("0x01000003", 200, 200),
                       lambda: manager.resize("0x01000003", 100, 100)):
            plan = action()
            self.assertEqual(plan.status, "refused")
            self.assertIn("NativeWindowError", plan.reason)

    def test_provider_error_and_runner_exception_fail_closed(self):
        for runner in (lambda argv: "not a wmctrl window",
                       lambda argv: (_ for _ in ()).throw(subprocess.TimeoutExpired(argv, 8))):
            manager = live_window_manager(env=EXECUTE, topology=topology(), system="Linux",
                                          runner=runner)
            with self.assertRaises(WindowProviderError):
                manager.focus("0x01000003")

    def test_windows_and_macos_all_actions_and_argv(self):
        for system in ("Windows", "Darwin"):
            with self.subTest(system=system):
                host = Host(system)
                one_to_one = DisplayTopology((Display("left", 0, 0, 1920, 1080, primary=True),
                                               Display("right", 1920, 0, 2560, 1440)))
                manager = live_window_manager(env=EXECUTE, topology=one_to_one, system=system,
                                              runner=host)
                self.assertEqual(manager.focus("42").status, "executed")
                self.assertEqual(manager.minimize("42").status, "executed")
                self.assertEqual(manager.move("42", 2000, 100).status, "executed")
                self.assertEqual(manager.resize("42", 600, 400).status, "executed")
                executable = "powershell.exe" if system == "Windows" else "osascript"
                self.assertTrue(all(call[0] == executable for call in host.calls))
                self.assertTrue(all(isinstance(call, tuple) for call in host.calls))
                readback = [call for call in host.calls if call[-6] == "list"]
                self.assertEqual(len(readback), 12)  # initial resolution + before/after each action

    def test_macos_requires_calibrated_one_to_one_geometry(self):
        from savvy.native_window import _MacOSBackend

        pixels = DisplayTopology((
            Display("left", 0, 0, 1920, 1080, primary=True),
            Display("right", 1920, 0, 2560, 1440),
        ))
        host = Host("Darwin")
        backend = _MacOSBackend(host, pixels)
        self.assertEqual(backend.snapshots()[0]["x"], 100)
        backend.dispatch(WindowRequest("move", "42", Rect(3420, 100, 800, 600), "right"))
        self.assertEqual(host.calls[-1][-4:], ("3420", "100", "800", "600"))
        backend.dispatch(WindowRequest("resize", "42", Rect(3420, 100, 1200, 600), "right"))
        self.assertEqual(host.calls[-1][-4:], ("3420", "100", "1200", "600"))
        with self.assertRaises(WindowProviderError):
            backend.topology = topology()
            backend.dispatch(WindowRequest("resize", "42", Rect(0, 0, 100, 100), "left"))

    def test_pointer_sized_native_id_and_coordinate_limit(self):
        from savvy.native_window import _WindowsBackend

        host = Host("Windows")
        handle = str(0x1B2030405)
        host.snapshot["id"] = handle
        backend = _WindowsBackend(host, topology())
        backend.dispatch(WindowRequest("resize", handle, Rect(0, 0, 100, 100), "left"))
        self.assertEqual(host.calls[-1][-5], handle)
        huge = WindowRequest("move", handle, Rect(1000001, 0, 800, 600), None)
        with self.assertRaises(WindowProviderError):
            WindowManager(topology(), lambda: [{"id": "42", "title": "t", "app": "a",
                                               "bounds": [1000001, 0, 800, 600]}]).list_windows()

        dispatcher = NativeWindowDispatcher(topology(), env=LIVE, system="Windows",
                                            runner=lambda argv: "{invalid")
        with self.assertRaises(NativeWindowError):
            dispatcher.list_windows()
        request = WindowRequest("focus", "invalid-id", Rect(0, 0, 1, 1), "left")
        self.assertFalse(dispatcher(request)["ok"])

    def test_builtin_runner_has_timeout_no_shell_and_bounded_output(self):
        with patch("savvy.native_window.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(["tool"], 0, "", "")
            self.assertEqual(run_native_command(("tool", "argument")), "")
            kwargs = run.call_args.kwargs
            self.assertIs(kwargs["shell"], False)
            self.assertEqual(kwargs["timeout"], 8)
            self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
            run.side_effect = subprocess.TimeoutExpired("tool", 8)
            with self.assertRaises(Exception):
                run_native_command(("tool",))
            run.side_effect = None
            run.return_value = subprocess.CompletedProcess(["tool"], 1, "", "private stderr")
            with self.assertRaises(Exception) as caught:
                run_native_command(("tool",))
            self.assertNotIn("private stderr", str(caught.exception))
            run.return_value = subprocess.CompletedProcess(["tool"], 0, "x" * 1000001, "")
            with self.assertRaises(Exception):
                run_native_command(("tool",))


class WindowCliTests(unittest.TestCase):
    def test_window_cli_dry_run_and_exit_codes(self):
        host = Host()
        with patch("sys.stdout", new_callable=__import__("io").StringIO) as stdout:
            self.assertEqual(main(["list"], env=LIVE, runner=host), 0)
            self.assertEqual(len(json.loads(stdout.getvalue())), 1)
            self.assertEqual(main(["focus", "0x01000003"], env=LIVE, runner=host), 0)
        self.assertFalse(any(call[:2] == ("wmctrl", "-i") for call in host.calls))
        self.assertEqual(main(["focus", "0x01000003"], env={}, runner=host), 2)
        self.assertEqual(main(["focus", "0x01000003"], env=EXECUTE, runner=host), 0)
        self.assertEqual(sum(call[:2] == ("wmctrl", "-i") for call in host.calls), 1)


if __name__ == "__main__":
    unittest.main()
