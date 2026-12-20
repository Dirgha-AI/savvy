"""NOCA plug tests: gate-first, dry-run default, allowlist, approvals,
state_id, honest unavailable with cooldown, hash-only receipts and cleanup.

The transport is a fake; no network, no device.
"""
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

from savvy.gate import ActuationMode  # noqa: E402
from savvy.noca_controllers import RouteCatalog  # noqa: E402
from savvy.noca_plug import NocaPlug  # noqa: E402
from savvy.noca_transport import (  # noqa: E402
    NocaAuthError,
    NocaResponse,
    NocaTimeout,
    NocaUnreachable,
)
from savvy.plugs import default_registry  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402


class FakeTransport:
    """Records requests; returns a canned response or raises a typed error."""

    def __init__(self, response=None, error=None):
        self.calls = []
        self.response = response or NocaResponse(
            200, {}, b'{"session_id": "sess", "seq": 1, "status_code": 200}')
        self.error = error
        self.closed = False

    def request(self, method, path, *, json_body=None, params=None):
        self.calls.append({"method": method, "path": path,
                           "json_body": json_body, "params": params})
        if self.error is not None:
            raise self.error
        return self.response

    def close(self):
        self.closed = True


def catalog():
    return RouteCatalog.from_payload(noca_fake_service.CATALOG)


class PlugTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.receipts_path = self.root / "receipts.jsonl"

    def make_plug(self, service="computer", transport=None, mode=ActuationMode.DRY_RUN,
                  cooldown=30.0, clock=None, receipts=True, catalog_value=None):
        return NocaPlug(
            service,
            transport=transport,
            catalog=catalog_value if catalog_value is not None else catalog(),
            receipts=ReceiptLog(self.receipts_path) if receipts else None,
            mode=mode,
            unavailable_cooldown_s=cooldown,
            clock=clock or (lambda: 0.0),
        )

    def receipt_records(self):
        return [json.loads(line) for line in
                self.receipts_path.read_text(encoding="utf-8").splitlines() if line.strip()]


class RegistryTests(PlugTestCase):
    def test_registry_lists_noca_controllers(self):
        self.assertEqual(default_registry().names("noca"),
                         ["browser", "computer", "terminal"])

    def test_registry_creates_a_plug_lazily(self):
        transport = FakeTransport()
        plug = default_registry().create(
            "noca", "browser", transport=transport, catalog=catalog())
        self.assertIsInstance(plug, NocaPlug)
        self.assertEqual(plug.service, "browser")
        self.assertEqual(transport.calls, [])


class GateAndAllowlistTests(PlugTestCase):
    def test_dry_run_is_default_and_dispatches_nothing(self):
        transport = FakeTransport()
        plug = self.make_plug(transport=transport)
        outcome = plug.act("GET", "/v1/computer/state")
        self.assertEqual(outcome.status, "dry_run")
        self.assertEqual(outcome.reason_code, "dry_run")
        self.assertEqual(transport.calls, [])
        self.assertTrue(outcome.receipt_hash)
        self.assertTrue(verify(self.receipts_path)[0])

    def test_unlisted_route_blocked_before_dispatch(self):
        transport = FakeTransport()
        plug = self.make_plug(transport=transport)
        outcome = plug.act("POST", "/v1/computer/type", json_body={"text": "x"})
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.reason_code, "unknown_route")
        self.assertEqual(transport.calls, [])

    def test_path_traversal_blocked_before_dispatch(self):
        transport = FakeTransport()
        plug = self.make_plug(transport=transport)
        for path in ("/v1/computer/../terminal/exec", "/v1/computer/%2e%2e/state"):
            with self.subTest(path=path):
                outcome = plug.act("GET", path)
                self.assertEqual(outcome.status, "blocked")
                self.assertIn(outcome.reason_code, ("invalid_path", "gate_block"))
        self.assertEqual(transport.calls, [])

    def test_mutating_route_requires_approval(self):
        transport = FakeTransport()
        plug = self.make_plug(transport=transport)
        outcome = plug.act("POST", "/v1/computer/click",
                           json_body={"x": 1, "y": 2}, state_id="state-1")
        self.assertEqual(outcome.status, "needs_approval")
        self.assertTrue(outcome.mutating)
        self.assertEqual(transport.calls, [])
        approved = plug.act("POST", "/v1/computer/click",
                            json_body={"x": 1, "y": 2}, state_id="state-1",
                            approved=True)
        self.assertEqual(approved.status, "dry_run")
        self.assertEqual(transport.calls, [])

    def test_screen_action_requires_state_id(self):
        transport = FakeTransport()
        plug = self.make_plug(transport=transport)
        outcome = plug.act("POST", "/v1/computer/click",
                           json_body={"x": 1, "y": 2}, approved=True)
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.reason_code, "state_id_required")
        self.assertEqual(transport.calls, [])

    def test_gate_blocks_destructive_terminal_command(self):
        transport = FakeTransport()
        plug = self.make_plug(service="terminal", transport=transport,
                              mode=ActuationMode.DRIVE)
        outcome = plug.act("POST", "/v1/terminal/exec",
                           json_body={"command": "rm -rf /"}, approved=True)
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.reason_code, "gate_block")
        self.assertEqual(transport.calls, [])

    def test_unavailable_route_is_blocked(self):
        plug = self.make_plug(service="browser", transport=FakeTransport())
        outcome = plug.act("POST", "/v1/browser/upload", approved=True)
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.reason_code, "route_unavailable")


