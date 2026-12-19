"""Demo runner tests: offline run, counts, quiet mode, determinism, fail-closed chain."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import run_demo as demo  # noqa: E402


def _run(out: Path, verbose: bool = True):
    buf = io.StringIO()
    with redirect_stdout(buf):
        result = demo.run_demo(out, verbose=verbose)
    return buf.getvalue(), result


class RunDemoTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "demo"

    def test_offline_run_returns_verified_summary(self):
        text, result = _run(self.out)
        self.assertTrue(result["chain_ok"])
        self.assertGreaterEqual(result["records"], 3)
        self.assertEqual(result["kept"], 2)
        self.assertEqual(result["dropped"], 1)
        self.assertTrue(Path(result["receipts"]).exists())
        self.assertIn("chain ok (", text)
        self.assertIn("replay: 0 model calls, chain ok", text)

    def test_every_line_carries_a_d3_beat(self):
        text, _ = _run(self.out)
        for line in text.splitlines():
            self.assertRegex(line, r"^\[\d\] ")

    def test_quiet_prints_only_the_summary(self):
        text, result = _run(self.out, verbose=False)
        lines = [line for line in text.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("[8] summary:"))
        self.assertIn("chain ok (", lines[0])
        self.assertEqual((result["kept"], result["dropped"]), (2, 1))

    def test_rerun_same_dir_starts_a_fresh_chain(self):
        _, first = _run(self.out)
        _, second = _run(self.out)
        self.assertEqual(first["records"], second["records"])

    def test_cli_quiet_returns_zero_and_one_line(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = demo.main(["--out", str(self.out), "--quiet"])
        self.assertEqual(code, 0)
        self.assertEqual(len(buf.getvalue().strip().splitlines()), 1)

    def test_tampered_receipt_fails_closed(self):
        _, result = _run(self.out)
        path = Path(result["receipts"])
        lines = path.read_text(encoding="utf-8").splitlines()
        record = json.loads(lines[-1])
        record["payload"]["status"] = "executed"  # tamper, do not re-hash
        lines[-1] = json.dumps(record, sort_keys=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        err = io.StringIO()
        with redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:
                demo._verify_or_exit(path)
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("hash mismatch", err.getvalue())


if __name__ == "__main__":
    unittest.main()
