"""OS input adapter tests: probes, argv contract, gate, typed failures.

No test touches a real display, ydotool, user32 or CGEvent; every platform is
exercised through an injected fake at the seam the production code uses.
"""
import math
import sys
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from savvy.gate import Action  # noqa: E402
from savvy.input_adapters import (  # noqa: E402
    AdapterUnavailable,
    ApprovalRequired,
    FakeInputAdapter,
    InputRefused,
    create_adapter,
    dispatch_gated,
)
from savvy.os_input import (  # noqa: E402
    Capability,
    DisplayMetrics,
    InjectionFailed,
    InvalidCoordinate,
    LinuxInputAdapter,
    NativeInputAdapter,
    OsUnavailable,
    SubprocessRunner,
    create_os_adapter,
    probe_capability,
)


class FakeNative:
    """Records what a ctypes backend would have injected."""

    def __init__(self):
        self.calls = []

    def move(self, x, y):
        self.calls.append(("move", x, y))

    def click(self, x, y, button):
        self.calls.append(("click", x, y, button))

    def key(self, name):
        self.calls.append(("key", name))

    def type_text(self, text):
        self.calls.append(("type_text", text))

    def scroll(self, dx, dy):
        self.calls.append(("scroll", dx, dy))


class RecordingRunner:
    def __init__(self, fail=None):
        self.vectors = []
        self.fail = fail

    def run(self, argv, *, timeout=5.0):
        if self.fail is not None:
            raise self.fail
        self.vectors.append(list(argv))
        return 0


def linux_cap(backend="ydotool"):
    return Capability("linux", True, f"{backend} found", backend=backend)


def win_cap(native=None):
    return probe_capability("windows", sys_platform="win32", native=native)


def mac_cap(native=None):
    return probe_capability("macos", sys_platform="darwin",
                            find_library=lambda name: "/System/Library/Frameworks/"
                                                     "ApplicationServices.framework",
                            trust_check=lambda path: True)


class ProbeTests(unittest.TestCase):
    def test_linux_probe_prefers_ydotool(self):
        cap = probe_capability("linux", env={}, which=lambda name: (
            "/usr/bin/ydotool" if name == "ydotool" else None))
        self.assertTrue(cap.available)
        self.assertEqual(cap.backend, "ydotool")

    def test_linux_probe_reports_missing_tools_without_fallback(self):
        cap = probe_capability("linux", env={"DISPLAY": ":0"}, which=lambda name: None)
        self.assertFalse(cap.available)
        self.assertIn("ydotool", cap.reason)
        with self.assertRaises(OsUnavailable) as ctx:
            cap.require()
        self.assertEqual(ctx.exception.code, "os_input_unavailable")

    def test_linux_probe_rejects_xdotool_without_display(self):
        cap = probe_capability("linux", env={},
                               which=lambda name: "/usr/bin/xdotool" if name == "xdotool" else None)
        self.assertFalse(cap.available)
        self.assertIn("DISPLAY", cap.reason)

    def test_linux_probe_accepts_xdotool_with_display(self):
        cap = probe_capability("linux", env={"DISPLAY": ":0"},
                               which=lambda name: "/usr/bin/xdotool" if name == "xdotool" else None)
        self.assertTrue(cap.available)
        self.assertEqual(cap.backend, "xdotool")

    def test_windows_probe_is_false_off_windows(self):
        cap = probe_capability("windows", sys_platform="linux")
        self.assertFalse(cap.available)
        self.assertIn("not a Windows host", cap.reason)

    def test_windows_probe_accepts_complete_native_surface(self):
        cap = win_cap(FakeNative())
        self.assertTrue(cap.available)
        self.assertEqual(cap.backend, "sendinput")

    def test_windows_probe_rejects_incomplete_native_surface(self):
        cap = probe_capability("windows", sys_platform="win32", native=object())
        self.assertFalse(cap.available)
        self.assertIn("native surface missing", cap.reason)

    def test_macos_probe_is_false_off_macos(self):
        cap = probe_capability("macos", sys_platform="linux")
        self.assertFalse(cap.available)
        self.assertIn("not a macOS host", cap.reason)

    def test_macos_probe_requires_framework(self):
        cap = probe_capability("macos", sys_platform="darwin",
                               find_library=lambda name: None, trust_check=lambda path: True)
        self.assertFalse(cap.available)
        self.assertIn("ApplicationServices", cap.reason)

    def test_macos_probe_fails_closed_without_accessibility_trust(self):
        cap = probe_capability("macos", sys_platform="darwin",
                               find_library=lambda name: "/framework",
                               trust_check=lambda path: False)
        self.assertFalse(cap.available)
        self.assertIn("accessibility permission not granted", cap.reason)

    def test_macos_probe_accepts_trusted_session(self):
        cap = probe_capability("macos", sys_platform="darwin",
                               find_library=lambda name: "/framework",
                               trust_check=lambda path: True)
        self.assertTrue(cap.available)
        self.assertEqual(cap.backend, "cgevent")

    def test_unknown_platform_has_no_capability(self):
        cap = probe_capability("beos")
        self.assertFalse(cap.available)
        self.assertIn("beos", cap.reason)


