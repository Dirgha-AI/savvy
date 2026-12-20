"""Signed action receipts: sign, verify, tamper, fail closed."""
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.action_receipts import (  # noqa: E402
    ActionReceiptError,
    ActionReceiptLog,
    action_payload,
    require_action_receipts,
    verify_action_receipts,
)
from savvy.browser_device import Approval  # noqa: E402
from savvy.browser_executor import BrowserExecutor  # noqa: E402
from savvy.egress import EgressGuard, SessionAllowlist  # noqa: E402
from savvy.gate import ActuationMode  # noqa: E402
from savvy.receipt_v1 import Ed25519Signer, Ed25519Verifier  # noqa: E402

SEED = bytes(range(32))
SHA = "a" * 64


class RecordingTransport:
    def __init__(self):
        self.calls = []

    def call(self, method, params):
        self.calls.append((method, dict(params)))
        return {"ok": True}


def signer(seed=SEED):
    return Ed25519Signer(seed)


class PayloadTests(unittest.TestCase):
    def test_payload_is_hashes_and_codes_only(self):
        payload = action_payload(action_kind="navigate", status="blocked",
                                 reason_code="egress_blocked", mode="drive",
                                 command_sha256=SHA, step=3)
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["command_sha256"], SHA)

    def test_raw_text_and_unknown_fields_are_refused(self):
        with self.assertRaises(ActionReceiptError):
            action_payload(action_kind="navigate", status="executed",
                           reason_code="ok", url="https://example.test/secret")
        with self.assertRaises(ActionReceiptError):
            action_payload(action_kind="navigate", status="executed",
                           reason_code="gate blocked: https://x.test")

    def test_unknown_status_and_bad_hash_are_refused(self):
        with self.assertRaises(ActionReceiptError):
            action_payload(action_kind="click", status="fine", reason_code="ok")
        with self.assertRaises(ActionReceiptError):
            action_payload(action_kind="click", status="executed",
                           reason_code="ok", command_sha256="nothex")


class ChainTests(unittest.TestCase):
    def test_sign_and_verify_roundtrip(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "actions.jsonl"
            log = ActionReceiptLog(path, signer())
            log.append_action(action_kind="navigate", status="executed",
                              reason_code="dispatched", mode="drive", step=1)
            log.append_action(action_kind="click", status="blocked",
                              reason_code="gate_blocked", mode="drive", step=2)
            ok, errors = verify_action_receipts(path, signer().public_key)
            self.assertTrue(ok, errors)
            require_action_receipts(path, signer().public_key)

    def test_tampered_payload_fails_closed(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "actions.jsonl"
            ActionReceiptLog(path, signer()).append_action(
                action_kind="navigate", status="executed", reason_code="dispatched")
            text = path.read_text(encoding="utf-8")
            path.write_text(text.replace('"executed"', '"blocked"'), encoding="utf-8")
            ok, errors = verify_action_receipts(path, signer().public_key)
            self.assertFalse(ok)
            self.assertTrue(any("signature" in e or "hash" in e for e in errors))
            with self.assertRaises(ActionReceiptError):
                require_action_receipts(path, signer().public_key)

    def test_wrong_key_fails_closed(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "actions.jsonl"
            ActionReceiptLog(path, signer()).append_action(
                action_kind="navigate", status="executed", reason_code="dispatched")
            other = Ed25519Verifier(Ed25519Signer(bytes([7]) * 32).public_key)
            ok, errors = verify_action_receipts(path, other)
            self.assertFalse(ok)
            self.assertTrue(errors)

    def test_resuming_a_tampered_chain_is_refused(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "actions.jsonl"
            ActionReceiptLog(path, signer()).append_action(
                action_kind="navigate", status="executed", reason_code="dispatched")
            path.write_text(path.read_text(encoding="utf-8").replace(
                '"reason_code":"dispatched"', '"reason_code":"gate_blocked"'),
                encoding="utf-8")
            with self.assertRaises(ValueError):
                ActionReceiptLog(path, signer())


class ExecutorIntegrationTests(unittest.TestCase):
    def test_blocked_navigation_writes_a_signed_action_record(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "actions.jsonl"
            log = ActionReceiptLog(path, signer())
            ex = BrowserExecutor(
                transport=RecordingTransport(), mode=ActuationMode.DRIVE,
                egress=EgressGuard(SessionAllowlist(("api.example.test",)),
                                   resolver=lambda host, port: ("93.184.216.34",)),
                action_receipts=log)
            out = ex.act({"kind": "navigate", "url": "https://169.254.169.254/"})
            self.assertEqual(out.status, "blocked")
            ok, errors = verify_action_receipts(path, signer().public_key)
            self.assertTrue(ok, errors)
            record = __import__("json").loads(path.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(record["kind"], "action")
            self.assertEqual(record["payload"]["reason_code"], "egress_blocked")


if __name__ == "__main__":
    unittest.main()
