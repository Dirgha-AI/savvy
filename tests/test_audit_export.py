"""Audit export tests: signed bundle, offline verify, SIEM records, metrics, CLI."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy.audit_cli import main as audit_cli  # noqa: E402
from savvy.audit_export import (  # noqa: E402
    AuditExportError, SCHEMA, build_bundle, load_records, metrics_snapshot,
    prometheus_text, siem_cef, siem_jsonl, signer_from_seed, verify_bundle, write_bundle,
)
from savvy.receipts import ReceiptLog  # noqa: E402

SEED = bytes(range(32))
OTHER_SEED = bytes(range(1, 33))
FIXED = "2026-12-30T00:00:00Z"


def make_log(tmp: str, count: int = 3) -> Path:
    path = Path(tmp) / "receipts.jsonl"
    log = ReceiptLog(path)
    for i in range(count):
        log.append("decision", {"step": i, "allowed": True})
    return path


class BundleTests(unittest.TestCase):
    def test_bundle_has_chain_head_kinds_and_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = build_bundle(make_log(tmp), generated_at=FIXED)
        self.assertEqual(bundle["schema"], SCHEMA)
        self.assertEqual(bundle["count"], 3)
        self.assertEqual(bundle["kinds"], {"decision": 3})
        self.assertEqual(bundle["head"], bundle["records"][-1]["hash"])
        self.assertEqual(len(bundle["record_digest"]), 64)
        self.assertNotIn("signature", bundle)

    def test_signed_bundle_verifies_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            signer = signer_from_seed(SEED)
            bundle = build_bundle(make_log(tmp), generated_at=FIXED, signer=signer)
        ok, message = verify_bundle(bundle, signer[0])
        self.assertTrue(ok, message)
        self.assertIn("signed", message)
        self.assertEqual(bundle["signature"]["alg"], "Ed25519")
        self.assertTrue(bundle["signature"]["key_id"].startswith("ed25519:"))

    def test_tampered_record_fails_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = build_bundle(make_log(tmp), generated_at=FIXED)
        bundle["records"][1]["payload"]["step"] = 99
        ok, message = verify_bundle(bundle)
        self.assertFalse(ok)
        self.assertIn("hash mismatch", message)

    def test_spoofed_kinds_and_unknown_fields_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = build_bundle(make_log(tmp), generated_at=FIXED)
        self.assertFalse(verify_bundle(dict(bundle, kinds={"decision": 99}))[0])
        self.assertFalse(verify_bundle(dict(bundle, extra="x"))[0])

    def test_wrong_key_and_missing_key_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            signer = signer_from_seed(SEED)
            bundle = build_bundle(make_log(tmp), generated_at=FIXED, signer=signer)
        self.assertFalse(verify_bundle(bundle)[0])
        ok, message = verify_bundle(bundle, signer_from_seed(OTHER_SEED)[0])
        self.assertFalse(ok)
        self.assertIn("key_id", message)
        bad = dict(bundle)
        bad["signature"] = dict(bundle["signature"], value="00" * 64)
        self.assertFalse(verify_bundle(bad, signer[0])[0])

    def test_digest_and_head_mismatch_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = build_bundle(make_log(tmp), generated_at=FIXED)
        wrong_digest = dict(bundle, record_digest="0" * 64)
        self.assertFalse(verify_bundle(wrong_digest)[0])
        wrong_head = dict(bundle, head="0" * 64)
        self.assertFalse(verify_bundle(wrong_head)[0])
        wrong_count = dict(bundle, count=99)
        self.assertFalse(verify_bundle(wrong_count)[0])
        self.assertFalse(verify_bundle({"schema": "nope"})[0])

    def test_broken_source_chain_refuses_to_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = make_log(tmp)
            lines = path.read_text(encoding="utf-8").splitlines()
            broken = json.loads(lines[1])
            broken["payload"]["step"] = 42
            lines[1] = json.dumps(broken, sort_keys=True)
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            with self.assertRaises(AuditExportError) as ctx:
                build_bundle(path)
        self.assertEqual(ctx.exception.code, "audit_chain_invalid")

    def test_malformed_and_missing_source_fail_closed(self):
        with self.assertRaises(AuditExportError) as ctx:
            load_records("/nonexistent/receipts.jsonl")
        self.assertEqual(ctx.exception.code, "audit_source_unreadable")
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.jsonl"
            bad.write_text("{not json}\n", encoding="utf-8")
            with self.assertRaises(AuditExportError):
                load_records(bad)

    def test_write_bundle_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = build_bundle(make_log(tmp), generated_at=FIXED)
            out = write_bundle(bundle, Path(tmp) / "out" / "bundle.json")
            self.assertEqual(json.loads(out.read_text(encoding="utf-8")), bundle)


class SiemAndMetricsTests(unittest.TestCase):
    def records(self, tmp):
        return load_records(make_log(tmp))

    def test_siem_jsonl_is_ecs_shaped_and_preserves_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            records = self.records(tmp)
        lines = siem_jsonl(records, timestamp=FIXED).splitlines()
        self.assertEqual(len(lines), 3)
        event = json.loads(lines[0])
        self.assertEqual(event["@timestamp"], FIXED)
        self.assertEqual(event["event"]["kind"], "savvy.receipt")
        self.assertEqual(event["event"]["action"], "decision")
        self.assertEqual(event["event"]["sequence"], 0)
        self.assertEqual(event["savvy"]["hash"], records[0]["hash"])
        self.assertEqual(event["savvy"]["payload"], {"step": 0, "allowed": True})

    def test_siem_cef_lines_escape_and_bind_chain(self):
        with tempfile.TemporaryDirectory() as tmp:
            records = self.records(tmp)
        lines = siem_cef(records).splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith("CEF:0|Dirgha|Savvy|1.0|decision|decision|5|"))
        self.assertIn(f"hash={records[0]['hash']}", lines[0])
        self.assertIn("seq=0", lines[0])
        from savvy.audit_export import _cef_escape

        records[0]["payload"] = {"note": "a|b=c"}
        line = siem_cef(records).splitlines()[0]
        self.assertIn('a\\|b\\=c', line)
        self.assertEqual(_cef_escape("a\r\nb"), "a\\r\\nb")

    def test_nested_forbidden_payload_key_is_rejected_in_siem(self):
        with tempfile.TemporaryDirectory() as tmp:
            records = self.records(tmp)
        records[0]["payload"] = {"outer": [{"password": "x"}]}
        with self.assertRaises(AuditExportError):
            siem_jsonl(records)
        with self.assertRaises(AuditExportError):
            siem_cef(records)

    def test_metrics_snapshot_and_prometheus_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = metrics_snapshot(self.records(tmp))
        self.assertEqual(snapshot["receipts_total"], 3)
        self.assertEqual(snapshot["by_kind"], {"decision": 3})
        self.assertEqual(snapshot["chain_ok"], 1)
        text = prometheus_text(snapshot)
        self.assertIn("savvy_receipts_total 3", text)
        self.assertIn('savvy_receipts_by_kind{kind="decision"} 3', text)
        self.assertIn("savvy_receipts_chain_ok 1", text)
        self.assertIn("# TYPE savvy_receipts_total counter", text)

    def test_metrics_chain_ok_zero_on_broken_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            records = self.records(tmp)
        records[0]["payload"]["step"] = 9
        snapshot = metrics_snapshot(records)
        self.assertEqual(snapshot["chain_ok"], 0)
        self.assertIn("savvy_receipts_chain_ok 0", prometheus_text(snapshot))


class CliTests(unittest.TestCase):
    def run_cli(self, argv, env=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict("os.environ", env or {}, clear=False):
            with redirect_stdout(out), redirect_stderr(err):
                code = audit_cli(argv)
        return code, out.getvalue(), err.getvalue()

    def test_export_bundle_with_env_key_and_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipts = make_log(tmp)
            out_path = Path(tmp) / "bundle.json"
            code, text, _ = self.run_cli(
                ["export", "--receipts", str(receipts), "--out", str(out_path),
                 "--generated-at", FIXED],
                env={"SAVVY_AUDIT_SIGNING_KEY": SEED.hex()})
            self.assertEqual(code, 0)
            summary = json.loads(text)
            self.assertTrue(summary["signed"])
            code, text, _ = self.run_cli(
                ["verify", str(out_path)],
                env={"SAVVY_AUDIT_PUBLIC_KEY": signer_from_seed(SEED)[0].hex()})
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(text)["ok"])
            code, text, _ = self.run_cli(
                ["verify", str(out_path)],
                env={"SAVVY_AUDIT_PUBLIC_KEY": signer_from_seed(OTHER_SEED)[0].hex()})
            self.assertEqual(code, 1)
            self.assertFalse(json.loads(text)["ok"])

    def test_export_jsonl_and_cef_to_stdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipts = make_log(tmp)
            code, text, _ = self.run_cli(
                ["export", "--receipts", str(receipts), "--format", "jsonl",
                 "--generated-at", FIXED])
            self.assertEqual(code, 0)
            self.assertEqual(len(text.splitlines()), 3)
            code, text, _ = self.run_cli(
                ["export", "--receipts", str(receipts), "--format", "cef"])
            self.assertEqual(code, 0)
            self.assertTrue(text.startswith("CEF:0|Dirgha|Savvy|"))

    def test_metrics_cli_prometheus_and_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipts = make_log(tmp)
            code, text, _ = self.run_cli(["metrics", "--receipts", str(receipts)])
            self.assertEqual(code, 0)
            self.assertIn("savvy_receipts_total 3", text)
            code, text, _ = self.run_cli(
                ["metrics", "--receipts", str(receipts), "--format", "json"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(text)["receipts_total"], 3)

    def test_tampered_log_is_not_exported_to_siem(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = make_log(tmp)
            lines = path.read_text(encoding="utf-8").splitlines()
            tampered = json.loads(lines[1])
            tampered["payload"]["step"] = 42
            lines[1] = json.dumps(tampered, sort_keys=True)
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            for fmt in ("bundle", "jsonl", "cef"):
                code, text, err = self.run_cli(
                    ["export", "--receipts", str(path), "--format", fmt])
                self.assertEqual(code, 2)
                self.assertEqual(text, "")
                self.assertIn("audit_chain_invalid", err)

    def test_bad_key_and_missing_receipts_exit_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipts = make_log(tmp)
            code, _text, err = self.run_cli(
                ["export", "--receipts", str(receipts), "--key-env", "SAVVY_AUDIT_SIGNING_KEY"],
                env={"SAVVY_AUDIT_SIGNING_KEY": "zz"})
            self.assertEqual(code, 2)
            self.assertIn("audit_key_invalid", err)
            code, _text, err = self.run_cli(["export", "--receipts", "/nope.jsonl"])
            self.assertEqual(code, 2)
            self.assertIn("audit_source_unreadable", err)


if __name__ == "__main__":
    unittest.main()
