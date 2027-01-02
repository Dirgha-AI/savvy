"""Signed webhook tests: HMAC, replay window, idempotency, receipts, server, CLI."""
from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy.receipts import ReceiptLog, verify  # noqa: E402
from savvy.webhook_cli import main as webhook_cli  # noqa: E402
from savvy.webhooks import (  # noqa: E402
    DEFAULT_EVENT_TYPE, HEADER_EVENT_ID, HEADER_EVENT_TYPE, HEADER_SIGNATURE,
    HEADER_TIMESTAMP, ReplayError, ReplayStore, SignatureError, WebhookConfigError,
    WebhookError, WebhookReceiver, WebhookServer, build_headers, compute_signature,
    signed_message,
)

KEY = "test-webhook-key-000000"
NOW_S = 1_800_000_000
NOW_MS = NOW_S * 1000
BODY = json.dumps({"trigger": "deploy", "target": "staging"}).encode("utf-8")


def receiver_for(tmp: str, **kwargs):
    store = ReplayStore(Path(tmp) / "seen.json")
    receipts = ReceiptLog(Path(tmp) / "receipts.jsonl")
    receiver = WebhookReceiver(kwargs.pop("secret", KEY), store=store, receipts=receipts,
                               now_ms=lambda: NOW_MS, **kwargs)
    return receiver, store, receipts


def signed(event_id="evt-1", *, body=BODY, timestamp_s=NOW_S, secret=KEY,
           event_type=DEFAULT_EVENT_TYPE):
    return build_headers(secret, event_id=event_id, event_type=event_type, body=body,
                         timestamp_s=timestamp_s), body

class SignatureTests(unittest.TestCase):
    def test_signature_binds_timestamp_event_and_body(self):
        headers, body = signed()
        self.assertEqual(headers[HEADER_SIGNATURE], "v1=" + compute_signature(
            KEY, timestamp_s=NOW_S, event_id="evt-1", event_type="trigger", body=body))
        self.assertNotEqual(headers[HEADER_SIGNATURE], "v1=" + compute_signature(
            KEY, timestamp_s=NOW_S, event_id="evt-2", event_type="trigger", body=body))
        self.assertIn(b"1800000000.5:evt-1.7:trigger.", signed_message(NOW_S, "evt-1", "trigger", body))
        self.assertNotEqual(signed_message(NOW_S, "evt.1", "trigger", b"{}"),
                            signed_message(NOW_S, "evt", "1.trigger", b"{}"))

    def test_verify_accepts_valid_and_rejects_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            headers, body = signed()
            receiver, _, _ = receiver_for(tmp)
            event = receiver.verify(headers, body)
            self.assertEqual((event.event_id, event.event_type), ("evt-1", "trigger"))
            self.assertEqual(event.payload, {"trigger": "deploy", "target": "staging"})
            cases = [
                (headers, body + b" ", "webhook_signature_invalid"),
                ({**headers, HEADER_SIGNATURE: "v1=deadbeef"}, body, "webhook_signature_malformed"),
                ({**headers, HEADER_SIGNATURE: "v2=" + "0" * 64}, body, "webhook_signature_malformed"),
                ({k: v for k, v in headers.items() if k != HEADER_TIMESTAMP}, body, "webhook_header_missing"),
                ({k: v for k, v in headers.items() if k != HEADER_SIGNATURE}, body, "webhook_header_missing")]
            for head, payload, code in cases:
                with self.assertRaises(SignatureError) as ctx:
                    receiver.verify(head, payload)
                self.assertEqual(ctx.exception.code, code)

    def test_multiple_signatures_allow_secret_rotation(self):
        headers, body = signed()
        rotated = {**headers, HEADER_SIGNATURE: "v1=" + "0" * 64 + ", " + headers[HEADER_SIGNATURE]}
        with tempfile.TemporaryDirectory() as tmp:
            old = WebhookReceiver(KEY, store=ReplayStore(Path(tmp) / "s1.json"), now_ms=lambda: NOW_MS)
            new = WebhookReceiver("new-key-00000000", store=ReplayStore(Path(tmp) / "s2.json"), now_ms=lambda: NOW_MS)
            self.assertEqual(old.verify(rotated, body).event_id, "evt-1")
            with self.assertRaises(SignatureError):
                new.verify(rotated, body)


class VerificationTests(unittest.TestCase):
    def test_replay_window_and_payload_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            receiver, _, _ = receiver_for(tmp, tolerance_s=300, max_body_bytes=128)
            receiver.verify(*signed(timestamp_s=NOW_S - 300, event_id="a"))
            receiver.verify(*signed(timestamp_s=NOW_S + 300, event_id="b"))
            cases = [
                (*signed(timestamp_s=NOW_S - 301, event_id="c"), ReplayError, "webhook_stale"),
                (*signed(timestamp_s=NOW_S + 301, event_id="d"), ReplayError, "webhook_future"),
                ({**signed()[0], HEADER_TIMESTAMP: "soon"}, BODY, SignatureError, "webhook_timestamp_malformed"),
                (*signed(body=b"x" * 129, event_id="e"), WebhookError, "webhook_body_too_large"),
                (*signed(body=b"not json", event_id="f"), WebhookError, "webhook_payload_invalid"),
                (*signed(body=b"[1, 2]", event_id="g"), WebhookError, "webhook_payload_invalid"),
                ({**signed(event_id="h")[0], HEADER_EVENT_ID: "bad id!"}, BODY, WebhookError, "webhook_event_id_invalid"),
                ({**signed(event_id="i")[0], HEADER_EVENT_TYPE: "bad type!"}, BODY, WebhookError, "webhook_event_type_invalid")]
            for head, payload, cls, code in cases:
                with self.assertRaises(cls) as ctx:
                    receiver.verify(head, payload)
                self.assertEqual(ctx.exception.code, code)

    def test_config_errors(self):
        store = ReplayStore(Path(tempfile.gettempdir()) / "never-written.json")
        for kwargs in ({"secret": ""}, {"tolerance_s": 0}, {"max_body_bytes": 0}):
            with self.assertRaises(WebhookConfigError):
                WebhookReceiver(kwargs.pop("secret", KEY), store=store, **kwargs)
        with self.assertRaises(WebhookConfigError):
            WebhookServer(WebhookReceiver(KEY, store=store), host="0.0.0.0")


