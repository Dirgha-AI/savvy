"""Conformance runner tests: synthetic task dirs, stdlib only."""
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.conformance import (  # noqa: E402
    CONFORMANT,
    ERROR,
    NONCONFORMANT,
    TaskResult,
    check,
    load_task,
    main,
    run_program,
)

# The evaluator forwards the last line printed by the program, if any.
EVALUATE = """\
import subprocess
import sys
from pathlib import Path

program = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("program_0")
proc = subprocess.run([sys.executable, str(program / "main.py")],
                      capture_output=True, text=True)
lines = proc.stdout.strip().splitlines()
print(lines[-1] if lines else "")
"""


def _printer(score, passed=True, rc=0):
    """A program that prints one evaluator-style JSON line."""
    payload = json.dumps({"score": score, "passed": passed})
    return f"import sys\nprint({payload!r})\nsys.exit({rc})\n"


BASELINE = _printer(1)
BROKEN = _printer(0.2, passed=False)

SLEEPER = "import time\ntime.sleep(2)\nprint('{\"score\": 1, \"passed\": true}')\n"


class ConformanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="savvy-conformance-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def make_task(self, direction="maximize", baseline=BASELINE, broken=BROKEN,
                  evaluate=EVALUATE, name="task-a"):
        task = self.root / name
        (task / "program_0").mkdir(parents=True)
        (task / "broken_program").mkdir()
        (task / "task.md").write_text("# Task\n", encoding="utf-8")
        (task / "spec.json").write_text(
            json.dumps({"metric": "score", "direction": direction}), encoding="utf-8")
        (task / "evaluate.py").write_text(evaluate, encoding="utf-8")
        (task / "program_0" / "main.py").write_text(baseline, encoding="utf-8")
        (task / "broken_program" / "main.py").write_text(broken, encoding="utf-8")
        return task

    # -- load_task ---------------------------------------------------------

    def test_load_task_ok(self):
        task = self.make_task()
        loaded = load_task(task)
        self.assertEqual(loaded["direction"], "maximize")
        self.assertEqual(loaded["metric"], "score")
        self.assertEqual(loaded["name"], "task-a")

    def test_load_task_missing_required_entries(self):
        task = self.make_task()
        (task / "evaluate.py").unlink()
        with self.assertRaises(FileNotFoundError):
            load_task(task)
        with self.assertRaises(FileNotFoundError):
            load_task(self.root / "does-not-exist")

    def test_load_task_bad_spec(self):
        task = self.make_task()
        (task / "spec.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            load_task(task)
        (task / "spec.json").write_text(json.dumps({"direction": "sideways"}), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_task(task)

    # -- run_program -------------------------------------------------------

    def test_run_program_parses_json_and_float_fallback(self):
        task = self.make_task()
        ok, score, tail = run_program(task, task / "program_0")
        self.assertTrue(ok, tail)
        self.assertEqual(score, 1.0)

        (task / "program_0" / "main.py").write_text("print('0.5')\n", encoding="utf-8")
        ok, score, _ = run_program(task, task / "program_0")
        self.assertTrue(ok)
        self.assertEqual(score, 0.5)

    def test_run_program_does_not_leak_pythonpath(self):
        probe = ("import json, os\n"
                 "print(json.dumps({'score': 1 if 'PYTHONPATH' not in os.environ else 0,"
                 " 'passed': True}))\n")
        task = self.make_task(evaluate=probe)
        with mock.patch.dict(os.environ, {"PYTHONPATH": "src"}):
            ok, score, _ = run_program(task, task / "program_0")
        self.assertTrue(ok)
        self.assertEqual(score, 1.0)

    # -- check -------------------------------------------------------------

    def test_conformant(self):
        result = check(self.make_task())
        self.assertIsInstance(result, TaskResult)
        self.assertEqual(result.status, CONFORMANT, result.detail)
        self.assertTrue(result.baseline_ok)
        self.assertFalse(result.broken_ok)
        self.assertEqual(result.baseline_score, 1.0)
        self.assertEqual(result.broken_score, 0.2)

    def test_nonconformant_when_broken_scores_higher(self):
        result = check(self.make_task(broken=_printer(2)))
        self.assertEqual(result.status, NONCONFORMANT, result.detail)
        self.assertTrue(result.broken_ok)

    def test_nonconformant_when_broken_only_equal(self):
        result = check(self.make_task(broken=_printer(1, passed=False)))
        self.assertEqual(result.status, NONCONFORMANT, result.detail)

    def test_nonconformant_when_baseline_fails(self):
        result = check(self.make_task(baseline=_printer(1, passed=False)))
        self.assertEqual(result.status, NONCONFORMANT, result.detail)
        self.assertFalse(result.baseline_ok)

    def test_minimize_direction(self):
        # Higher is worse when minimizing: broken at 0.5 is a good negative control.
        result = check(self.make_task(direction="minimize",
                                      baseline=_printer(0.2),
                                      broken=_printer(0.5, passed=False)))
        self.assertEqual(result.status, CONFORMANT, result.detail)
        # Broken at 0.1 is better than baseline -> not a valid control.
        result = check(self.make_task(name="task-b", direction="minimize",
                                      baseline=_printer(0.2),
                                      broken=_printer(0.1, passed=False)))
        self.assertEqual(result.status, NONCONFORMANT, result.detail)

    def test_error_on_timeout(self):
        result = check(self.make_task(broken=SLEEPER), timeout_s=1)
        self.assertEqual(result.status, ERROR, result.detail)
        self.assertIsNone(result.broken_score)
        self.assertIn("timed out", result.detail)

    def test_error_on_missing_files(self):
        task = self.make_task()
        (task / "program_0").rename(task / "gone")
        result = check(task)
        self.assertEqual(result.status, ERROR)
        self.assertIn("missing", result.detail)

    def test_error_on_malformed_evaluator_output(self):
        result = check(self.make_task(evaluate="print('banana')\n"))
        self.assertEqual(result.status, ERROR, result.detail)
        self.assertIsNone(result.baseline_score)

    # -- CLI ---------------------------------------------------------------

    def test_main_counts_failures_in_exit_code(self):
        good = self.make_task(name="good")
        bad = self.make_task(name="bad", broken=_printer(2))
        broken_task = self.make_task(name="broken-task", evaluate="print('banana')\n")
        out = StringIO()
        with redirect_stdout(out):
            code = main([str(good), str(bad), str(broken_task)])
        self.assertEqual(code, 2)
        table = out.getvalue()
        self.assertIn("good", table)
        self.assertIn(CONFORMANT, table)
        self.assertIn(NONCONFORMANT, table)
        self.assertIn(ERROR, table)

    def test_main_without_args_returns_usage_code(self):
        with redirect_stderr(StringIO()):
            self.assertEqual(main([]), 2)


if __name__ == "__main__":
    unittest.main()