class LiveDispatchTests(PlugTestCase):
    def test_live_dispatch_writes_hash_only_receipt(self):
        transport = FakeTransport(NocaResponse(
            200, {}, json.dumps({"session_id": "s", "seq": 3,
                                 "body": {"state_id": "state-1"}}).encode()))
        plug = self.make_plug(transport=transport, mode=ActuationMode.DRIVE)
        outcome = plug.act("GET", "/v1/computer/state")
        self.assertEqual(outcome.status, "executed")
        self.assertTrue(outcome.dispatched)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0]["path"], "/v1/computer/state")
        records = self.receipt_records()
        self.assertEqual(len(records), 1)
        payload = records[0]["payload"]
        self.assertEqual(payload["status"], "executed")
        self.assertEqual(payload["service"], "computer")
        self.assertEqual(payload["route"], "computer.state")
        self.assertEqual(payload["response_sha256"], outcome.result.body_sha256)
        self.assertTrue(verify(self.receipts_path)[0])

    def test_receipt_never_carries_token_or_body_text(self):
        secret = "hunter2-super-secret-token"
        body = json.dumps({"echo": secret}).encode()
        transport = FakeTransport(NocaResponse(200, {}, body))
        plug = self.make_plug(service="terminal", transport=transport,
                              mode=ActuationMode.DRIVE)
        outcome = plug.act("POST", "/v1/terminal/exec",
                           json_body={"command": "echo hi", "token": secret},
                           approved=True)
        self.assertEqual(outcome.status, "executed")
        text = self.receipts_path.read_text(encoding="utf-8")
        self.assertNotIn(secret, text)
        self.assertNotIn("echo hi", text)
        self.assertNotIn('"echo"', text)
        self.assertTrue(verify(self.receipts_path)[0])

    def test_unreachable_is_honest_unavailable_then_cooldown(self):
        now = [0.0]
        transport = FakeTransport(error=NocaUnreachable("down"))
        plug = self.make_plug(transport=transport, mode=ActuationMode.DRIVE,
                              clock=lambda: now[0])
        first = plug.act("GET", "/v1/computer/state")
        self.assertEqual(first.status, "unavailable")
        self.assertEqual(first.reason_code, "unreachable")
        second = plug.act("GET", "/v1/computer/state")
        self.assertEqual(second.status, "unavailable")
        self.assertEqual(second.reason_code, "cooldown")
        self.assertEqual(len(transport.calls), 1)  # no retry storm
        now[0] = 31.0
        third = plug.act("GET", "/v1/computer/state")
        self.assertEqual(third.reason_code, "unreachable")
        self.assertEqual(len(transport.calls), 2)

    def test_auth_denied_is_unavailable_without_token_leak(self):
        transport = FakeTransport(error=NocaAuthError("rejected", status=401))
        plug = self.make_plug(transport=transport, mode=ActuationMode.DRIVE)
        outcome = plug.act("GET", "/v1/computer/state")
        self.assertEqual(outcome.status, "unavailable")
        self.assertEqual(outcome.reason_code, "auth_denied")
        text = self.receipts_path.read_text(encoding="utf-8")
        self.assertNotIn("Bearer", text)

    def test_no_transport_is_unavailable(self):
        plug = self.make_plug(transport=None, mode=ActuationMode.DRIVE)
        outcome = plug.act("GET", "/v1/computer/state")
        self.assertEqual(outcome.status, "unavailable")
        self.assertEqual(outcome.reason_code, "no_transport")
        probe = plug.probe()
        self.assertFalse(probe["ok"])
        self.assertEqual(probe["reason"], "no_transport")

    def test_probe_marks_unavailable_without_retry_storm(self):
        transport = FakeTransport(error=NocaTimeout("slow"))
        plug = self.make_plug(transport=transport, clock=lambda: 0.0)
        probe = plug.probe()
        self.assertFalse(probe["ok"])
        self.assertEqual(probe["checks"][0]["error"], "timeout")
        second = plug.probe()
        self.assertEqual(second["reason"], "cooldown")
        self.assertEqual(len(transport.calls), 1)

    def test_probe_ready(self):
        plug = self.make_plug(transport=FakeTransport())
        probe = plug.probe()
        self.assertTrue(probe["ok"])
        self.assertEqual(len(probe["checks"]), 2)  # computer live + ready

    def test_close_releases_transport_and_fails_closed(self):
        transport = FakeTransport()
        plug = self.make_plug(transport=transport, mode=ActuationMode.DRIVE)
        with plug as entered:
            self.assertIs(entered, plug)
        self.assertTrue(transport.closed)
        outcome = plug.act("GET", "/v1/computer/state")
        self.assertEqual(outcome.status, "unavailable")
        self.assertEqual(outcome.reason_code, "no_transport")


if __name__ == "__main__":
    unittest.main()
