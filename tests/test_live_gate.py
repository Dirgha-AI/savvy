"""Live gate tests: hermetic, fake desktop, no display or real OS input."""
import io
import json
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy import live_gate  # noqa: E402
from savvy.locate import Element  # noqa: E402
from savvy.os_input import OsUnavailable  # noqa: E402
from savvy.receipts import verify  # noqa: E402

TITLE = live_gate.FIXTURE_TITLE
BUTTON = live_gate.FIXTURE_BUTTON
LABEL = live_gate.FIXTURE_LABEL
CHECK = live_gate.FIXTURE_CHECK
CLICKED = live_gate.FIXTURE_CLICKED


class FakeDesktop:

    def __init__(self):
        self.label = LABEL

    def elements(self):
        rows = [(1, "frame", TITLE, (0, 0, 400, 200)),
                (2, "text", self.label, (10, 10, 200, 20)),
                (3, "button", BUTTON, (10, 50, 100, 30)),
                (4, "input", "type here", (10, 90, 100, 30)),
                (5, "check box", CHECK, (10, 130, 100, 20))]
        return [Element(ref=ref, source="atspi", role=role, name=name,
                        bounds=bounds, enabled=True, score=1.0)
                for ref, role, name, bounds in rows]


class FakeAdapter:
    def __init__(self, desktop, *, click_works=True, type_works=True):
        self.desktop, self.click_works, self.type_works = desktop, click_works, type_works

    def click(self, x, y):
        if self.click_works and 10 <= x <= 110 and 50 <= y <= 80:
            self.desktop.label = CLICKED

    def type_text(self, text):
        if self.type_works:
            self.desktop.label = f"Entry: {text}"


class FakeProc:
    def __init__(self):
        self.stopped = False

    def poll(self):
        return 0 if self.stopped else None

    def terminate(self):
        self.stopped = True

    def wait(self, timeout=None):
        return 0


class TickClock:

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += 1.0
        return self.now


def preflight_report(ready=True, blockers=()):
    items = tuple(types.SimpleNamespace(name=name, code=code) for name, code in blockers)
    return types.SimpleNamespace(
        ready=ready, blockers=items,
        to_dict=lambda: {"ready": ready, "blockers": [c.code for c in items]})


def desktop(desktop_state=None, adapter=None, preflight=None, elements=None):
    state = desktop_state or FakeDesktop()
    return live_gate.LinuxDesktop(
        spawn=lambda seconds: FakeProc(), elements=elements or state.elements,
        adapter=adapter if adapter is not None else FakeAdapter(state),
        preflight=preflight or (lambda platform=None: preflight_report()),
        sleep=lambda _s: None, clock=TickClock())


def by_name(report, name):
    return next(check for check in report.checks if check.name == name)


class LinuxGateTests(unittest.TestCase):
    def test_full_roundtrip_passes_and_receipts_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipts = Path(tmp) / "receipts.jsonl"
            report = live_gate.run_gate("linux", desktop().steps(), receipts_path=receipts)
            self.assertTrue(report.passed)
            for name in ("preflight", "perceive_atspi", "input_click",
                         "input_type", "fixture_cleanup", "receipts"):
                self.assertEqual(by_name(report, name).status, live_gate.PASS, name)
            self.assertEqual(by_name(report, "input_click").code, "input_click_verified")
            self.assertEqual(by_name(report, "input_type").code, "input_type_verified")
            for name in ("perceive_atspi", "input_click", "input_type"):
                self.assertEqual(len(by_name(report, name).evidence), 64, name)
            ok, message = verify(receipts)
            self.assertTrue(ok, message)

    def test_fail_closed_paths(self):
        class MissingAdapter:
            def click(self, x, y):
                raise OsUnavailable("xdotool not on PATH")

            def type_text(self, text):
                raise OsUnavailable("xdotool not on PATH")

        cases = [
            ("click_no_readback", "input_click", "input_click_unverified",
             lambda: desktop(adapter=FakeAdapter(FakeDesktop(), click_works=False))),
            ("type_no_readback", "input_type", "input_type_unverified",
             lambda: desktop(adapter=FakeAdapter(FakeDesktop(), type_works=False))),
            ("fixture_missing", "perceive_atspi", "perception_missing",
             lambda: desktop(elements=lambda: [])),
            ("input_tool_missing", "input_click", "input_unavailable",
             lambda: desktop(adapter=MissingAdapter())),
            ("preflight_blocked", "preflight", "preflight_blocked",
             lambda: desktop(preflight=lambda platform: preflight_report(
                 ready=False, blockers=[("input", "input_unavailable")]))),
        ]
        for label, check, code, factory in cases:
            with self.subTest(label):
                report = live_gate.run_gate("linux", factory().steps())
                self.assertFalse(report.passed)
                self.assertEqual(by_name(report, check).code, code)

    def test_screen_capture_blocker_is_advisory(self):
        screen = lambda platform: preflight_report(
            ready=False, blockers=[("screen_capture", "screen_recording_denied")])
        report = live_gate.run_gate("linux", desktop(preflight=screen).steps())
        self.assertTrue(report.passed)
        self.assertEqual(by_name(report, "preflight").code, "preflight_ready")
        self.assertIn("screen_recording_denied", by_name(report, "preflight").detail)


