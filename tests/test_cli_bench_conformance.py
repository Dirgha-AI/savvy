"""Subprocess tests: `savvy conformance` and `savvy benchmark` top-level CLI wiring."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
BENCH_FIXTURES = REPO_ROOT / "tests" / "fixtures" / "bench"


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(SRC_ROOT), env.get("PYTHONPATH", "")) if part)
    return subprocess.run(
        [sys.executable, "-m", "savvy.cli", *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )


class CliBenchConformanceTests(unittest.TestCase):
    def test_top_level_help_lists_benchmark_and_conformance(self):
        proc = _run_cli("--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("benchmark", proc.stdout)
        self.assertIn("conformance", proc.stdout)

    def test_subcommand_help_exits_zero(self):
        for name in ("benchmark", "conformance"):
            with self.subTest(command=name):
                proc = _run_cli(name, "--help")
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_benchmark_subcommand_runs_fixture_pack_with_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "report.json"
            receipts = Path(tmp) / "receipts.jsonl"
            proc = _run_cli(
                "benchmark",
                str(BENCH_FIXTURES / "pack-50.jsonl"),
                "--baseline", str(BENCH_FIXTURES / "baseline.json"),
                "--report", str(report),
                "--receipts", str(receipts),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("50/50 (1.000)", proc.stdout)
            self.assertIn("regression gate: PASS", proc.stdout)
            self.assertTrue(report.is_file())
            self.assertTrue(receipts.is_file())


if __name__ == "__main__":
    unittest.main()
