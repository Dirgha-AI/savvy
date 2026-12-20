"""Desktop executor plug tests (S1).

All runs use the deterministic fake backend or injected fake drivers: no OS
accessibility API, no display, no pyautogui import and no network. The
15-task fixture suite is exercised in both dry-run and live mode; the dry-run
invariant asserts both runs produce the same action sequence and differ only
in dispatch.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.desktop import (  # noqa: E402
    DESKTOP_ACTIONS, WRITE_KINDS, AutoDesktopExecutor, DesktopAction,
    DesktopActionError, DesktopRunner, DesktopTask, DesktopUnavailable,
    FakeDesktopExecutor, LinuxAtspiExecutor, MacosAxExecutor, ProbeResult,
    PyAutoGuiExecutor, ReadbackResult, WindowsUiaExecutor, diff_dry_live,
    load_tasks, probe_all, probe_atspi, probe_desktop, probe_pyautogui,
    probe_pyobjc_ax, probe_pywinauto, validate_action,
)
from savvy.locate import Element  # noqa: E402
from savvy.plugs import default_registry  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "desktop_tasks.json"


class MissingImporter:
    """Importer that raises ModuleNotFoundError for every module."""

    def __init__(self, present=()):
        self.present = set(present)

    def __call__(self, name):
        if name in self.present:
            return object()
        raise ModuleNotFoundError(f"No module named {name!r}")


class FakeDriver:
    """Injected driver used to exercise adapter wiring without real APIs."""

    def __init__(self, rows=None, element=None, readback_result=None):
        self.rows = rows if rows is not None else [
            {"ref": 1, "role": "button", "name": "Save",
             "bounds": [10, 20, 80, 24], "enabled": True, "offscreen": False},
        ]
        self.element = element or Element(
            ref=1, source="driver", role="button", name="Save",
            bounds=(10, 20, 80, 24), enabled=True, score=1.0)
        self.readback_result = readback_result or ReadbackResult(
            ok=True, expected="Save", observed="Save", reason="driver readback")
        self.calls = []
        self.actions = []

    def observe(self):
        self.calls.append("observe")
        return list(self.rows)

    def locate(self, query, role=None):
        self.calls.append(("locate", query, role))
        return self.element

    def act(self, action):
        self.calls.append(("act", action.kind))
        self.actions.append(action)

    def readback(self, action):
        self.calls.append(("readback", action.kind))
        return self.readback_result


def _temp_receipts(testcase):
    tmp = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmp.cleanup)
    path = Path(tmp.name) / "receipts.jsonl"
    return ReceiptLog(path), path


def _task(*steps, name="inline", approved=False):
    return DesktopTask(name=name, steps=tuple(steps), approved=approved)


class ProbeTests(unittest.TestCase):
    def test_probes_are_honest_about_platform_and_missing_libs(self):
        missing = MissingImporter()
        # Wrong platform never imports the library.
        result = probe_pywinauto(platform_name="Linux", importer=missing)
        self.assertFalse(result.available)
        self.assertIn("Windows", result.reason)
        result = probe_pyobjc_ax(platform_name="Windows", importer=missing)
        self.assertFalse(result.available)
        self.assertIn("macOS", result.reason)
        result = probe_atspi(platform_name="Windows", importer=missing)
        self.assertFalse(result.available)
        self.assertIn("Linux", result.reason)
        # Missing optional library on the right platform is unavailable, named.
        result = probe_pywinauto(platform_name="Windows", importer=missing)
        self.assertFalse(result.available)
        self.assertIn("pywinauto", result.reason)
        result = probe_pyobjc_ax(platform_name="Darwin", importer=missing)
        self.assertFalse(result.available)
        self.assertIn("ApplicationServices", result.reason)
        result = probe_pyautogui(platform_name="Windows", importer=missing)
        self.assertFalse(result.available)
        self.assertIn("pyautogui", result.reason)

    def test_available_probes_with_fake_importer(self):
        result = probe_pywinauto(platform_name="Windows",
                                 importer=MissingImporter(("pywinauto",)))
        self.assertTrue(result.available)
        self.assertEqual(result.library, "pywinauto")
        result = probe_pyobjc_ax(platform_name="Darwin",
                                 importer=MissingImporter(("ApplicationServices",)))
        self.assertTrue(result.available)
        result = probe_pyautogui(platform_name="Windows",
                                 importer=MissingImporter(("pyautogui",)))
        self.assertTrue(result.available)

    def test_linux_probes_require_a_display(self):
        result = probe_atspi(platform_name="Linux", env={},
                             importer=MissingImporter(("pyatspi",)))
        self.assertFalse(result.available)
        self.assertIn("display", result.reason)
        result = probe_pyautogui(platform_name="Linux", env={},
                                 importer=MissingImporter(("pyautogui",)))
        self.assertFalse(result.available)
        self.assertIn("display", result.reason)
        # With a display, missing bindings are still reported honestly.
        result = probe_atspi(platform_name="Linux", env={"DISPLAY": ":0"},
                             importer=MissingImporter())
        self.assertFalse(result.available)
        self.assertIn("AT-SPI", result.reason)
        result = probe_pyautogui(platform_name="Linux", env={"DISPLAY": ":0"},
                                 importer=MissingImporter())
        self.assertFalse(result.available)
        self.assertIn("pyautogui", result.reason)

    def test_linux_atspi_available_via_pyatspi_or_gi(self):
        result = probe_atspi(platform_name="Linux", env={"DISPLAY": ":0"},
                             importer=MissingImporter(("pyatspi",)))
        self.assertTrue(result.available)
        self.assertEqual(result.library, "pyatspi")

        class FakeGi:
            @staticmethod
            def require_version(namespace, version):
                assert (namespace, version) == ("Atspi", "2.0")

        importer = MissingImporter(("gi", "gi.repository.Atspi"))
        importer_present = {"gi": FakeGi(), "gi.repository.Atspi": object()}

        def load(name):
            if name in importer_present:
                return importer_present[name]
            return importer(name)

        result = probe_atspi(platform_name="Linux",
                             env={"WAYLAND_DISPLAY": "wayland-0"}, importer=load)
        self.assertTrue(result.available)
        self.assertEqual(result.library, "gi")

    def test_probe_all_and_unknown_backend(self):
        report = probe_all(platform_name="Linux", env={}, importer=MissingImporter())
        self.assertEqual(set(report), {"windows-uia", "macos-ax", "linux-atspi", "pyautogui"})
        for entry in report.values():
            self.assertFalse(entry["available"])
            self.assertTrue(entry["reason"])
        with self.assertRaises(ValueError):
            probe_desktop("unknown-backend", platform_name="Linux", env={})


class AdapterTests(unittest.TestCase):
    def test_windows_adapter_wires_driver_and_readback_hook(self):
        driver = FakeDriver()
        waits = []
        executor = WindowsUiaExecutor(
            probe=lambda: ProbeResult(True, "test probe"),
            driver=driver, platform_name="Windows", sleeper=waits.append)
        caps = executor.capabilities()
        self.assertTrue(caps.available)
        self.assertTrue(caps.accessibility and caps.input and caps.readback)
        self.assertEqual(caps.actions, DESKTOP_ACTIONS)
        self.assertEqual(executor.observe()[0]["name"], "Save")
        element = executor.locate("Save", "button")
        self.assertEqual(element.ref, 1)
        click = DesktopAction(kind="click", x=20, y=30, target="Save")
        result = executor.act(click)
        self.assertTrue(result.ok and result.dispatched)
        self.assertEqual(driver.actions, [click])
        wait = executor.act(DesktopAction(kind="wait", duration_ms=250))
        self.assertTrue(wait.ok)
        self.assertEqual(waits, [0.25])
        readback = executor.readback(DesktopAction(kind="readback", target="Save"))
        self.assertTrue(readback.ok)
        self.assertEqual(readback.reason, "driver readback")
        hook_calls = []

        def hook(action, exec_):
            hook_calls.append((action.kind, exec_))
            return ReadbackResult(ok=True, reason="hook readback")

        hooked = WindowsUiaExecutor(
            probe=lambda: ProbeResult(True, "test probe"),
            driver=driver, readback_hook=hook)
        self.assertEqual(
            hooked.readback(DesktopAction(kind="readback", target="Save")).reason,
            "hook readback")
        self.assertEqual(hook_calls, [("readback", hooked)])

    def test_unavailable_adapters_fail_closed_with_reason(self):
        missing = MissingImporter()
        cases = [
            (WindowsUiaExecutor(platform_name="Linux", importer=missing), "Windows"),
            (MacosAxExecutor(platform_name="Windows", importer=missing), "macOS"),
            (LinuxAtspiExecutor(platform_name="Linux", env={}, importer=missing), "display"),
            (PyAutoGuiExecutor(platform_name="Linux", env={}, importer=missing), "display"),
        ]
        action = DesktopAction(kind="click", x=1, y=2)
        for executor, _needle in cases:
            with self.subTest(backend=executor.backend):
                caps = executor.capabilities()
                self.assertFalse(caps.available)
                self.assertIn(caps.backend, {
                    "windows-uia", "macos-ax", "linux-atspi", "pyautogui"})
                self.assertTrue(caps.reason)
                self.assertEqual(caps.actions, ())
                with self.assertRaises(DesktopUnavailable) as ctx:
                    executor.observe()
                self.assertIn(caps.reason, str(ctx.exception))
                with self.assertRaises(DesktopUnavailable):
                    executor.act(action)
                with self.assertRaises(DesktopUnavailable):
                    executor.readback(action)

    def test_macos_and_linux_adapters_delegate_to_injected_driver(self):
        for cls in (MacosAxExecutor, LinuxAtspiExecutor):
            with self.subTest(adapter=cls.__name__):
                driver = FakeDriver()
                executor = cls(probe=lambda: ProbeResult(True, "test probe"),
                               driver=driver)
                self.assertTrue(executor.capabilities().available)
                self.assertEqual(executor.observe()[0]["role"], "button")
                self.assertEqual(executor.locate("Save").name, "Save")
                action = DesktopAction(kind="type", text="hello")
                self.assertTrue(executor.act(action).ok)
                self.assertEqual(driver.actions, [action])
                self.assertTrue(executor.readback(
                    DesktopAction(kind="readback", target="Save")).ok)

    def test_pyautogui_capabilities_are_honest(self):
        executor = PyAutoGuiExecutor(probe=lambda: ProbeResult(True, "test probe"))
        caps = executor.capabilities()
        self.assertTrue(caps.available)
        self.assertFalse(caps.accessibility)
        self.assertTrue(caps.input)
        self.assertFalse(caps.readback)
        self.assertNotIn("locate", caps.actions)
        result = executor.readback(DesktopAction(kind="readback", target="Save"))
        self.assertFalse(result.ok)
        self.assertIn("read-back", result.reason)
        hooked = PyAutoGuiExecutor(
            probe=lambda: ProbeResult(True, "test probe"),
            readback_hook=lambda action, ex: ReadbackResult(ok=True, reason="pixel hook"))
        self.assertTrue(hooked.capabilities().readback)
        self.assertTrue(hooked.readback(
            DesktopAction(kind="readback", target="Save")).ok)

    def test_auto_selects_first_available_or_reports_all_reasons(self):
        unavailable = FakeDesktopExecutor(available=False, reason="first unavailable")
        available = FakeDesktopExecutor()
        auto = AutoDesktopExecutor(executors=[unavailable, available])
        self.assertIs(auto.selected, available)
        self.assertTrue(auto.capabilities().available)
        self.assertEqual(auto.observe()[0]["name"], "Save")

        none = AutoDesktopExecutor(executors=[
            FakeDesktopExecutor(available=False, reason="no display"),
            FakeDesktopExecutor(available=False, reason="no lib"),
        ])
        caps = none.capabilities()
        self.assertFalse(caps.available)
        self.assertIn("no display", caps.reason)
        self.assertIn("no lib", caps.reason)
        with self.assertRaises(DesktopUnavailable):
            none.observe()

        headless = AutoDesktopExecutor(platform_name="Linux", env={},
                                       importer=MissingImporter())
        self.assertFalse(headless.capabilities().available)
        self.assertIn("display", headless.capabilities().reason)


class FakeBackendTests(unittest.TestCase):
    def test_fake_backend_capabilities_and_unavailable_fail_closed(self):
        fake = FakeDesktopExecutor()
        caps = fake.capabilities()
        self.assertTrue(caps.available)
        self.assertEqual(caps.backend, "fake")
        self.assertEqual(caps.actions, DESKTOP_ACTIONS)
        self.assertTrue(fake.observe())
        unavailable = FakeDesktopExecutor(available=False, reason="no display")
        self.assertFalse(unavailable.capabilities().available)
        self.assertEqual(unavailable.capabilities().reason, "no display")
        with self.assertRaises(DesktopUnavailable):
            unavailable.observe()
        with self.assertRaises(DesktopUnavailable):
            unavailable.act(DesktopAction(kind="wait", duration_ms=1))
        with self.assertRaises(DesktopUnavailable):
            unavailable.readback(DesktopAction(kind="readback", target="Save"))

    def test_action_parsing_validation_and_hash(self):
        action = DesktopAction.from_dict({"kind": "click", "x": 1, "y": 2})
        self.assertEqual(action.x, 1)
        self.assertEqual(len(action.sha256()), 64)
        self.assertEqual(action.sha256(), DesktopAction.from_dict(action.to_dict()).sha256())
        with self.assertRaises(ValueError):
            DesktopAction.from_dict({"kind": "click", "bogus": 1})
        with self.assertRaises(DesktopActionError):
            validate_action(DesktopAction(kind="click"))
        with self.assertRaises(DesktopActionError):
            validate_action(DesktopAction(kind="scroll"))
        with self.assertRaises(DesktopActionError):
            validate_action(DesktopAction(kind="drag", x=1, y=2))
        with self.assertRaises(DesktopActionError):
            validate_action(DesktopAction(kind="explode"))


class FixtureSuiteTests(unittest.TestCase):
    def setUp(self):
        self.tasks = load_tasks(FIXTURE)

    def test_fixture_has_fifteen_tasks_covering_every_action(self):
        self.assertEqual(len(self.tasks), 15)
        self.assertEqual(len({task.name for task in self.tasks}), 15)
        kinds = {step.kind for task in self.tasks for step in task.steps}
        self.assertEqual(kinds, set(DESKTOP_ACTIONS))

    def test_fifteen_task_fixture_suite_passes_on_fake_backend(self):
        for task in self.tasks:
            for mode in ("dry-run", "live"):
                with self.subTest(task=task.name, mode=mode):
                    receipts, path = _temp_receipts(self)
                    fake = FakeDesktopExecutor()
                    runner = DesktopRunner(fake, receipts, mode=mode)
                    outcome = runner.run_task(task)
                    self.assertTrue(outcome.ok, outcome.reason)
                    self.assertTrue(outcome.available)
                    self.assertEqual(outcome.backend, "fake")
                    self.assertEqual(outcome.mode, mode)
                    self.assertEqual(len(outcome.results), len(task.steps))
                    self.assertEqual(len(outcome.receipt_hashes), len(task.steps) + 1)
                    ok, message = verify(path)
                    self.assertTrue(ok, message)
                    audit = outcome.audit()
                    self.assertTrue(audit["ok"])
                    self.assertEqual(len(audit["steps"]), len(task.steps))
                    self.assertEqual(audit["plan_sha256"], outcome.plan_sha256)
                    for result in outcome.results:
                        if mode == "dry-run":
                            self.assertEqual(result.status, "dry_run")
                            self.assertFalse(result.dispatched)
                        else:
                            self.assertEqual(result.status, "executed", result.detail)
                            self.assertTrue(result.dispatched)
                    if mode == "dry-run":
                        self.assertEqual(fake.observations, 0)
                        self.assertEqual(fake.dispatched, [])
                    else:
                        needs_readback = any(
                            step.kind in WRITE_KINDS or step.kind == "readback"
                            for step in task.steps)
                        if needs_readback:
                            self.assertTrue(outcome.readbacks)

    def test_dry_run_plan_equals_live_action_diff(self):
        for task in self.tasks:
            with self.subTest(task=task.name):
                dry_receipts, dry_path = _temp_receipts(self)
                live_receipts, live_path = _temp_receipts(self)
                dry_fake = FakeDesktopExecutor()
                live_fake = FakeDesktopExecutor()
                dry = DesktopRunner(dry_fake, dry_receipts, "dry-run").run_task(task)
                live = DesktopRunner(live_fake, live_receipts, "live").run_task(task)
                self.assertTrue(dry.ok, dry.reason)
                self.assertTrue(live.ok, live.reason)
                diff = diff_dry_live(dry, live)
                self.assertTrue(diff["same_actions"], diff["mismatches"])
                self.assertTrue(diff["same_length"])
                self.assertTrue(diff["dispatch_only"])
                self.assertEqual(diff["mismatches"], [])
                self.assertEqual(diff["dry_dispatched"], 0)
                self.assertEqual(diff["live_dispatched"], len(live.actions))
                self.assertEqual(dry.actions, live.actions)
                self.assertEqual(dry.plan, live.plan)
                self.assertEqual(dry.plan_sha256, live.plan_sha256)
                self.assertEqual(dry.dispatched, [])
                self.assertEqual(live.dispatched, live.actions)
                self.assertEqual(dry_fake.dispatched, [])
                self.assertNotEqual(dry.receipt_hashes, live.receipt_hashes)
                self.assertTrue(verify(dry_path)[0])
                self.assertTrue(verify(live_path)[0])

    def test_diff_detects_action_mismatch(self):
        dry_receipts, _ = _temp_receipts(self)
        live_receipts, _ = _temp_receipts(self)
        first = _task(DesktopAction(kind="observe"), name="one")
        second = _task(DesktopAction(kind="observe"),
                       DesktopAction(kind="wait", duration_ms=1), name="two")
        dry = DesktopRunner(FakeDesktopExecutor(), dry_receipts, "dry-run").run_task(first)
        live = DesktopRunner(FakeDesktopExecutor(), live_receipts, "live").run_task(second)
        diff = diff_dry_live(dry, live)
        self.assertFalse(diff["same_actions"])
        self.assertFalse(diff["dispatch_only"])
        self.assertTrue(diff["mismatches"])


class RunnerSafetyTests(unittest.TestCase):
    def test_unavailable_backend_is_honest_and_receipted(self):
        receipts, path = _temp_receipts(self)
        task = _task(DesktopAction(kind="observe"), name="unavailable-task")
        fake = FakeDesktopExecutor(available=False, reason="no graphical display")
        outcome = DesktopRunner(fake, receipts, "live").run_task(task)
        self.assertFalse(outcome.available)
        self.assertFalse(outcome.ok)
        self.assertIn("no graphical display", outcome.reason)
        self.assertEqual(outcome.results, [])
        self.assertEqual(outcome.plan, [step.to_dict() for step in task.steps])
        self.assertEqual(outcome.dispatched, [])
        self.assertEqual(fake.observations, 0)
        self.assertEqual(fake.dispatched, [])
        ok, message = verify(path)
        self.assertTrue(ok, message)
        record = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(record["kind"], "desktop.task")
        self.assertFalse(record["payload"]["available"])
        self.assertFalse(record["payload"]["ok"])

    def test_credential_typing_is_blocked_without_dispatch(self):
        receipts, path = _temp_receipts(self)
        fake = FakeDesktopExecutor()
        task = _task(
            DesktopAction(kind="click", x=120, y=70, target="Name"),
            DesktopAction(kind="type", text="my password is hunter2"),
            name="credential-task",
        )
        outcome = DesktopRunner(fake, receipts, "live").run_task(task)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.results[-1].status, "blocked")
        self.assertEqual(fake.typed, [])
        self.assertEqual(len(fake.dispatched), 1)  # only the click dispatched
        self.assertTrue(verify(path)[0])

    def test_confirmation_requires_approval_then_executes(self):
        receipts, _ = _temp_receipts(self)
        fake = FakeDesktopExecutor()
        task = _task(
            DesktopAction(kind="click", x=220, y=150, target="Delete", text="Delete"),
            name="confirm-task",
        )
        runner = DesktopRunner(fake, receipts, "live")
        pending = runner.run_task(task)
        self.assertFalse(pending.ok)
        self.assertEqual(pending.results[0].status, "needs_approval")
        self.assertEqual(fake.dispatched, [])
        approved = runner.run_task(task, approved=True)
        self.assertTrue(approved.ok, approved.reason)
        self.assertEqual(len(fake.dispatched), 1)

    def test_malformed_action_fails_closed(self):
        receipts, _ = _temp_receipts(self)
        fake = FakeDesktopExecutor()
        task = _task(DesktopAction(kind="click"), name="malformed-task")
        outcome = DesktopRunner(fake, receipts, "live").run_task(task)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.results[0].status, "blocked")
        self.assertEqual(fake.dispatched, [])

    def test_missing_locate_target_stops_task(self):
        receipts, _ = _temp_receipts(self)
        fake = FakeDesktopExecutor()
        task = _task(
            DesktopAction(kind="locate", target="Does Not Exist"),
            DesktopAction(kind="click", x=50, y=32),
            name="missing-target",
        )
        outcome = DesktopRunner(fake, receipts, "live").run_task(task)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.results[0].status, "not_found")
        self.assertEqual(len(outcome.results), 1)
        self.assertEqual(fake.dispatched, [])

    def test_readback_hook_failure_fails_write_closed(self):
        receipts, _ = _temp_receipts(self)
        calls = []

        def failing_hook(action, executor):
            calls.append((action.kind, isinstance(executor, FakeDesktopExecutor)))
            return ReadbackResult(ok=False, reason="expected text not observed")

        fake = FakeDesktopExecutor(readback_hook=failing_hook)
        task = _task(
            DesktopAction(kind="click", x=120, y=70, target="Name"),
            DesktopAction(kind="type", text="hello"),
            name="readback-fail",
        )
        outcome = DesktopRunner(fake, receipts, "live").run_task(task)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.results[0].status, "readback_failed")
        self.assertEqual(len(outcome.results), 1)
        self.assertEqual(calls, [("click", True)])
        self.assertTrue(verify(receipts.path)[0])

    def test_executor_error_becomes_blocked_outcome(self):
        receipts, _ = _temp_receipts(self)
        fake = FakeDesktopExecutor(fail_on="click")
        task = _task(DesktopAction(kind="click", x=50, y=32), name="boom")
        outcome = DesktopRunner(fake, receipts, "live").run_task(task)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.results[0].status, "blocked")
        self.assertIn("fake failure", outcome.results[0].detail)

    def test_runner_rejects_unknown_mode(self):
        with self.assertRaises(ValueError):
            DesktopRunner(FakeDesktopExecutor(), mode="guide")


class RegistryTests(unittest.TestCase):
    def test_desktop_builtins_are_registered_and_created_lazily(self):
        registry = default_registry()
        self.assertEqual(
            registry.names("desktop"),
            ["auto", "fake", "linux-atspi", "macos-ax", "pyautogui", "windows-uia"])
        fake = registry.create("desktop", "fake")
        self.assertIsInstance(fake, FakeDesktopExecutor)
        self.assertTrue(fake.capabilities().available)
        auto = registry.create("desktop", "auto", platform_name="Linux", env={})
        self.assertIsInstance(auto, AutoDesktopExecutor)
        self.assertFalse(auto.capabilities().available)


if __name__ == "__main__":
    unittest.main()
