"""Onboarding CLI tests: `savvy doctor`, `savvy demo` (stdlib-only, offline)."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from savvy import cli  # noqa: E402
from savvy.onboarding import (  # noqa: E402
    FAIL, PASS, WARN, apply_fixes, find_chrome, format_doctor, run_demo, run_doctor,
)
from savvy.receipts import verify  # noqa: E402


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / "savvy-home"

    def test_without_fix_missing_home_is_warning_not_failure(self):
        result = run_doctor(env={"SAVVY_HOME": str(self.home)}, home=self.home,
                            platform_name="Windows")
        checks = {c["name"]: c for c in result["checks"]}
        self.assertEqual(checks["home"]["status"], WARN)
        self.assertTrue(result["ok"])  # optional tools never fail the doctor
        self.assertEqual(result["summary"][FAIL], 0)

    def test_fix_creates_home_and_safe_default_config(self):
        result = run_doctor(fix=True, env={"SAVVY_HOME": str(self.home)}, home=self.home)
        checks = {c["name"]: c for c in result["checks"]}
        self.assertEqual(checks["home"]["status"], PASS)
        config_path = self.home / "config.json"
        self.assertTrue(config_path.is_file())
        config = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(config["mode"], "dry-run")
        self.assertNotIn("api_key", config)
        self.assertTrue((self.home / "receipts").is_dir())
        self.assertTrue(any("wrote" in note for note in result["fixed"]))
        # idempotent: second run keeps the existing config
        again = apply_fixes(self.home)
        self.assertTrue(any("kept existing" in note for note in again))

    def test_invalid_config_fails_doctor(self):
        result = run_doctor(env={"SAVVY_MAX_SESSIONS": "0"}, home=self.home)
        checks = {c["name"]: c for c in result["checks"]}
        self.assertEqual(checks["config"]["status"], FAIL)
        self.assertFalse(result["ok"])

    def test_core_self_checks_pass(self):
        result = run_doctor(fix=True, env={"SAVVY_HOME": str(self.home)}, home=self.home)
        checks = {c["name"]: c for c in result["checks"]}
        for name in ("python", "config", "home", "gate", "receipts"):
            self.assertEqual(checks[name]["status"], PASS, f"{name}: {checks[name]}")
        self.assertIn("rm -rf -> block", checks["gate"]["detail"])

    def test_format_doctor_has_readable_lines(self):
        result = run_doctor(fix=True, env={"SAVVY_HOME": str(self.home)}, home=self.home)
        text = format_doctor(result)
        self.assertIn("[PASS]", text)
        self.assertIn("Summary:", text)
        self.assertIn("environment ready", text)

    def test_find_chrome_returns_existing_path_or_none(self):
        chrome = find_chrome()
        if chrome is not None:
            self.assertTrue(Path(chrome).exists())

    def test_doctor_json_cli_and_exit_code(self):
        with mock.patch.dict(os.environ, {"SAVVY_HOME": str(self.home)}, clear=False):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli.main(["doctor", "--fix", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual({c["name"] for c in payload["checks"]} >= {"python", "gate", "receipts"}, True)


class DemoTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_offline_demo_gates_receipts_and_replays(self):
        out = self.tmp / "demo-out"
        result = run_demo(out, verbose=False)
        self.assertTrue(result["chain_ok"])
        self.assertGreaterEqual(result["records"], 8)
        self.assertEqual(result["replay"], {"ok": True, "steps": 2, "succeeded": 2, "model_calls": 0})
        self.assertTrue(result["lines"][-1].startswith("PASS: chain ok"))
        ok, message = verify(out / "receipts.jsonl")
        self.assertTrue(ok, message)
        # blocked action never became a workflow step; both verified clicks did
        text = (out / "receipts.jsonl").read_text(encoding="utf-8")
        self.assertIn('"decision": "block"', text)
        self.assertIn('"status": "blocked"', text)
        self.assertIn('"kind": "replay"', text)

    def test_demo_cli_quiet_prints_only_summary(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["demo", "--out", str(self.tmp / "d"), "--quiet"])
        self.assertEqual(code, 0)
        lines = [line for line in out.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertIn("PASS:", lines[0])
        self.assertIn("0 model calls", lines[0])

    def test_demo_cli_verbose_mentions_each_gate_decision(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["demo", "--out", str(self.tmp / "d2")])
        self.assertEqual(code, 0)
        text = out.getvalue()
        for needle in ("gate   allow", "gate   confirm", "gate   block", "human approval", "replay 2/2"):
            self.assertIn(needle, text)

    def test_unknown_command_and_help(self):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["bogus"]), 2)
            self.assertEqual(cli.main(["--help"]), 0)
        self.assertIn("doctor", out.getvalue())
        self.assertIn("unknown command: bogus", err.getvalue())


if __name__ == "__main__":
    unittest.main()
