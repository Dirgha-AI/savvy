"""Hermetic tests for the opt-in live-desktop acceptance runner."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import live_desktop_tests as live  # noqa: E402


class FakeLoader:
    def __init__(self, suite):
        self.suite = suite
        self.names = None

    def loadTestsFromNames(self, names):
        self.names = list(names)
        return self.suite


def probe():
    """A configured test case which ordinary discovery cannot instantiate."""


def failing_probe():
    raise AssertionError("intentional fake failure")


def skipping_probe():
    raise unittest.SkipTest("accidental live skip")


def expected_failure_probe():
    raise AssertionError("intentional expected failure")


def run_probe(test_case, tmp):
    loader = FakeLoader(unittest.TestSuite([test_case]))
    output = io.StringIO()
    with redirect_stdout(output):
        report = live.run_live_tests(
            ("tests.test_live_desktop",), Path(tmp), "windows",
            environ={"SAVVY_LIVE": "1"}, loader=loader)
    return report, loader, output.getvalue()


class SelectionTests(unittest.TestCase):
    def test_platform_modules_are_explicit(self):
        self.assertEqual(live.platform_name("darwin"), "macos")
        self.assertEqual(live.platform_name("win32"), "windows")
        self.assertEqual(live.modules_for("macos"), ("tests.test_live_desktop",))
        self.assertEqual(live.modules_for("windows"), (
            "tests.test_live_desktop", "tests.test_live_perception"))
        for platform in ("linux", "SunOS"):
            with self.subTest(platform=platform), self.assertRaises(live.LiveTestError):
                live.modules_for(platform)

    def test_refuses_missing_opt_in_wrong_platform_or_unlisted_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases = (
                (dict(environ={}), "without explicit"),
                (dict(environ={"SAVVY_LIVE": "yes"}, platform="linux"), "unsupported"),
            )
            for kwargs, message in cases:
                with self.subTest(message=message), redirect_stderr(io.StringIO()):
                    self.assertEqual(live.main(["--out", tmp], **kwargs), 2)
            with self.assertRaisesRegex(live.LiveTestError, "without explicit"):
                live.run_live_tests(("tests.test_live_desktop",), tmp, "windows",
                                    environ={})
            with self.assertRaisesRegex(live.LiveTestError, "must be selected"):
                live.run_live_tests(("tests.test_live_gate",), tmp, "windows",
                                    environ={"SAVVY_LIVE": "1"})

    def test_bad_main_report_is_not_called_successful(self):
        # The acceptance workflow also enforces SAVVY_LIVE in the step itself.
        with tempfile.TemporaryDirectory() as tmp, redirect_stderr(io.StringIO()):
            self.assertEqual(live.main(["--out", tmp], platform="win32", environ={}), 2)


class EvidenceTests(unittest.TestCase):
    def test_real_script_invocation_loads_from_the_checkout(self):
        # Running scripts/foo.py sets sys.path[0] to scripts/, not the repo.
        # Use a copied script and an isolated test fixture: no real host probe.
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp)
            (checkout / "scripts").mkdir()
            (checkout / "tests").mkdir()
            source = (ROOT / "scripts" / "live_desktop_tests.py").read_text(
                encoding="utf-8")
            # Select a supported runner OS in this isolated no-probe fixture.
            # The real CLI selection/refusal paths are covered separately.
            source = source.replace("name = platform_name(platform)", 'name = "macos"')
            (checkout / "scripts" / "live_desktop_tests.py").write_text(
                source, encoding="utf-8")
            (checkout / "tests" / "test_live_desktop.py").write_text(
                "import unittest\n"
                "class Fixture(unittest.TestCase):\n"
                "    def test_script_imports_namespace_package(self):\n"
                "        self.assertTrue(True)\n", encoding="utf-8")
            env = os.environ.copy()
            env["SAVVY_LIVE"] = "1"
            env.pop("PYTHONPATH", None)
            completed = subprocess.run(
                [sys.executable, "scripts/live_desktop_tests.py", "--out", "out"],
                cwd=checkout, env=env, capture_output=True, text=True,
                check=False, timeout=30)
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            report = json.loads((checkout / "out" / "report.json").read_text(
                encoding="utf-8"))
            self.assertEqual((report["tests_run"], report["passed_tests"]), (1, 1))
            self.assertTrue(report["successful"])

    def test_complete_run_writes_machine_and_human_evidence(self):
        case = unittest.FunctionTestCase(probe)
        with tempfile.TemporaryDirectory() as tmp:
            report, loader, output = run_probe(case, tmp)
            self.assertTrue(report["successful"])
            self.assertEqual((report["planned_tests"], report["tests_run"],
                              report["passed_tests"]), (1, 1, 1))
            self.assertEqual(loader.names, ["tests.test_live_desktop"])
            saved = json.loads((Path(tmp) / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(saved, report)
            self.assertIn("PASSED", output)
            self.assertIn("1/1 run", (Path(tmp) / "live-tests.txt").read_text(
                encoding="utf-8"))

    def test_test_failure_is_not_a_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            report, _, _ = run_probe(unittest.FunctionTestCase(failing_probe), tmp)
            self.assertFalse(report["successful"])
            self.assertEqual(report["passed_tests"], 0)
            self.assertEqual(len(report["failures"]), 1)
            self.assertNotIn("intentional fake failure", json.dumps(report))

    def test_accidental_skip_fails_even_when_unittest_is_successful(self):
        case = unittest.FunctionTestCase(skipping_probe)
        with tempfile.TemporaryDirectory() as tmp:
            report, _, _ = run_probe(case, tmp)
            self.assertFalse(report["successful"])
            self.assertEqual(report["tests_run"], 1)
            self.assertEqual(report["skipped"], [
                {"test": str(case), "reason": "accidental live skip"}])

    def test_expected_failure_is_not_counted_as_a_pass(self):
        case = unittest.FunctionTestCase(expected_failure_probe)
        case.__unittest_expecting_failure__ = True
        with tempfile.TemporaryDirectory() as tmp:
            report, _, _ = run_probe(case, tmp)
            self.assertFalse(report["successful"])
            self.assertEqual(report["passed_tests"], 0)
            self.assertEqual(len(report["expected_failures"]), 1)

    def test_zero_tests_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(live.LiveTestError, "contain no tests"):
                live.run_live_tests(
                    ("tests.test_live_desktop",), Path(tmp), "macos",
                    environ={"SAVVY_LIVE": "1"},
                    loader=FakeLoader(unittest.TestSuite()))


class WorkflowTests(unittest.TestCase):
    def test_macos_and_windows_run_live_tests_and_upload_evidence(self):
        commands = {
            "acceptance-macos.yml": "python3 scripts/live_desktop_tests.py "
                                    '--out "$RUNNER_TEMP/gate-out/live-tests"',
            "acceptance-windows.yml": "python scripts/live_desktop_tests.py "
                                      "--out gate-out/live-tests",
        }
        for filename, command in commands.items():
            with self.subTest(workflow=filename):
                text = (ROOT / ".github" / "workflows" / filename).read_text(
                    encoding="utf-8")
                self.assertIn("Opt-in live desktop tests (SAVVY_LIVE=1)", text)
                self.assertIn('SAVVY_LIVE: "1"', text)
                self.assertEqual(text.count('SAVVY_LIVE: ""'), 1)
                self.assertIn(command, text)
                self.assertIn("tests/test_live_desktop.py", text)
                self.assertIn("tests/test_live_desktop_ci.py", text)
                self.assertIn("if-no-files-found: error", text)

    def test_workflow_triggers_exist_and_cover_the_screen_driver(self):
        for filename in ("acceptance-macos.yml", "acceptance-windows.yml"):
            text = (ROOT / ".github" / "workflows" / filename).read_text(
                encoding="utf-8")
            for line in text.splitlines():
                if line.strip().startswith("- '"):
                    path = line.strip()[2:].strip("'")
                    self.assertTrue(
                        (ROOT / path).is_file(),
                        f"{filename} references missing path {path}")
        text = (ROOT / ".github" / "workflows" / "acceptance-windows.yml").read_text(
            encoding="utf-8")
        self.assertIn("src/savvy/drivers/screen_win.py", text)


if __name__ == "__main__":
    unittest.main()
