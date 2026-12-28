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

    def test_missing_dataset_or_package_exits_2(self):
        err = io.StringIO()
        with redirect_stderr(err):
            rc = main(["evaluate-pair", "--pair-id", "x", "--base", "yes", "--twin", "no",
                       "--dataset", "/nonexistent/twinsight-dataset"])
        self.assertEqual(rc, 2)
        message = err.getvalue()
        self.assertTrue("savvy-twinsight" in message or "dataset not found" in message, message)

    def test_resolve_dataset_prefers_explicit_path(self):
        self.assertEqual(_resolve_twinsight_dataset("/tmp/x"), Path("/tmp/x"))

    def test_help_lists_evaluate_pair(self):
        out = io.StringIO()
        from contextlib import redirect_stdout
        with redirect_stdout(out):
            self.assertEqual(main(["--help"]), 0)
        self.assertIn("evaluate-pair", out.getvalue())


if __name__ == "__main__":
    unittest.main()
