"""Hermetic live transport, Observer composition and CLI dispatch tests."""
import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from savvy.a11y_live import LiveA11y, LiveA11yError  # noqa: E402
from savvy.drivers import uia  # noqa: E402
from savvy import a11y_cli, a11y_live, cli, observe  # noqa: E402
from savvy.drivers.ax import AxLiveError, LiveAxTransport, parse_ax_dump  # noqa: E402
from savvy.drivers.atspi import (  # noqa: E402
    AtspiLiveError, FakeAtspiTransport, LiveAtspiTransport,
    parse_atspi_dump, to_elements as atspi_elements,
)

ATSPI_DUMP = {"app": "fixture", "root": {
    "role": "frame", "name": "Fixture", "states": ["SHOWING", "ENABLED"],
    "extents": {"x": 0, "y": 0, "width": 400, "height": 200}, "children": [
        {"role": "push button", "name": "Press Me", "states": ["SHOWING", "ENABLED"],
         "extents": {"x": 10, "y": 50, "width": 100, "height": 30}, "children": []},
        {"role": "entry", "name": "type here", "states": ["SHOWING", "ENABLED"],
         "extents": {"x": 10, "y": 90, "width": 100, "height": 30}, "children": []}]}}
AX_DUMP = {"app": "TextEdit", "window": "Untitled", "AXRole": "AXApplication",
           "AXTitle": "TextEdit", "frame": {"x": 0, "y": 0, "w": 500, "h": 400},
           "AXChildren": [{"AXRole": "AXButton", "AXTitle": "Save", "AXEnabled": True,
                           "frame": {"x": 10, "y": 10, "w": 80, "h": 30}}]}
UIA_DUMP = [{"ref": 1, "role": "Button", "name": "Shown", "bounds": [1, 1, 10, 10]},
            {"ref": 2, "role": "Button", "name": "Hidden", "bounds": [1, 1, 10, 10],
             "offscreen": True}, {"ref": 3, "role": "Link", "name": "Third",
                                 "bounds": [2, 2, 5, 5]}]


class Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def linux(limits=()):
    return LiveA11y(platform="linux", env={"SAVVY_LIVE": "1"}, transports={
        "atspi": FakeAtspiTransport(parse_atspi_dump(ATSPI_DUMP))})


def dump_writer(data):
    def dump(argv, timeout):
        Path(argv[argv.index("--save") + 1]).write_text(
            data if isinstance(data, str) else json.dumps(data))
        return Proc()
    return dump


