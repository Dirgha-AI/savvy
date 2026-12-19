"""Bench-table tests: receipt loading, normalization, GPU cost, markdown totals, ordering."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from bench_table import (  # noqa: E402
    RATES, cost, load_receipts, normalize, to_markdown,
)


def receipt(model="m-1", kind="savvy-phase0-screenspot", n=100,
            xywh=0.50, xyxy=0.70, gpu="L4", hours=1.0, **extra):
    r = {"kind": kind, "model": model, "samples": n,
         "accuracy_xywh": xywh, "accuracy_xyxy": xyxy,
         "gpu": gpu, "gpu_hours_wall": hours}
    r.update(extra)
    return r


class BenchTableTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def write(self, name, payload):
        p = self.tmp / name
        text = payload if isinstance(payload, str) else json.dumps(payload)
        p.write_text(text, encoding="utf-8")
        return p

    def test_load_receipts_skips_malformed(self):
        good = self.write("good.json", {"receipt": receipt(), "rows": []})
        bad_json = self.write("bad.json", "{not json")
        no_receipt = self.write("no_receipt.json", {"rows": []})
        wrong_type = self.write("wrong.json", {"receipt": [1, 2]})
        missing = self.tmp / "missing.json"

        err = io.StringIO()
        with redirect_stderr(err):
            loaded = load_receipts([str(good), str(bad_json), str(no_receipt),
                                    str(wrong_type), str(missing)])

        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0]["model"], "m-1")
        warnings = err.getvalue()
        for name in ("bad.json", "no_receipt.json", "wrong.json", "missing.json"):
            self.assertIn(name, warnings)
        self.assertNotIn("good.json", warnings)

    def test_normalize_pro_prefers_xyxy(self):
        pro = normalize(receipt(kind="savvy-phase0-screenspot-pro"))
        self.assertEqual(pro["accuracy"], 0.70)
        plain = normalize(receipt(kind="savvy-phase0-screenspot"))
        self.assertEqual(plain["accuracy"], 0.50)
        self.assertEqual(plain["model"], "m-1")
        self.assertEqual(plain["samples"], 100)
        self.assertEqual(plain["gpu"], "L4")
        self.assertEqual(plain["gpu_hours_wall"], 1.0)

    def test_normalize_pro_falls_back_to_xywh(self):
        r = receipt(kind="savvy-phase0-screenspot-pro")
        del r["accuracy_xyxy"]
        self.assertEqual(normalize(r)["accuracy"], 0.50)

    def test_normalize_missing_fields(self):
        row = normalize({})
        self.assertEqual(row["model"], "n/a")
        self.assertEqual(row["kind"], "n/a")
        self.assertIsNone(row["accuracy"])
        self.assertIsNone(row["gpu"])

    def test_cost_known_and_unknown_gpu(self):
        self.assertAlmostEqual(cost(2.0, "L4"), 2 * 0.742)
        self.assertAlmostEqual(cost(1.5, "L40S"), 1.5 * 1.991)
        self.assertIsNone(cost(1.0, "RTX-9090"))
        self.assertIsNone(cost(None, "L4"))
        self.assertIsNone(cost(1.0, None))
        self.assertEqual(RATES["H100"], 4.291)

    def test_markdown_rows_and_na(self):
        table = to_markdown([
            receipt(model="known", gpu="L4", hours=1.0),
            receipt(model="unknown", gpu="Mystery", hours=2.0),
            receipt(model="no-hours", gpu="L4", hours=None),
        ])
        self.assertIn("| Model | Suite | N | Accuracy | GPU | GPU-h | Est. cost |", table)
        self.assertIn("$0.74", table)          # 1 h on L4
        self.assertIn("n/a", table)            # unknown GPU / missing hours
        self.assertIn("50.00%", table)
        self.assertIn("| 100 |", table)

    def test_markdown_totals(self):
        table = to_markdown([
            receipt(model="a", gpu="L4", hours=1.0),    # $0.742
            receipt(model="b", gpu="L40S", hours=1.0),  # $1.991
            receipt(model="c", gpu="Mystery", hours=1.0),  # hours count, cost unknown
        ])
        self.assertIn("3.00 GPU-h", table)
        self.assertIn("$2.73", table)

    def test_markdown_empty(self):
        table = to_markdown([])
        self.assertIn("0.00 GPU-h", table)
        self.assertIn("$0.00", table)

    def test_ordering_is_deterministic(self):
        receipts = [
            receipt(model="low", kind="suite-a", xywh=0.10),
            receipt(model="high", kind="suite-a", xywh=0.90),
            receipt(model="tie-b", kind="suite-a", xywh=0.90),
            receipt(model="only-b", kind="suite-b", xywh=0.50),
        ]
        forward = to_markdown(receipts)
        backward = to_markdown(list(reversed(receipts)))
        self.assertEqual(forward, backward)
        self.assertLess(forward.index("high"), forward.index("tie-b"))
        self.assertLess(forward.index("tie-b"), forward.index("low"))
        self.assertLess(forward.index("low"), forward.index("only-b"))

    def test_cli_prints_and_writes_out(self):
        from bench_table import main
        p = self.write("r.json", {"receipt": receipt(), "rows": []})
        out = self.tmp / "table.md"
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(main([str(p), "--out", str(out)]), 0)
        self.assertIn("| Model |", stdout.getvalue())
        self.assertEqual(out.read_text(encoding="utf-8"), stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
