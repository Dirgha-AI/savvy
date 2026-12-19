"""NOCA trace import tests: lossless fields, redaction, artifacts, receipts.

Uses the recorded fixtures under tests/fixtures/noca (traj.jsonl + summary.json)
and a temp directory for the hash-chained receipt log; no network.
"""
import copy
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "noca"
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(FIXTURES))

import noca_fake_service  # noqa: E402

from savvy.noca_controllers import ArtifactStore  # noqa: E402
from savvy.noca_trace import (  # noqa: E402
    REDACTED,
    TraceFormatError,
    import_trace,
    redact_value,
)
from savvy.receipts import ReceiptLog, verify  # noqa: E402

TRAJ = FIXTURES / "traj.jsonl"
SUMMARY = FIXTURES / "summary.json"
SERVICE_TOKEN = "super-service-token-123"
BODY_TOKEN = "tok_live_abcdef"


def raw_events():
    return [json.loads(line) for line in TRAJ.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def raw_summary():
    return json.loads(SUMMARY.read_text(encoding="utf-8"))


class TraceImportTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.receipts_path = self.root / "receipts.jsonl"

    def run_import(self, **kwargs):
        return import_trace(TRAJ, SUMMARY, self.receipts_path, **kwargs)

    def test_round_trip_is_lossless_for_recorded_fields(self):
        imported = self.run_import()
        self.assertEqual(len(imported.events), 5)
        self.assertEqual(imported.summary["task"], "demo task")
        self.assertEqual(imported.summary["model"], "demo-model")
        self.assertEqual(imported.summary["duration_s"], 1.25)
        expected = raw_events()
        expected[1]["authorization"] = REDACTED
        expected[3]["body"]["token"] = REDACTED
        for original, event in zip(expected, imported.events):
            with self.subTest(index=event.index):
                self.assertEqual(event.fields, original)
        expected_summary = raw_summary()
        expected_summary["service_token"] = REDACTED
        self.assertEqual(imported.summary, expected_summary)

    def test_redacts_tokens_but_keeps_other_text(self):
        imported = self.run_import(secrets=[SERVICE_TOKEN])
        blob = json.dumps([imported.summary] + [e.fields for e in imported.events])
        self.assertNotIn("super-secret-token-123", blob)
        self.assertNotIn(BODY_TOKEN, blob)
        self.assertNotIn(SERVICE_TOKEN, blob)
        self.assertIn("user@example.com", blob)
        self.assertIn("echo hello", blob)
        self.assertIn("authorization", imported.events[1].redacted)
        self.assertIn("body.token", imported.events[3].redacted)
        self.assertIn("service_token", imported.redacted_summary)

    def test_receipts_verify_and_contain_no_secrets(self):
        imported = self.run_import()
        ok, detail = imported.verify()
        self.assertTrue(ok, detail)
        self.assertEqual(ok, verify(self.receipts_path)[0])
        text = self.receipts_path.read_text(encoding="utf-8")
        self.assertNotIn("super-secret-token-123", text)
        self.assertNotIn(BODY_TOKEN, text)
        records = [json.loads(line) for line in text.splitlines() if line.strip()]
        self.assertEqual(len(records), 6)  # summary + one per event
        self.assertEqual(records[0]["kind"], "noca.trace.summary")
        for record in records[1:]:
            self.assertRegex(record["payload"]["event_sha256"], r"^[0-9a-f]{64}$")

    def test_tampered_receipt_fails_verification(self):
        self.run_import()
        lines = self.receipts_path.read_text(encoding="utf-8").splitlines()
        record = json.loads(lines[1])
        record["payload"]["status_code"] = 999
        lines[1] = json.dumps(record, sort_keys=True)
        self.receipts_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        ok, detail = verify(self.receipts_path)
        self.assertFalse(ok)
        self.assertIn("hash mismatch", detail)

    def test_screenshot_becomes_content_addressed_artifact(self):
        store = ArtifactStore(self.root / "artifacts")
        imported = self.run_import(artifacts=store)
        shot = imported.events[2]
        self.assertIsNotNone(shot.artifact)
        self.assertEqual(shot.artifact.digest,
                         hashlib.sha256(noca_fake_service.TINY_PNG).hexdigest())
        self.assertEqual(store.get(shot.artifact.digest), noca_fake_service.TINY_PNG)
        observation = shot.observation()
        self.assertEqual(observation["artifact_sha256"], shot.artifact.digest)
        self.assertEqual(observation["screen_sha256"], shot.artifact.digest)

    def test_observations_keep_the_savvy_vocabulary(self):
        imported = self.run_import()
        observations = imported.observations()
        self.assertEqual(len(observations), 5)
        for index, observation in enumerate(observations):
            self.assertEqual(observation["source"], "noca")
            self.assertEqual(observation["seq"], index)
            self.assertEqual(observation["fields"], imported.events[index].fields)
        self.assertEqual(observations[3]["route"], "terminal.exec")
        self.assertTrue(observations[3]["mutating"])

    def test_malformed_trajectory_line_reports_its_line(self):
        bad = self.root / "bad.jsonl"
        bad.write_text('{"a": 1}\nnot json\n', encoding="utf-8")
        with self.assertRaises(TraceFormatError) as ctx:
            import_trace(bad, receipts_path=self.receipts_path)
        self.assertEqual(ctx.exception.line, 2)

    def test_non_object_event_rejected(self):
        bad = self.root / "bad.jsonl"
        bad.write_text("[1, 2]\n", encoding="utf-8")
        with self.assertRaises(TraceFormatError):
            import_trace(bad, receipts_path=self.receipts_path)

    def test_bad_summary_rejected(self):
        bad = self.root / "summary.json"
        bad.write_text("[1, 2]", encoding="utf-8")
        with self.assertRaises(TraceFormatError):
            import_trace(TRAJ, bad, self.receipts_path)

    def test_receipts_are_required(self):
        with self.assertRaises(ValueError):
            import_trace(TRAJ, SUMMARY)

    def test_existing_receipt_log_can_be_injected(self):
        log = ReceiptLog(self.receipts_path)
        imported = import_trace(TRAJ, SUMMARY, receipts=log)
        self.assertEqual(imported.receipts_path, str(self.receipts_path))
        self.assertTrue(imported.verify()[0])

    def test_explicit_secret_value_is_scrubbed_from_text(self):
        traj = self.root / "traj.jsonl"
        traj.write_text(json.dumps({"note": "value CUSTOM-SECRET-999 here"}) + "\n",
                        encoding="utf-8")
        imported = import_trace(traj, receipts_path=self.receipts_path,
                                secrets=["CUSTOM-SECRET-999"])
        self.assertEqual(imported.events[0].fields["note"], f"value {REDACTED} here")


class RedactValueTests(unittest.TestCase):
    def test_secret_keys_are_replaced_whole(self):
        value, paths = redact_value({
            "token": "abc", "nested": {"api_key": "xyz", "safe": 1},
            "items": [{"password": "p"}, 2],
        })
        self.assertEqual(value, {
            "token": REDACTED, "nested": {"api_key": REDACTED, "safe": 1},
            "items": [{"password": REDACTED}, 2],
        })
        self.assertEqual(sorted(paths), ["items[0].password", "nested.api_key", "token"])

    def test_bearer_strings_are_scrubbed_in_place(self):
        value, paths = redact_value({"header": "Bearer abc.def-123"})
        self.assertEqual(value["header"], f"Bearer {REDACTED}")
        self.assertEqual(paths, ["header"])

    def test_does_not_mutate_input(self):
        original = {"token": "abc", "keep": [1, {"x": "y"}]}
        copy_of = copy.deepcopy(original)
        redact_value(original)
        self.assertEqual(original, copy_of)

    def test_non_secret_strings_are_byte_identical(self):
        text = "hello world 123 -- ünïcode"
        self.assertEqual(redact_value(text)[0], text)


if __name__ == "__main__":
    unittest.main()
