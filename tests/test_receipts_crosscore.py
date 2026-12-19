"""Cross-core receipt compatibility: Rust-written chains verify in Python.

The fixture ``fixtures/rust-receipt.jsonl`` is a real two-record chain written
by the Rust ``ReceiptLog`` (regenerate with the ignored ``write_fixture`` test
in ``rust/src/receipts.rs``). Its hashes are pinned so a change in either
canonicalization shows up here.
"""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.receipts import LEGACY_PIPE, ReceiptLog, verify  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "rust-receipt.jsonl"

# Written by rust/src/receipts.rs `write_fixture`; canonical JSON preimage.
PINNED_HASHES = [
    "0a96b2ef49c8b5a0caca8cd779e2e60898017f8a0884f006d85c0d4a69519e67",
    "12f20297f84fc8df7bc17196e62e33d872f681aeafb59f32fcc387cbd0ed6158",
]


class CrossCoreReceiptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def _lines(self):
        return FIXTURE.read_text(encoding="utf-8").splitlines()

    def test_rust_fixture_is_pinned(self):
        self.assertTrue(FIXTURE.is_file(), FIXTURE)
        recs = [json.loads(line) for line in self._lines() if line.strip()]
        self.assertEqual([rec["hash"] for rec in recs], PINNED_HASHES)
        self.assertEqual([rec["seq"] for rec in recs], [0, 1])
        self.assertEqual(recs[1]["prev"], PINNED_HASHES[0])

    def test_python_verifies_rust_chain(self):
        ok, detail = verify(FIXTURE)
        self.assertTrue(ok, detail)
        self.assertIn("2 records", detail)

    def test_tampering_any_byte_fails(self):
        lines = self._lines()
        self.assertEqual(len(lines), 2)
        for index, line in enumerate(lines):
            for pos, byte in enumerate(line):
                mutant = line[:pos] + ("X" if byte != "X" else "Y") + line[pos + 1:]
                path = self.tmp / f"tamper-{index}-{pos}.jsonl"
                path.write_text("\n".join(lines[:index] + [mutant] + lines[index + 1:]) + "\n",
                                encoding="utf-8")
                try:
                    ok, _ = verify(path)
                except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                    ok = False  # unparseable is a rejection too
                self.assertFalse(ok, f"tamper at line {index} byte {pos} not detected")

    def test_python_written_chain_still_verifies(self):
        path = self.tmp / "python.jsonl"
        log = ReceiptLog(path)
        log.append("session.start", {"mode": "dry-run"})
        log.append("decision", {"b": 1, "a": {"d": 2}, "note": "ok"})
        ok, detail = verify(path)
        self.assertTrue(ok, detail)

    def test_token_count_rejected_in_python(self):
        log = ReceiptLog(self.tmp / "forbidden.jsonl")
        with self.assertRaises(ValueError):
            log.append("stats", {"token_count": 5})
        with self.assertRaises(ValueError):
            log.append("stats", {"usage": {"Token_Count": 5}})

    def test_legacy_pipe_record_still_verifies(self):
        self.assertTrue(LEGACY_PIPE)
        path = self.tmp / "legacy.jsonl"
        # Legacy Rust layout: seq, prev, kind, payload, then hash last.
        rec = {"seq": 0, "prev": "GENESIS", "kind": "session.start", "payload": {"mode": "dry-run"}}
        preimage = f'0|GENESIS|session.start|{json.dumps(rec["payload"], separators=(",", ":"))}'
        rec["hash"] = hashlib.sha256(preimage.encode()).hexdigest()
        path.write_text(json.dumps(rec, separators=(",", ":")) + "\n", encoding="utf-8")
        ok, detail = verify(path)
        self.assertTrue(ok, detail)

    def test_record_matching_no_form_is_rejected(self):
        path = self.tmp / "bogus.jsonl"
        rec = {"seq": 0, "prev": "GENESIS", "kind": "k", "payload": {}, "hash": "0" * 64}
        path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
        ok, _ = verify(path)
        self.assertFalse(ok)

    def test_utf8_canonical_variant_accepted(self):
        # Rust hashes with ensure_ascii=False; the Python writer escapes
        # non-ASCII, so verify must accept the raw-UTF-8 preimage too.
        body = {"seq": 0, "prev": "GENESIS", "kind": "note", "payload": {"s": "caf\u00e9"}}
        digest = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest()
        rec = dict(body, hash=digest)
        path = self.tmp / "utf8.jsonl"
        path.write_text(
            json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
        ok, detail = verify(path)
        self.assertTrue(ok, detail)


if __name__ == "__main__":
    unittest.main()