class CoordMappingTests(unittest.TestCase):
    def test_scale_and_origin_map_to_device_pixels(self):
        metrics = DisplayMetrics(scale_x=2.0, scale_y=2.0, origin_x=100, origin_y=-50)
        self.assertEqual(metrics.to_device(10, 20), (120, -10))

    def test_fractional_dpi_rounds_once(self):
        metrics = DisplayMetrics(scale_x=1.5, scale_y=1.25)
        self.assertEqual(metrics.to_device(10, 10), (15, 12))

    def test_invalid_metrics_and_coordinates_are_typed(self):
        for bad in (0, -1, float("nan"), float("inf"), True, "2"):
            with self.assertRaises(InvalidCoordinate):
                DisplayMetrics(scale_x=bad)
        metrics = DisplayMetrics()
        with self.assertRaises(InvalidCoordinate):
            metrics.to_device(float("nan"), 0)
        self.assertEqual(metrics.to_device(3, 4), (3, 4))


class LinuxArgvTests(unittest.TestCase):
    def test_linux_adapter_is_argv_only_and_never_a_shell_string(self):
        runner = RecordingRunner()
        adapter = LinuxInputAdapter(linux_cap("ydotool"), runner=runner)
        adapter.move(10, 20)
        adapter.click(10, 20)
        adapter.click(1, 2, button="right")
        adapter.type_text("hello world; rm -rf /")
        adapter.key("ctrl+s")
        adapter.scroll(0, 2)
        for vector in runner.vectors:
            self.assertIsInstance(vector, list)
            self.assertTrue(vector)
            self.assertTrue(all(isinstance(part, str) for part in vector))
            self.assertEqual(vector[0], "ydotool")
        self.assertIn(["ydotool", "type", "--", "hello world; rm -rf /"], runner.vectors)
        self.assertEqual(runner.vectors[0],
                         ["ydotool", "mousemove", "--absolute", "-x", "10", "-y", "20"])
        self.assertEqual(runner.vectors[-1],
                         ["ydotool", "mousemove", "--wheel", "-x", "0", "-y", "2"])

    def test_xdotool_vectors(self):
        runner = RecordingRunner()
        adapter = LinuxInputAdapter(linux_cap("xdotool"), runner=runner)
        adapter.move(3, 4)
        adapter.click(3, 4, button="middle")
        adapter.type_text("ok")
        adapter.key("enter")
        adapter.scroll(0, -2)
        adapter.scroll(1, 0)
        self.assertEqual(runner.vectors[0], ["xdotool", "mousemove", "3", "4"])
        self.assertEqual(runner.vectors[1], ["xdotool", "mousemove", "3", "4"])
        self.assertEqual(runner.vectors[2], ["xdotool", "click", "2"])
        self.assertEqual(runner.vectors[3], ["xdotool", "type", "--clearmodifiers", "--", "ok"])
        self.assertEqual(runner.vectors[4], ["xdotool", "key", "--clearmodifiers", "--", "enter"])
        self.assertEqual(runner.vectors[5], ["xdotool", "click", "--repeat", "2", "4"])
        self.assertEqual(runner.vectors[6], ["xdotool", "click", "--repeat", "1", "7"])

    def test_linux_adapter_applies_display_metrics(self):
        runner = RecordingRunner()
        adapter = LinuxInputAdapter(linux_cap("ydotool"), runner=runner,
                                    metrics=DisplayMetrics(2.0, 2.0))
        adapter.move(10, 20)
        self.assertEqual(runner.vectors[0][-4:], ["-x", "20", "-y", "40"])

    def test_unknown_backend_is_refused(self):
        with self.assertRaises(OsUnavailable):
            LinuxInputAdapter(Capability("linux", True, "ok", backend="magic"))


class TypedFailureTests(unittest.TestCase):
    def test_factory_fails_closed_without_a_tool(self):
        with self.assertRaises(OsUnavailable) as ctx:
            create_os_adapter("linux", env={}, capability=None)
        self.assertEqual(ctx.exception.code, "os_input_unavailable")

    def test_runner_failure_is_typed_not_silent(self):
        adapter = LinuxInputAdapter(linux_cap(), runner=RecordingRunner(
            fail=FileNotFoundError("ydotool vanished")))
        with self.assertRaises(InjectionFailed) as ctx:
            adapter.click(1, 2)
        self.assertEqual(ctx.exception.code, "input_injection_failed")

    def test_zero_exit_runner_is_accepted(self):
        adapter = LinuxInputAdapter(linux_cap(), runner=RecordingRunner())
        adapter.click(1, 2)
        self.assertEqual(len(adapter.runner.vectors), 2)

    def test_unsupported_button_never_reaches_the_runner(self):
        runner = RecordingRunner()
        adapter = LinuxInputAdapter(linux_cap(), runner=runner)
        with self.assertRaises(InjectionFailed):
            adapter.click(1, 2, button="side")
        self.assertEqual(runner.vectors, [])

    def test_empty_text_and_key_are_refused(self):
        adapter = LinuxInputAdapter(linux_cap(), runner=RecordingRunner())
        with self.assertRaises(InjectionFailed):
            adapter.type_text("")
        with self.assertRaises(InjectionFailed):
            adapter.key("   ")

    def test_subprocess_runner_rejects_malformed_vectors(self):
        runner = SubprocessRunner()
        for bad in ([], [""], [1]):
            with self.assertRaises(InjectionFailed):
                runner.run(bad)


