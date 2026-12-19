"""Receipt schema tests: record validation + chain invariants, stdlib only."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.receipts import ReceiptLog, _hash  # noqa: E402
from savvy.receipt_schema import validate_chain, validate_receipt  # noqa: E402


def _valid_record(**overrides):
    rec = {"seq": 0, "prev": "GENESIS", "kind": "decision", "payload": {"note": "ok"}}
    rec["hash"] = _hash(rec)
    rec.update(overrides)
    return rec


class ReceiptRecordTests(unittest.TestCase):
    def test_valid_record_passes(self):
        self.assertEqual(validate_receipt(_valid_record()), [])

    def test_missing_required_key(self):
        rec = _valid_record()
        del rec["kind"]
        errors = validate_receipt(rec)
        self.assertTrue(any("missing" in e and "kind" in e for e in errors), errors)

    def test_unexpected_key(self):
        errors = validate_receipt(_valid_record(extra=1))
        self.assertTrue(any("unexpected" in e for e in errors), errors)

    def test_field_type_errors(self):
        cases = {
            "seq": ("zero", "seq"),
            "prev": (7, "prev"),
            "kind": ("", "kind"),
            "payload": ([], "payload"),
            "hash": (42, "hash"),
        }
        for field, (bad, needle) in cases.items():
            with self.subTest(field=field):
                errors = validate_receipt(_valid_record(**{field: bad}))
                self.assertTrue(errors)
                self.assertTrue(any(needle in e for e in errors), errors)

    def test_negative_and_bool_seq(self):
        for bad in (-1, True):
            with self.subTest(seq=bad):
                errors = validate_receipt(_valid_record(seq=bad))
                self.assertTrue(any("seq" in e for e in errors), errors)

    def test_bad_hash_pattern(self):
        for bad in ("A" * 64, "abc", "g" * 64):
            with self.subTest(hash=bad):
                errors = validate_receipt(_valid_record(hash=bad))
                self.assertTrue(any("hash" in e for e in errors), errors)

    def test_bad_prev_pattern(self):
        errors = validate_receipt(_valid_record(prev="genesis"))
        self.assertTrue(any("prev" in e for e in errors), errors)

    def test_forbidden_payload_key(self):
        for key in ("screenshot", "API_KEY", "auth_token", "password", "credential"):
            with self.subTest(key=key):
                errors = validate_receipt(_valid_record(payload={key: "x"}))
                self.assertTrue(any("forbidden" in e for e in errors), errors)


class ReceiptChainTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "receipts.jsonl"

    def _real_chain(self, n=3):
        log = ReceiptLog(self.path)
        for i in range(n):
            log.append("step", {"i": i})
        return self.path

    def _lines(self):
        return self.path.read_text(encoding="utf-8").splitlines()

    def _write(self, lines):
        self.path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_real_receiptlog_chain_validates(self):
        self._real_chain(3)
        ok, errors = validate_chain(self.path)
        self.assertTrue(ok, errors)
        self.assertEqual(errors, [])

    def test_tampered_line_detected(self):
        self._real_chain(3)
        lines = self._lines()
        rec = json.loads(lines[1])
        rec["payload"]["i"] = 999
        lines[1] = json.dumps(rec, sort_keys=True)
        self._write(lines)
        ok, errors = validate_chain(self.path)
        self.assertFalse(ok)
        self.assertTrue(any("hash mismatch" in e for e in errors), errors)
        self.assertTrue(all(e.startswith("line ") for e in errors), errors)

    def test_seq_gap_detected(self):
        self._real_chain(3)
        lines = self._lines()
        del lines[1]
        self._write(lines)
        ok, errors = validate_chain(self.path)
        self.assertFalse(ok)
        self.assertTrue(any("seq gap" in e for e in errors), errors)

    def test_prev_mismatch_detected(self):
        self._real_chain(3)
        lines = self._lines()
        rec = json.loads(lines[2])
        rec["prev"] = "GENESIS"
        lines[2] = json.dumps(rec, sort_keys=True)
        self._write(lines)
        ok, errors = validate_chain(self.path)
        self.assertFalse(ok)
        self.assertTrue(any("prev mismatch" in e for e in errors), errors)

    def test_invalid_json_line_detected(self):
        self._real_chain(1)
        self._write(self._lines() + ["{not json"])
        ok, errors = validate_chain(self.path)
        self.assertFalse(ok)
        self.assertTrue(any(e.startswith("line 2:") and "invalid JSON" in e for e in errors), errors)


class ReceiptSchemaFileTests(unittest.TestCase):
    def test_schema_is_draft_2020_12(self):
        path = Path(__file__).resolve().parents[1] / "schema" / "receipt.schema.json"
        schema = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertEqual(set(schema["required"]), {"seq", "prev", "kind", "payload", "hash"})
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["properties"]["hash"]["pattern"], "^[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