class TransportTests(unittest.TestCase):
    def test_live_gate_precedes_every_transport(self):
        for transport in (LiveAtspiTransport(runner=lambda *a: self.fail(), env={}),
                          LiveAxTransport(runner=lambda *a: self.fail(), env={})):
            with self.assertRaises((AtspiLiveError, AxLiveError)) as ctx:
                transport.snapshot()
            self.assertIn("SAVVY_LIVE", str(ctx.exception))
        with self.assertRaises(LiveA11yError):
            LiveA11y(platform="linux", env={}).elements()

    def test_atspi_dump_and_geometry(self):
        argv = []
        def runner(args, timeout):
            argv.extend(args)
            return dump_writer(ATSPI_DUMP)(args, timeout)
        transport = LiveAtspiTransport(runner=runner, env={"SAVVY_LIVE": "1"})
        snapshot = transport.snapshot()
        self.assertEqual(snapshot.app, "fixture")
        self.assertEqual(transport.calls, 1)
        self.assertIn("--live", argv)
        self.assertTrue(argv[1].endswith("atspi_smoke.py"))
        elements = atspi_elements(snapshot)
        self.assertEqual([e.name for e in elements], ["Fixture", "Press Me", "type here"])
        self.assertEqual(elements[1].bounds, (10, 50, 100, 30))

    def test_atspi_dump_errors_fail_closed(self):
        env = {"SAVVY_LIVE": "1"}
        for runner, message in [
            (lambda *a: Proc(returncode=1, stderr="first\nsecond line"), "second line"),
            (lambda *a: Proc(), "no file"),
            (lambda *a: Proc(returncode=0), "no file"),
            (dump_writer("{not json"), "unreadable"),
            (lambda *a: (_ for _ in ()).throw(TimeoutError("dump timed out")), "did not run")]:
            with self.assertRaises(AtspiLiveError) as ctx:
                LiveAtspiTransport(runner=runner, env=env).snapshot()
            self.assertIn(message, str(ctx.exception))
        with mock.patch("savvy.drivers.atspi.parse_atspi_dump", side_effect=ValueError("shape")):
            with self.assertRaises(AtspiLiveError) as ctx:
                LiveAtspiTransport(runner=dump_writer(ATSPI_DUMP), env=env).snapshot()
        self.assertIn("did not parse", str(ctx.exception))

    def test_ax_dump_and_errors_fail_closed(self):
        argv = []
        def runner(args, timeout):
            argv.extend(args)
            return dump_writer(AX_DUMP)(args, timeout)
        transport = LiveAxTransport(app="TextEdit", runner=runner, env={"SAVVY_LIVE": "1"})
        snapshot = transport.snapshot()
        self.assertEqual((snapshot.app, snapshot.window), ("TextEdit", "Untitled"))
        self.assertEqual(argv[argv.index("--app") + 1], "TextEdit")
        with self.assertRaises(AxLiveError) as ctx:
            LiveAxTransport(runner=lambda *a: Proc(returncode=2, stderr="off macOS"),
                            env={"SAVVY_LIVE": "1"}).snapshot()
        self.assertIn("off macOS", str(ctx.exception))
        with mock.patch("savvy.drivers.ax.parse_ax_dump", side_effect=KeyError("structure")):
            with self.assertRaises(AxLiveError) as ctx:
                LiveAxTransport(runner=dump_writer({"AXRole": 7}),
                                env={"SAVVY_LIVE": "1"}).snapshot()
        self.assertIn("did not parse", str(ctx.exception))


