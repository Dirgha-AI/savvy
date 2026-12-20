"""Anchor hook tests: Null/File/Callback, anchor_every, failure semantics."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.anchor import (  # noqa: E402
    AnchorError,
    AnchorHead,
    AnchorProof,
    CallbackAnchor,
    FileAnchor,
    NullAnchor,
    verify_anchor,
)
from savvy.clock import FakeClock  # noqa: E402
from savvy.receipt_v1 import Ed25519Signer, ReceiptLogV1, verify_v1  # noqa: E402


class AnchorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.head = AnchorHead(seq=2, head_hash="a" * 64, record_count=3)
        self.seed = bytes.fromhex(
            "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
        )
        self.signer = Ed25519Signer(self.seed)

    def test_null_anchor(self):
        clock = FakeClock([50])
        proof = NullAnchor(clock=clock).anchor(self.head)
        self.assertEqual(proof.kind, "none")
        self.assertEqual(proof.proof, {"noop": True})
        self.assertEqual(proof.anchored_at_ms, 50)
        self.assertEqual(proof.seq, 2)
        self.assertEqual(proof.head_hash, "a" * 64)
        self.assertTrue(verify_anchor(proof, "a" * 64))
        self.assertFalse(verify_anchor(proof, "b" * 64))

    def test_file_anchor_appends_canonical_sidecar(self):
        sidecar = self.dir / "anchors.jsonl"
        clock = FakeClock([100, 200])
        anchor = FileAnchor(sidecar, clock=clock)
        p1 = anchor.anchor(self.head)
        p2 = anchor.anchor(AnchorHead(seq=3, head_hash="b" * 64, record_count=4))
        lines = sidecar.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        first = json.loads(lines[0])
        self.assertEqual(first["head_hash"], "a" * 64)
        self.assertEqual(first["seq"], 2)
        self.assertEqual(first["anchored_at_ms"], 100)
        self.assertEqual(first["proof"]["record_count"], 3)
        self.assertEqual(p1.kind, "file")
        self.assertEqual(p2.anchored_at_ms, 200)
        self.assertTrue(verify_anchor(p1, p1.head_hash))

    def test_callback_anchor_dict_none_and_proof_passthrough(self):
        clock = FakeClock([7, 8, 9])
        seen = []

        def cb(head):
            seen.append(head)
            return {"external_id": "abc"}

        proof = CallbackAnchor(cb, clock=clock).anchor(self.head)
        self.assertEqual(proof.kind, "callback")
        self.assertEqual(proof.proof, {"external_id": "abc"})
        self.assertEqual(proof.anchored_at_ms, 7)
        self.assertEqual(seen, [self.head])

        empty = CallbackAnchor(lambda h: None, clock=clock).anchor(self.head)
        self.assertEqual(empty.proof, {})

        passthrough = AnchorProof("custom", 2, "a" * 64, 11, {"x": 1})
        same = CallbackAnchor(lambda h: passthrough, clock=clock).anchor(self.head)
        self.assertIs(same, passthrough)

    def test_callback_anchor_rejects_non_dict(self):
        anchor = CallbackAnchor(lambda h: "nope", clock=FakeClock([0]))
        with self.assertRaises(AnchorError):
            anchor.anchor(self.head)

    def test_verify_anchor_rejects_malformed_proofs(self):
        good = AnchorProof("none", 2, "a" * 64, 10, {"noop": True})
        self.assertTrue(verify_anchor(good, "a" * 64))
        bad_cases = [
            AnchorProof("", 2, "a" * 64, 10, {}),
            AnchorProof("none", True, "a" * 64, 10, {}),
            AnchorProof("none", -1, "a" * 64, 10, {}),
            AnchorProof("none", 2, "a" * 64, -1, {}),
            AnchorProof("none", 2, "a" * 64, 10, []),
            AnchorProof("none", 2, "a" * 64, 10, {"x": float("nan")}),
            AnchorProof("none", 2, "not-a-hash", 10, {}),
            "not a proof",
        ]
        for proof in bad_cases:
            with self.subTest(proof=proof):
                self.assertFalse(verify_anchor(proof, "a" * 64))
        empty_head = AnchorHead(seq=-1, head_hash="GENESIS", record_count=0)
        self.assertTrue(verify_anchor(AnchorProof("none", -1, "GENESIS", 0, {}), "GENESIS"))
        self.assertFalse(verify_anchor(AnchorProof("none", 0, "GENESIS", 0, {}), "GENESIS"))
        self.assertEqual(empty_head.record_count, 0)

    def test_receipt_log_anchor_and_anchor_every(self):
        sidecar = self.dir / "anchors.jsonl"
        clock = FakeClock([10, 20, 30])
        log = ReceiptLogV1(self.dir / "r.jsonl", self.signer,
                           anchor=FileAnchor(sidecar, clock=clock), clock=clock,
                           anchor_every=2)
        log.append("step", {"i": 0})
        self.assertFalse(sidecar.exists())
        log.append("step", {"i": 1})
        self.assertEqual(len(sidecar.read_text(encoding="utf-8").splitlines()), 1)
        log.append("step", {"i": 2})
        log.append("step", {"i": 3})
        lines = sidecar.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[1])["seq"], 3)
        self.assertTrue(verify_anchor(log.last_anchor, log.head().head_hash))

    def test_hook_failure_raises_after_record_commit(self):
        path = self.dir / "r.jsonl"

        class Broken:
            def anchor(self, head):
                raise RuntimeError("witness offline")

        log = ReceiptLogV1(path, self.signer, anchor=Broken(), anchor_every=1)
        with self.assertRaises(AnchorError):
            log.append("step", {"i": 0})
        ok, errors = verify_v1(path, self.signer.public_key)
        self.assertTrue(ok, errors)
        self.assertEqual(len(path.read_text(encoding="utf-8").splitlines()), 1)

    def test_anchor_rejects_misbound_proof_and_missing_hook(self):
        path = self.dir / "r.jsonl"
        log = ReceiptLogV1(path, self.signer)
        with self.assertRaises(AnchorError):
            log.anchor()

        class Misbound:
            def anchor(self, head):
                return AnchorProof("none", head.seq, "0" * 64, 0, {})

        log2 = ReceiptLogV1(self.dir / "r2.jsonl", self.signer, anchor=Misbound())
        with self.assertRaises(AnchorError):
            log2.anchor()

        class WrongSeq:
            def anchor(self, head):
                return AnchorProof("none", head.seq + 1, head.head_hash, 0, {})

        log3 = ReceiptLogV1(self.dir / "r3.jsonl", self.signer, anchor=WrongSeq())
        with self.assertRaises(AnchorError):
            log3.anchor()


if __name__ == "__main__":
    unittest.main()
