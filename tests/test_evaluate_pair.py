"""`savvy evaluate-pair` facade: argument handling and the missing-package path.

The end-to-end scoring path lives in packages/savvy-twinsight/tests/
test_savvy_facade.py and runs in the twinsight CI job where both packages are
installed; here we pin the stdlib-only CLI contract.
"""
import io
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.cli import _resolve_twinsight_dataset, main  # noqa: E402


class EvaluatePairCliTests(unittest.TestCase):
    def test_help_exits_zero(self):
        from contextlib import redirect_stdout
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            main(["evaluate-pair", "--help"])
        self.assertEqual(ctx.exception.code, 0)

    def test_missing_package_exits_2(self):
        import builtins
        from unittest import mock

        real_import = builtins.__import__

        def blocked(name, *args, **kwargs):
            if name == "twinsight" or name.startswith("twinsight."):
                raise ImportError("blocked for test")
            return real_import(name, *args, **kwargs)

        err = io.StringIO()
        with mock.patch("builtins.__import__", side_effect=blocked), redirect_stderr(err):
            rc = main(["evaluate-pair", "--pair-id", "x", "--base", "yes", "--twin", "no"])
        self.assertEqual(rc, 2)
        self.assertIn("savvy-twinsight", err.getvalue())

    def test_missing_dataset_exits_2(self):
        try:
            import twinsight.evaluate  # noqa: F401
        except ImportError:
            self.skipTest("savvy-twinsight not installed")
        err = io.StringIO()
        with redirect_stderr(err):
            rc = main(["evaluate-pair", "--pair-id", "x", "--base", "yes", "--twin", "no",
                       "--dataset", "/nonexistent/twinsight-dataset"])
        self.assertEqual(rc, 2)
        self.assertIn("dataset not found", err.getvalue())

    def test_resolve_dataset_requires_tasks_jsonl(self):
        import tempfile
        self.assertIsNone(_resolve_twinsight_dataset("/nonexistent/twinsight-dataset"))
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "tasks.jsonl").write_text("{}\n", encoding="utf-8")
            self.assertEqual(_resolve_twinsight_dataset(tmp), Path(tmp))

    def test_help_lists_evaluate_pair(self):
        out = io.StringIO()
        from contextlib import redirect_stdout
        with redirect_stdout(out):
            self.assertEqual(main(["--help"]), 0)
        self.assertIn("evaluate-pair", out.getvalue())


if __name__ == "__main__":
    unittest.main()
