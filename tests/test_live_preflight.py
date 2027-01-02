"""Live-gate preflight tests: a missing binary/display fails the job, never skips.

Hermetic: the executable lookup, importer and command runner are injected, so
nothing here touches the host OS or the network.
"""
import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import live_preflight  # noqa: E402

WORKFLOWS = ROOT / ".github" / "workflows"


def run_preflight(argv, **checks):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = live_preflight.main(argv, **checks)
    return code, out.getvalue(), err.getvalue()


class PreflightTests(unittest.TestCase):
    def all_present(self, name):
        return f"/usr/bin/{name}"

    def test_linux_platform_passes_when_every_prerequisite_exists(self):
        results = live_preflight.run_checks(
            "linux", which=self.all_present, importer=lambda module: True)
        self.assertEqual([r.name for r in results],
                         ["xvfb", "xdotool", "dbus", "at_spi"])
        self.assertTrue(all(r.ok for r in results), results)
        code, out, _ = run_preflight(
            ["--platform", "linux"], which=self.all_present,
            importer=lambda module: True)
        self.assertEqual(code, 0)
        self.assertIn("PASSED (4/4 checks)", out)

    def test_missing_linux_display_binary_fails_with_a_remedy(self):
        code, out, err = run_preflight(
            ["--platform", "linux"],
            which=lambda name: None if name == "Xvfb" else self.all_present(name),
            importer=lambda module: True)
        self.assertEqual(code, 1)
        self.assertIn("FAILED (3/4 checks)", out)
        self.assertIn("[fail] xvfb", err)
        self.assertIn("fix: sudo apt-get install -y xvfb", err)
        self.assertIn("live checks would skip", err)

    def test_missing_atspi_bridge_fails_closed(self):
        results = live_preflight.run_checks(
            "linux", which=self.all_present, importer=lambda module: False)
        at_spi = next(r for r in results if r.name == "at_spi")
        self.assertFalse(at_spi.ok)
        self.assertIn("python3-gi gir1.2-atspi-2.0", at_spi.remedy)

    def test_missing_chrome_on_windows_fails_instead_of_skipping(self):
        def no_chrome(target):
            return None if "chrom" in target.lower() else target

        code, out, err = run_preflight(
            ["--platform", "windows"], which=no_chrome, importer=lambda m: True,
            runner=lambda argv: (0, "ok"))
        self.assertEqual(code, 1)
        self.assertIn("[fail] chrome", err)
        self.assertIn("install Google Chrome or set CHROME_PATH", err)
        self.assertNotIn("PASSED", out)

    def test_windows_uia_command_failure_is_a_missing_prerequisite(self):
        results = live_preflight.run_checks(
            "windows", which=self.all_present, importer=lambda m: True,
            runner=lambda argv: (1, "assembly not found"))
        uia = next(r for r in results if r.name == "uiautomation")
        self.assertFalse(uia.ok)
        self.assertIn("failed (exit 1)", uia.detail)
        self.assertTrue(uia.remedy)

    def test_macos_requires_osascript_and_reports_json(self):
        code, out, _ = run_preflight(
            ["--platform", "macos", "--json"], which=self.all_present,
            importer=lambda m: True, runner=lambda argv: (0, "ok"))
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["passed"])
        self.assertEqual([c["name"] for c in payload["checks"]],
                         ["osascript", "python3"])

    def test_unknown_platform_is_a_usage_error(self):
        code, _, err = run_preflight(["--platform", "plan9"])
        self.assertEqual(code, 2)
        self.assertIn("unsupported platform", err)


class WorkflowPreflightTests(unittest.TestCase):
    """Every live workflow runs the preflight before the gate it guards."""

    PREFLIGHT = "scripts/live_preflight.py --platform"

    def workflow(self, name):
        return (WORKFLOWS / name).read_text(encoding="utf-8")

    def test_live_ci_runs_preflight_before_the_gate_and_selftests_the_verifier(self):
        text = self.workflow("live-ci.yml")
        jobs = text.index("jobs:")
        preflight = text.index(self.PREFLIGHT, jobs)
        gate = text.index("scripts/live_ci_verify.py --platform", jobs)
        self.assertLess(preflight, gate)
        self.assertIn("scripts/live_ci_verify.py --selftest", text)

    def test_each_acceptance_workflow_preflights_its_platform(self):
        cases = (
            ("acceptance-linux.yml", "linux", "scripts/linux_live_gate.sh"),
            ("acceptance-macos.yml", "macos", "savvy.live_gate --live"),
            ("acceptance-windows.yml", "windows", "savvy.live_gate --live"),
        )
        for name, platform, gate in cases:
            with self.subTest(workflow=name):
                text = self.workflow(name)
                jobs = text.index("jobs:")
                step = f"{self.PREFLIGHT} {platform}"
                self.assertIn(step, text[jobs:])
                self.assertLess(text.index(step, jobs), text.index(gate, jobs))


if __name__ == "__main__":
    unittest.main()