class LiveA11yTests(unittest.TestCase):
    def test_platform_transports_and_observer_composition(self):
        for platform, snapshot, expected, source in [
            ("linux", parse_atspi_dump(ATSPI_DUMP), "Press Me", "atspi"),
            ("macos", parse_ax_dump(AX_DUMP), "Save", "ax")]:
            fake = FakeAtspiTransport(snapshot)
            live = LiveA11y(platform=platform, env={"SAVVY_LIVE": "1"},
                            transports={source: fake})
            elements = live.elements()
            self.assertTrue(any(e.role == "button" and e.name == expected for e in elements))
            self.assertEqual(live.summary()["source"], source)
            self.assertTrue(fake.calls)
            self.assertEqual(live.rows()[1]["bounds"], list(elements[1].bounds))
        self.assertEqual(linux().rows()[1]["source"], "atspi")
        obs = observe.Observer(capture=lambda w, h: bytes([1, 2, 3, 4]),
                               uia=linux().rows, width=2, height=2).observe()
        self.assertIsNone(obs.error)
        self.assertIn("Press Me", [e.name for e in obs.elements])
        self.assertTrue(all(e.source == "uia" for e in obs.elements))
        with self.assertRaises(LiveA11yError):
            LiveA11y(platform="plan9", env={"SAVVY_LIVE": "1"}).elements()

    def test_windows_dump_and_fail_closed_errors(self):
        raw = [{"role": "Window", "name": "Fixture", "bounds": [0, 0, 400, 200]},
               {"role": "Button", "name": "Press Me", "bounds": [10, 50, 100, 30]},
               {"role": "", "name": "no role"}, {"role": "Pane", "name": "zero"}]
        live = LiveA11y(platform="windows", env={"SAVVY_LIVE": "1"}, uia_dump=lambda: raw)
        elements = live.elements()
        self.assertEqual([e.name for e in elements], ["Fixture", "Press Me", "zero"])
        self.assertTrue(all(e.source == "uia" for e in elements))
        self.assertIsNone(elements[-1].bounds)
        for value in ("oops", RuntimeError("no UIA")):
            def fail(value=value):
                if isinstance(value, Exception):
                    raise value
                return value
            with self.assertRaises(LiveA11yError):
                LiveA11y(platform="windows", env={"SAVVY_LIVE": "1"}, uia_dump=fail).elements()
        with self.assertRaises(LiveA11yError) as ctx:
            LiveA11y(platform="linux", env={"SAVVY_LIVE": "1"},
                     transports={"atspi": FakeAtspiTransport(error=AtspiLiveError("no bus"))}).elements()
        self.assertIn("no bus", str(ctx.exception))

    def test_uia_offscreen_bounds_and_default_dump_signature(self):
        live = LiveA11y(platform="windows", env={"SAVVY_LIVE": "1"},
                        uia_dump=lambda: UIA_DUMP)
        rows = live.rows()
        self.assertEqual([r["offscreen"] for r in rows], [False, True, False])
        self.assertEqual([e.ref for e in live.elements()], [rows[0]["ref"], rows[2]["ref"]])
        capped = LiveA11y(platform="windows", env={"SAVVY_LIVE": "1"},
                          uia_dump=lambda: UIA_DUMP, max_nodes=2)
        self.assertEqual(len(capped.rows()), 2)
        calls = []
        with mock.patch("savvy.drivers.uia.dump_tree", lambda **kwargs: calls.append(kwargs) or UIA_DUMP):
            self.assertEqual(len(LiveA11y(platform="windows", env={"SAVVY_LIVE": "1"},
                                         max_depth=3, timeout=7.0).rows()), 3)
        self.assertEqual(calls, [{"max_depth": 3, "timeout_s": 7.0, "strict": True}])

    def test_default_uia_read_preserves_failures(self):
        live = LiveA11y(platform="windows", env={"SAVVY_LIVE": "1"})
        with mock.patch.object(uia.platform, "system", return_value="Windows"):
            for result, detail in [(Proc(returncode=1, stderr="denied"), "exited 1"),
                                   (Proc(), "no tree"), (Proc(stdout="bad"), "malformed"),
                                   (Proc(stdout="42"), "not a tree")]:
                with self.subTest(detail=detail), mock.patch.object(
                        uia.subprocess, "run", return_value=result):
                    with self.assertRaisesRegex(LiveA11yError, detail):
                        live.rows()
            with mock.patch.object(uia.subprocess, "run", return_value=Proc(returncode=1)):
                obs = observe.Observer(capture=lambda w, h: b"\0" * 4,
                                       uia=live.rows, width=2, height=2).observe()
                self.assertIsNotNone(obs.error)
                self.assertIn("UIA", obs.error)
            with mock.patch.object(uia.subprocess, "run",
                                   side_effect=uia.subprocess.TimeoutExpired("powershell", 1)):
                with self.assertRaisesRegex(LiveA11yError, "TimeoutExpired"):
                    live.rows()

    def test_summary_and_digest_shape(self):
        plain = linux().summary()
        self.assertNotIn("sample", plain)
        self.assertEqual(set(plain), {"platform", "source", "elements", "digest"})
        self.assertEqual(len(linux().summary(include_sample=True)["sample"]), 3)


class CliTests(unittest.TestCase):
    def test_live_json_and_error_fail_closed(self):
        fake = {"platform": "linux", "source": "atspi", "elements": 2,
                "digest": "a" * 64, "sample": []}
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(a11y_live.LiveA11y, "summary", return_value=fake):
            self.assertEqual(a11y_cli.main(["--live", "--json", "--platform", "linux"]), 0)
        self.assertEqual(json.loads(out.getvalue())["elements"], 2)
        err = io.StringIO()
        with redirect_stderr(err), mock.patch.object(a11y_live.LiveA11y, "summary", side_effect=LiveA11yError("no bus")):
            self.assertEqual(a11y_cli.main(["--live", "--platform", "linux"]), 1)
        self.assertIn("a11y failed: no bus", err.getvalue())

    def test_dry_run_and_main_live_dispatch(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(a11y_cli.main(["--platform", "linux", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["backend"], "atspi")
        out = io.StringIO()
        fake = {"platform": "linux", "source": "atspi", "elements": 2, "digest": "a" * 64}
        with redirect_stdout(out), mock.patch.object(a11y_live.LiveA11y, "summary", return_value=fake) as read:
            self.assertEqual(0, cli.main(["a11y", "--live", "--json"]))
        self.assertEqual(json.loads(out.getvalue())["source"], "atspi")
        read.assert_called_once_with(include_sample=False)


if __name__ == "__main__":
    unittest.main()
