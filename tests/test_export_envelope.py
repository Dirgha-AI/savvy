"""dirgha.export-envelope/v1 — shared export envelope and redaction in savvy."""
from __future__ import annotations

import unittest

from savvy.export_envelope import (
    ENVELOPE_SCHEMA,
    redact_text,
    redact_value,
    validate_envelope,
    wrap_export,
)


class TestExportEnvelope(unittest.TestCase):
    def test_envelope_has_the_required_fields(self) -> None:
        env = wrap_export({"a": 1}, format="audit-bundle", exported_at="2027-01-02T00:00:00Z", redacted=False)
        self.assertEqual(env["schema"], ENVELOPE_SCHEMA)
        self.assertEqual(env["source"], "savvy")
        self.assertEqual(env["format"], "audit-bundle")
        self.assertEqual(env["exportedAt"], "2027-01-02T00:00:00Z")
        self.assertIs(env["redacted"], False)
        self.assertEqual(validate_envelope(env), [])

    def test_envelope_rejects_bad_format_and_timestamp(self) -> None:
        env = wrap_export({"a": 1}, format="siem-jsonl", exported_at="2027-01-02T00:00:00Z")
        self.assertIn("format is not one of the dirgha.export-envelope/v1 formats", validate_envelope({**env, "format": "xml"}))
        self.assertIn("exportedAt must be an RFC 3339 date-time", validate_envelope({**env, "exportedAt": "2027-01-02"}))
        self.assertIn("schema must be dirgha.export-envelope/v1", validate_envelope({**env, "schema": "other"}))
        with self.assertRaises(ValueError):
            wrap_export({"a": 1}, format="nope")

    def test_redaction_matches_the_shared_patterns(self) -> None:
        openai = "sk-" + "a" * 24
        bearer = "Bearer " + "b" * 26
        aws = "AKIA" + "ABCDEFGHIJKLMNOP"
        self.assertEqual(redact_text(f"token {openai} end"), "token [REDACTED] end")
        self.assertEqual(redact_text(f"Authorization: {bearer}"), "Authorization: Bearer [REDACTED]")
        self.assertEqual(redact_text(aws), "[REDACTED]")
        self.assertEqual(redact_text("path /home/alice/work", home="/home/alice"), "path ~/work")
        secret_key = "api_" + "key"
        self.assertEqual(redact_value({secret_key: "value", "note": "ok"}), {secret_key: "[REDACTED]", "note": "ok"})

    def test_redaction_scrubs_unlabelled_high_entropy_tokens(self) -> None:
        token = "Ab3dEf" + "7hIj9kLm2nOp5qRs8tUv1wXy4z"
        self.assertEqual(redact_text(f"cred {token}"), "cred [REDACTED]")
        self.assertEqual(redact_text("dir /usr/local/share/something-long-not-a-secret/x"), "dir /usr/local/share/something-long-not-a-secret/x")


if __name__ == "__main__":
    unittest.main()