class DeliveryTests(unittest.TestCase):
    def test_handle_runs_once_receipts_hashes_and_persists_idempotency(self):
        with tempfile.TemporaryDirectory() as tmp:
            receiver, _, _ = receiver_for(tmp)
            headers, body, seen = *signed(), []
            self.assertEqual(receiver.handle(headers, body, run=seen.append).outcome, "ok")
            self.assertEqual(seen[0].payload["target"], "staging")
            with self.assertRaises(ReplayError) as ctx:
                receiver.handle(headers, body, run=seen.append)
            self.assertEqual(ctx.exception.code, "webhook_replayed")
            self.assertEqual(len(seen), 1)
            log_text = (Path(tmp) / "receipts.jsonl").read_text(encoding="utf-8")
            for needle in ("staging", "evt-1", KEY):
                self.assertNotIn(needle, log_text)
            ok, message = verify(Path(tmp) / "receipts.jsonl")
            self.assertTrue(ok, message)
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(os.stat(Path(tmp) / "seen.json").st_mode), 0o600)
            with self.assertRaises(ReplayError):
                receiver_for(tmp)[0].handle(headers, body, run=seen.append)
            self.assertEqual(len(seen), 1)

    def test_failed_dispatch_is_receipted_and_stays_claimed(self):
        class Boom(RuntimeError):
            code = "downstream_failed"

        with tempfile.TemporaryDirectory() as tmp:
            receiver, _, _ = receiver_for(tmp)
            headers, body = signed()
            delivery = receiver.handle(headers, body, run=lambda e: (_ for _ in ()).throw(Boom("x")))
            self.assertEqual((delivery.outcome, delivery.error_code), ("error", "downstream_failed"))
            with self.assertRaises(ReplayError):
                receiver.handle(headers, body, run=lambda e: None)
            self.assertTrue(verify(Path(tmp) / "receipts.jsonl")[0])

    def test_dry_run_does_not_claim_and_store_prunes(self):
        with tempfile.TemporaryDirectory() as tmp:
            receiver, store, _ = receiver_for(tmp)
            headers, body = signed()
            self.assertEqual(receiver.handle(headers, body).outcome, "dry_run")
            self.assertFalse(store.contains("evt-1"))
            self.assertFalse((Path(tmp) / "receipts.jsonl").exists())
            ran = []
            self.assertEqual(receiver.handle(headers, body, run=ran.append).outcome, "ok")
            self.assertEqual(len(ran), 1)
        with tempfile.TemporaryDirectory() as tmp:
            store = ReplayStore(Path(tmp) / "seen.json", retention_s=100)
            self.assertTrue(store.claim("old", NOW_S) and store.claim("new", NOW_S + 101))
            self.assertEqual(store.contains("old"), False)
            self.assertTrue(store.contains("new"))


class ServerTests(unittest.TestCase):
    def _post(self, url, headers, body):
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_loopback_server_status_codes_and_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            receiver, _, _ = receiver_for(tmp)
            ran = []
            headers, body = signed()
            with WebhookServer(receiver, port=0, runner=ran.append) as server:
                self.assertEqual(self._post(server.url, headers, body)[0], 202)
                self.assertEqual(self._post(server.url, headers, body),
                                 (409, {"ok": False, "code": "webhook_replayed"}))
                bad = {**headers, HEADER_SIGNATURE: "v1=" + "0" * 64}
                self.assertEqual(self._post(server.url, bad, body)[0], 401)
                self.assertEqual(self._post(server.url.replace("/webhook", "/other"), headers, body)[0], 404)
                self.assertEqual(self._post(server.url, headers, b"x" * 70000)[0], 413)
            self.assertEqual(len(ran), 1)

    def test_cli_sign_then_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            body_file = Path(tmp) / "body.json"
            body_file.write_bytes(BODY)
            env, out = {"SAVVY_WEBHOOK_SECRET": KEY}, io.StringIO()
            with mock.patch.dict(os.environ, env), redirect_stdout(out):
                code = webhook_cli(["sign", "--event-id", "evt-cli", "--timestamp", str(NOW_S),
                                    "--body-file", str(body_file)])
            self.assertEqual(code, 0)
            headers = json.loads(out.getvalue())["headers"]
            args = ["verify", "--headers-json", json.dumps(headers), "--body-file", str(body_file),
                    "--store", str(Path(tmp) / "seen.json"), "--now-ms", str(NOW_MS)]
            out = io.StringIO()
            with mock.patch.dict(os.environ, env), redirect_stdout(out):
                self.assertEqual(webhook_cli(args), 0)
            self.assertEqual(json.loads(out.getvalue())["outcome"], "dry_run")
            body_file.write_bytes(BODY + b"!")
            with mock.patch.dict(os.environ, env), redirect_stdout(io.StringIO()):
                self.assertEqual(webhook_cli(args), 1)
            with mock.patch.dict(os.environ, {}, clear=True), redirect_stderr(io.StringIO()):
                self.assertEqual(webhook_cli(["sign", "--event-id", "evt-cli"]), 2)

