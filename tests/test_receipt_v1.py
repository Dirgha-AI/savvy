"""Signed receipt v1 tests: frozen vectors, schema, tamper rejection, resume."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.anchor import NullAnchor, verify_anchor  # noqa: E402
from savvy.clock import FakeClock  # noqa: E402
from savvy.jcs import canonical_jcs  # noqa: E402
from savvy.receipt_v1 import (  # noqa: E402
    DuplicateKeyError,
    Ed25519Signer,
    Ed25519Verifier,
    ReceiptLogV1,
    key_id_for,
    make_record,
    record_hash,
    signing_preimage,
    validate_v1_record,
    verify_v1,
)
from savvy.receipts import ReceiptLog  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "receipt_v1_vectors.json"


def _fixture():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class ReceiptV1VectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.vectors = _fixture()
        self.seed = bytes.fromhex(self.vectors["seed_hex"])
        self.signer = Ed25519Signer(self.seed)
        self.pub = bytes.fromhex(self.vectors["public_key_hex"])

    def test_frozen_key_material(self):
        self.assertEqual(self.signer.public_key, self.pub)
        self.assertEqual(self.signer.key_id, self.vectors["key_id"])
        self.assertEqual(self.signer.key_id, key_id_for(self.pub))

    def test_frozen_chain_reproduces_exactly(self):
        path = self.dir / "v1.jsonl"
        clock = FakeClock([1000, 1010, 1020])
        log = ReceiptLogV1(path, self.signer, anchor=NullAnchor(clock=clock), clock=clock)
        records = []
        for entry in self.vectors["records"]:
            rec = log.append(entry["kind"], entry["payload"])
            records.append(rec)
        lines = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines, [entry["line"] for entry in self.vectors["records"]])
        for rec, entry in zip(records, self.vectors["records"]):
            self.assertEqual(rec["hash"], entry["hash"])
            self.assertEqual(rec["sig"]["value"], entry["signature_hex"])
            self.assertEqual(record_hash(rec), entry["hash"])
            self.assertEqual(validate_v1_record(rec), [])
        ok, errors = verify_v1(path, self.pub)
        self.assertTrue(ok, errors)
        ok, errors = verify_v1(path, Ed25519Verifier(self.pub))
        self.assertTrue(ok, errors)
        ok, errors = verify_v1(path, self.pub.hex())
        self.assertTrue(ok, errors)
        proof = log.anchor()
        self.assertEqual(proof.kind, self.vectors["anchor"]["kind"])
        self.assertEqual(proof.seq, self.vectors["anchor"]["seq"])
        self.assertEqual(proof.head_hash, self.vectors["anchor"]["head_hash"])
        self.assertEqual(proof.anchored_at_ms, self.vectors["anchor"]["anchored_at_ms"])
        self.assertEqual(proof.proof, self.vectors["anchor"]["proof"])
        self.assertTrue(verify_anchor(proof, proof.head_hash))

    def test_signing_preimage_is_domain_separated_and_covers_hash(self):
        rec = self.vectors["records"][0]
        full = dict(rec)
        full["v"] = 1
        full["sig"] = {"alg": "Ed25519", "key_id": self.vectors["key_id"],
                       "value": rec["signature_hex"]}
        preimage = signing_preimage(full)
        self.assertTrue(preimage.startswith(b"savvy-receipt-v1\x00"))
        body = {k: full[k] for k in ("v", "seq", "prev", "kind", "payload", "hash")}
        self.assertEqual(preimage[len(b"savvy-receipt-v1\x00"):], canonical_jcs(body))

    def test_schema_file_is_frozen_contract(self):
        path = Path(__file__).resolve().parents[1] / "schema" / "receipt-v1.schema.json"
        schema = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertEqual(set(schema["required"]),
                         {"v", "seq", "prev", "kind", "payload", "hash", "sig"})
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["properties"]["v"]["const"], 1)
        sig = schema["properties"]["sig"]
        self.assertEqual(set(sig["required"]), {"alg", "key_id", "value"})
        self.assertFalse(sig["additionalProperties"])
        self.assertEqual(sig["properties"]["alg"]["const"], "Ed25519")
        self.assertEqual(sig["properties"]["key_id"]["pattern"], "^ed25519:[0-9a-f]{64}$")
        self.assertEqual(sig["properties"]["value"]["pattern"], "^[0-9a-f]{128}$")


class ReceiptV1LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.path = self.dir / "receipts-v1.jsonl"
        self.seed = bytes.fromhex(_fixture()["seed_hex"])
        self.signer = Ed25519Signer(self.seed)

    def _chain(self, n=3):
        log = ReceiptLogV1(self.path, self.signer)
        for i in range(n):
            log.append("step", {"i": i})
        return log

    def test_resume_continues_verified_chain(self):
        self._chain(2)
        resumed = ReceiptLogV1(self.path, self.signer)
        self.assertEqual(resumed.head().seq, 1)
        resumed.append("step", {"i": 2})
        ok, errors = verify_v1(self.path, self.signer.public_key)
        self.assertTrue(ok, errors)
        lines = self.path.read_text(encoding="utf-8").splitlines()
        records = [json.loads(line) for line in lines]
        self.assertEqual([r["seq"] for r in records], [0, 1, 2])
        self.assertEqual(records[2]["prev"], records[1]["hash"])

    def test_resume_refuses_tampered_existing_chain(self):
        self._chain(2)
        lines = self.path.read_text(encoding="utf-8").splitlines()
        rec = json.loads(lines[0])
        rec["payload"]["i"] = 99
        lines[0] = canonical_jcs(rec).decode("utf-8")
        self.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            ReceiptLogV1(self.path, self.signer)

    def test_forbidden_and_malformed_payloads_rejected_before_write(self):
        log = ReceiptLogV1(self.path, self.signer)
        with self.assertRaises(ValueError):
            log.append("bad", {"screenshot": "x"})
        with self.assertRaises(ValueError):
            log.append("bad", {"meta": {"auth_token": "x"}})
        with self.assertRaises(ValueError):
            log.append("bad", ["not", "an", "object"])
        with self.assertRaises(ValueError):
            log.append("", {"ok": 1})
        self.assertFalse(self.path.exists())

    def test_nested_forbidden_keys_and_caps(self):
        log = ReceiptLogV1(self.path, self.signer)
        deep = {"a": {"b": {"c": {"d": {"e": {"f": {"g": {"h": {"i": 1}}}}}}}}}
        with self.assertRaises(ValueError):
            log.append("bad", deep)
        big = {"blob": "x" * (1_048_576 + 1)}
        with self.assertRaises(ValueError):
            log.append("bad", big)
        with self.assertRaises(ValueError):
            log.append("bad", {"a": [{"password": "x"}]})

    def test_stdlib_reference_signer_fallback_matches_vectors(self):
        signer = Ed25519Signer(self.seed)
        signer._crypto = None
        entry = _fixture()["records"][0]
        rec = make_record(0, "GENESIS", entry["kind"], entry["payload"], signer)
        self.assertEqual(rec["hash"], entry["hash"])
        self.assertEqual(rec["sig"]["value"], entry["signature_hex"])
        self.assertEqual(signer.public_key.hex(), _fixture()["public_key_hex"])

    def test_append_requires_matching_signer_key_id(self):
        class LyingSigner:
            public_key = self.signer.public_key
            key_id = "ed25519:" + "0" * 64

            def sign(self, message):
                return self.signer.sign(message)

        with self.assertRaises(ValueError):
            ReceiptLogV1(self.path, LyingSigner())


class ReceiptV1TamperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.path = self.dir / "receipts-v1.jsonl"
        self.vectors = _fixture()
        self.seed = bytes.fromhex(self.vectors["seed_hex"])
        self.signer = Ed25519Signer(self.seed)
        self.pub = self.signer.public_key
        log = ReceiptLogV1(self.path, self.signer)
        log.append("action", {"status": "executed"})
        log.append("action", {"status": "dry_run"})

    def _lines(self):
        return self.path.read_text(encoding="utf-8").splitlines()

    def _write(self, lines):
        self.path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _tampered_canonical(self, index, mutate):
        lines = self._lines()
        rec = json.loads(lines[index])
        mutate(rec)
        lines[index] = canonical_jcs(rec).decode("utf-8")
        self._write(lines)
        return verify_v1(self.path, self.pub)

    def test_tamper_each_field_rejected(self):
        mutations = {
            "v": lambda r: r.__setitem__("v", 2),
            "seq": lambda r: r.__setitem__("seq", 5),
            "prev": lambda r: r.__setitem__("prev", "GENESIS" if r["prev"] != "GENESIS" else "0" * 64),
            "kind": lambda r: r.__setitem__("kind", "evil"),
            "payload": lambda r: r["payload"].__setitem__("status", "blocked"),
            "hash": lambda r: r.__setitem__("hash", "0" * 64),
            "sig": lambda r: r.__setitem__("sig", "nope"),
            "alg": lambda r: r["sig"].__setitem__("alg", "None"),
            "key_id": lambda r: r["sig"].__setitem__("key_id", "ed25519:" + "0" * 64),
            "value": lambda r: r["sig"].__setitem__("value", "0" * 128),
        }
        for field, mutate in mutations.items():
            with self.subTest(field=field):
                self.setUp()
                ok, errors = self._tampered_canonical(0, mutate)
                self.assertFalse(ok, field)
                self.assertTrue(errors)

    def test_tamper_raw_byte_rejected(self):
        lines = self._lines()
        for index in (0, 1):
            line = lines[index]
            for pos in (0, 1, len(line) // 2, len(line) - 2):
                self.setUp()
                current = self._lines()
                mutant = line[:pos] + ("X" if line[pos] != "X" else "Y") + line[pos + 1:]
                current[index] = mutant
                self._write(current)
                ok, _ = verify_v1(self.path, self.pub)
                self.assertFalse(ok, f"line {index} pos {pos}")

    def test_wrong_key_verification_and_resign_rejected(self):
        ok, _ = verify_v1(self.path, Ed25519Signer(bytes([9]) * 32).public_key)
        self.assertFalse(ok)
        lines = self._lines()
        rec = json.loads(lines[0])
        rec["payload"]["status"] = "evil"
        rec["hash"] = record_hash(rec)
        other = Ed25519Signer(bytes([9]) * 32)
        rec["sig"]["key_id"] = other.key_id
        rec["sig"]["value"] = other.sign(signing_preimage(rec)).hex()
        lines[0] = canonical_jcs(rec).decode("utf-8")
        self._write(lines)
        ok, errors = verify_v1(self.path, self.pub)
        self.assertFalse(ok, errors)

    def test_legacy_v0_and_pipe_downgrade_rejected(self):
        legacy = self.dir / "v0.jsonl"
        log = ReceiptLog(legacy)
        log.append("action", {"status": "executed"})
        ok, errors = verify_v1(legacy, self.pub)
        self.assertFalse(ok)
        self.assertTrue(any("v must be 1" in e or "missing" in e for e in errors), errors)

        lines = self._lines()
        rec = json.loads(lines[0])
        rec.pop("v")
        rec.pop("sig")
        lines[0] = json.dumps(rec, sort_keys=True, separators=(",", ":"))
        self._write(lines)
        ok, _ = verify_v1(self.path, self.pub)
        self.assertFalse(ok)

    def test_duplicate_keys_and_trailing_data_rejected(self):
        lines = self._lines()
        rec = json.loads(lines[0])
        canonical = canonical_jcs(rec).decode("utf-8")
        dup = canonical[:-1] + ',"kind":"evil"}'
        self._write([dup] + lines[1:])
        ok, errors = verify_v1(self.path, self.pub)
        self.assertFalse(ok)
        self.assertTrue(any("duplicate JSON key" in e for e in errors), errors)

        self.setUp()
        lines = self._lines()
        self._write([lines[0] + '{"x":1}'] + lines[1:])
        ok, errors = verify_v1(self.path, self.pub)
        self.assertFalse(ok)
        self.assertTrue(any("invalid JSON" in e for e in errors), errors)

    def test_truncation_detected_by_anchor_head(self):
        log = ReceiptLogV1(self.path, self.signer, anchor=NullAnchor(clock=FakeClock([0])))
        proof = log.anchor()
        lines = self._lines()
        self._write(lines[:-1])
        ok, _ = verify_v1(self.path, self.pub)
        self.assertTrue(ok)  # shorter chain is internally valid...
        current_head = json.loads(lines[-2])["hash"]
        self.assertFalse(verify_anchor(proof, current_head))  # ...but anchor binds old head

    def test_verifier_input_validation(self):
        ok, errors = verify_v1(self.path, b"short")
        self.assertFalse(ok)
        self.assertTrue(errors)
        ok, errors = verify_v1(self.dir / "missing.jsonl", self.pub)
        self.assertFalse(ok)
        self.assertTrue(errors)

    def test_verify_collects_multiple_errors(self):
        lines = self._lines()
        self._write(lines + ["{not json"])
        ok, errors = verify_v1(self.path, self.pub)
        self.assertFalse(ok)
        self.assertTrue(any("invalid JSON" in e for e in errors), errors)


class ReceiptV1SchemaValidationTests(unittest.TestCase):
    def setUp(self):
        self.vectors = _fixture()
        self.signer = Ed25519Signer(bytes.fromhex(self.vectors["seed_hex"]))

    def test_make_record_rejects_bad_seq_prev_kind(self):
        for kwargs in (
            {"seq": -1, "prev": "GENESIS", "kind": "k", "payload": {}},
            {"seq": 0, "prev": "genesis", "kind": "k", "payload": {}},
            {"seq": 0, "prev": "GENESIS", "kind": "", "payload": {}},
            {"seq": 0, "prev": "GENESIS", "kind": "k", "payload": []},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    make_record(signer=self.signer, **kwargs)

    def test_validate_record_reports_structural_problems(self):
        rec = {
            "v": 1, "seq": 0, "prev": "GENESIS", "kind": "k", "payload": {},
            "hash": "0" * 64,
            "sig": {"alg": "Ed25519", "key_id": self.signer.key_id, "value": "0" * 128},
        }
        errors = validate_v1_record(rec)
        self.assertTrue(any("hash mismatch" in e for e in errors), errors)
        self.assertTrue(any("unexpected key" in e for e in validate_v1_record(dict(rec, x=1))))
        self.assertTrue(validate_v1_record("not an object"))


if __name__ == "__main__":
    unittest.main()