class NativeHappyPathTests(unittest.TestCase):
    def test_windows_fake_backed_happy_path(self):
        native = FakeNative()
        adapter = create_os_adapter("windows", capability=win_cap(native),
                                    native=native, metrics=DisplayMetrics(2.0, 2.0))
        adapter.click(10, 20)
        adapter.move(1, 2)
        adapter.type_text("hi")
        adapter.key("ctrl+s")
        adapter.scroll(0, -1)
        self.assertEqual(native.calls, [
            ("click", 20, 40, "left"), ("move", 2, 4), ("type_text", "hi"),
            ("key", "ctrl+s"), ("scroll", 0, -1)])

    def test_macos_fake_backed_happy_path(self):
        native = FakeNative()
        adapter = create_os_adapter("macos", capability=mac_cap(native), native=native)
        adapter.click(5, 6, button="right")
        adapter.type_text("hello")
        adapter.key("cmd+tab")
        self.assertEqual(native.calls, [
            ("click", 5, 6, "right"), ("type_text", "hello"), ("key", "cmd+tab")])

    def test_native_exception_becomes_injection_failed(self):
        class Exploding(FakeNative):
            def click(self, x, y, button):
                raise RuntimeError("event tap closed")
        native = Exploding()
        adapter = NativeInputAdapter("windows", win_cap(native), native)
        with self.assertRaises(InjectionFailed) as ctx:
            adapter.click(1, 2)
        self.assertEqual(ctx.exception.code, "input_injection_failed")

    def test_incomplete_native_surface_is_refused(self):
        cap = Capability("windows", True, "ok", backend="sendinput")
        with self.assertRaises(OsUnavailable):
            NativeInputAdapter("windows", cap, object())


class GateInteractionTests(unittest.TestCase):
    def test_credential_text_is_blocked_before_the_adapter(self):
        adapter = FakeInputAdapter()
        with self.assertRaises(InputRefused):
            dispatch_gated(adapter, Action("type", text="my password is hunter2"),
                           approved=True)
        self.assertEqual(adapter.calls, [])

    def test_confirm_surface_requires_approval(self):
        adapter = FakeInputAdapter()
        with self.assertRaises(ApprovalRequired) as ctx:
            dispatch_gated(adapter, Action("type", text="send email to the team"))
        self.assertEqual(ctx.exception.code, "approval_required")
        self.assertEqual(adapter.calls, [])
        dispatch_gated(adapter, Action("type", text="send email to the team"),
                       approved=True)
        self.assertEqual(adapter.calls[0]["action"], "type_text")

    def test_plain_click_flows_through_the_gate(self):
        adapter = FakeInputAdapter()
        dispatch_gated(adapter, Action("click", target="element"), point=(5, 6))
        self.assertEqual(adapter.calls[0]["args"], [5.0, 6.0])


class OptInTests(unittest.TestCase):
    def test_default_is_still_the_dry_run_fake(self):
        with self.assertRaises(AdapterUnavailable):
            create_adapter("linux")
        with self.assertRaises(AdapterUnavailable):
            create_adapter("windows")
        self.assertIsInstance(create_adapter("linux", dry_run=True), FakeInputAdapter)
        self.assertIsInstance(create_adapter("fake"), FakeInputAdapter)

    def test_real_is_opt_in_and_uses_the_probe(self):
        runner = RecordingRunner()
        adapter = create_adapter("linux", real=True, capability=linux_cap("ydotool"),
                                 runner=runner)
        self.assertIsInstance(adapter, LinuxInputAdapter)
        dispatch_gated(adapter, Action("move"), point=(4, 5))
        self.assertEqual(runner.vectors[0], ["ydotool", "mousemove", "--absolute",
                                             "-x", "4", "-y", "5"])

    def test_real_adapter_unavailable_becomes_adapter_unavailable(self):
        with self.assertRaises(AdapterUnavailable) as ctx:
            create_adapter("linux", real=True, env={})
        self.assertEqual(ctx.exception.code, "adapter_unavailable")


if __name__ == "__main__":
    unittest.main()