class GateRunnerTests(unittest.TestCase):
    def test_failed_preflight_short_circuits_remaining_probes(self):
        calls = []

        def slow_probe():
            calls.append("input_click")
            return live_gate.Check("input_click", live_gate.PASS, "ok", "unexpected")

        slow_probe.__name__ = "input_click"

        def cleanup():
            calls.append("fixture_cleanup")
            return live_gate.Check("fixture_cleanup", live_gate.PASS,
                                   "fixture_stopped", "no fixture started")

        cleanup.__name__ = "fixture_cleanup"

        blocked = live_gate._named(
            "preflight",
            lambda: live_gate.Check("preflight", live_gate.FAIL,
                                    "preflight_blocked", "blocked: no_display_session"))
        report = live_gate.run_gate("linux", [blocked, slow_probe, cleanup])
        self.assertFalse(report.passed)
        self.assertEqual(calls, ["fixture_cleanup"])
        skipped = by_name(report, "input_click")
        self.assertEqual(skipped.status, live_gate.SKIP)
        self.assertEqual(skipped.code, "skipped_after_failure")

    def test_raising_step_becomes_a_failed_check(self):
        def explode():
            raise RuntimeError("probe blew up")

        report = live_gate.run_gate("linux", [explode])
        self.assertFalse(report.passed)
        self.assertEqual(report.checks[0].code, "probe_error")
        self.assertIn("probe blew up", report.checks[0].detail)

    def test_tampered_receipts_fail_the_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipts = Path(tmp) / "receipts.jsonl"
            step = live_gate._named(
                "only", lambda: live_gate.Check("only", live_gate.PASS, "ok", "fine"))
            live_gate.run_gate("linux", [step], receipts_path=receipts)
            lines = receipts.read_text(encoding="utf-8").splitlines()
            lines[0] = lines[0].replace('"code": "ok"', '"code": "no"')
            receipts.write_text("\n".join(lines) + "\n", encoding="utf-8")
            report = live_gate.run_gate("linux", [step], receipts_path=receipts)
            self.assertFalse(report.passed)
            self.assertEqual(by_name(report, "receipts").status, live_gate.FAIL)


class ScriptStepTests(unittest.TestCase):
    class FakeRun:
        def __init__(self, returncode=0, stderr=""):
            self.returncode, self.stderr = returncode, stderr
            self.argvs = []

        def __call__(self, argv, **kwargs):
            self.argvs.append(argv)
            return self

    def test_windows_steps_pass_and_hash_evidence(self):
        run = self.FakeRun()
        with tempfile.TemporaryDirectory() as tmp:
            steps = live_gate.windows_steps(Path(tmp), run=run)
            self.assertEqual([s.__name__ for s in steps],
                             ["windows_uia", "windows_browser"])
            for sub, evidence in (("windows_uia", "uia-after-click.json"),
                                  ("windows_browser", "dom-snapshot.json")):
                (Path(tmp) / sub).mkdir(parents=True)
                (Path(tmp) / sub / evidence).write_text("[]")
            checks = [step() for step in steps]
            self.assertTrue(all(c.status == live_gate.PASS for c in checks))
            self.assertEqual(len(checks[0].evidence), 64)
            self.assertIn("windows_uia_acceptance.py", run.argvs[0][1])
            self.assertIn("windows_browser_acceptance.py", run.argvs[1][1])

    def test_script_failures_and_platform_steps(self):
        failed = self.FakeRun(returncode=1, stderr="FAIL: label did not change\n")
        check = live_gate.windows_steps(Path(tempfile.gettempdir()), run=failed)[0]()
        self.assertEqual((check.status, check.code), (live_gate.FAIL, "acceptance_failed"))
        self.assertIn("FAIL: label did not change", check.detail)
        run = self.FakeRun()
        with tempfile.TemporaryDirectory() as tmp:
            steps = live_gate.macos_steps(Path(tmp), run=run)
            self.assertEqual([s.__name__ for s in steps], ["macos_ax_input"])
            self.assertEqual(steps[0]().code, "evidence_missing")
            (Path(tmp) / "macos_ax").mkdir(exist_ok=True)
            (Path(tmp) / "macos_ax" / "ax-after-input.json").write_text("{}")
            self.assertEqual(steps[0]().status, live_gate.PASS)
            self.assertIn("macos_ax_acceptance.sh", run.argvs[0][1])
        self.assertEqual(live_gate.steps_for("plan9", Path(".")), [])


class CliTests(unittest.TestCase):
    def _run(self, argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = live_gate.main(argv)
        return code, buf.getvalue()

    def test_dry_run_and_live_verdict_paths(self):
        with mock.patch.object(live_gate, "platform_name", return_value="linux"):
            code, out = self._run([])
        self.assertEqual(code, 0)
        self.assertIn("dry run", out)
        self.assertIn("perceive_atspi", out)
        self.assertNotIn("PASSED", out)
        passing = live_gate._named(
            "step", lambda: live_gate.Check("step", live_gate.PASS, "ok", "fine"))
        failing = live_gate._named(
            "step", lambda: live_gate.Check("step", live_gate.FAIL, "no", "broken"))
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            with mock.patch.object(live_gate, "platform_name", return_value="linux"), \
                    mock.patch.object(live_gate, "steps_for", return_value=[passing]):
                code, text = self._run(["--live", "--out", str(out_dir), "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(text)["passed"])
            saved = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
            self.assertTrue(saved["passed"])
            self.assertTrue((out_dir / "receipts.jsonl").is_file())
            with mock.patch.object(live_gate, "platform_name", return_value="linux"), \
                    mock.patch.object(live_gate, "steps_for", return_value=[failing]):
                code, _ = self._run(["--live", "--out", str(out_dir)])
            self.assertEqual(code, 1)

