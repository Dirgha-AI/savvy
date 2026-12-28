"""InstaBox plug tests: gate-first dry-run, approvals, hash-only receipts, cooldown, readiness wait. No network."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from savvy.gate import ActuationMode  # noqa: E402
from savvy.instabox import (  # noqa: E402
    InstaboxAuthError,
    InstaboxNotFound,
    InstaboxResponse,
    InstaboxTimeout,
    InstaboxUnreachable,
)
from savvy.instabox_plug import InstaboxPlug  # noqa: E402
from savvy.plugs import default_registry  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402



def json_response(status, body):
    return InstaboxResponse(status, {"Content-Type": "application/json"}, json.dumps(body).encode("utf-8"))


class FakeTransport:
    """Records requests; returns a canned response, a route table or raises."""

    def __init__(self, response=None, error=None, routes=None):
        self.calls = []
        self.response = response or json_response(
            200, {"machines": [{"id": "m_abc123", "name": "heavy", "state": "running"}]})
        self.error = error
        self.routes = dict(routes or {})
        self.closed = False

    def request(self, method, path, *, json_body=None, headers=None, timeout_s=None):
        self.calls.append({"method": method, "path": path, "json_body": json_body,
                           "headers": dict(headers or {}), "timeout_s": timeout_s})
        if self.error is not None:
            raise self.error
        key = (method, path)
        if key in self.routes:
            value = self.routes[key]
            if isinstance(value, list):
                value = value.pop(0) if len(value) > 1 else value[0]
            if isinstance(value, Exception):
                raise value
            return value
        return self.response

    def close(self):
        self.closed = True


class PlugTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.receipts = ReceiptLog(Path(self._tmp.name) / "receipts.jsonl")
        self.transport = FakeTransport()
        self.plug = InstaboxPlug(self.transport, receipts=self.receipts,
                                 mode=ActuationMode.DRIVE, unavailable_cooldown_s=30,
                                 clock=lambda: 100.0)

    def test_dry_run_is_the_default_and_sends_nothing(self):
        plug = InstaboxPlug(self.transport, receipts=self.receipts)
        outcome = plug.act("exec", machine="m_abc123", params={"cmd": "echo hi"}, approved=True)
        self.assertEqual(outcome.status, "dry_run")
        self.assertFalse(outcome.dispatched)
        self.assertEqual(self.transport.calls, [])
        self.assertTrue(outcome.receipt_hash)

    def test_mutating_operations_need_approval(self):
        for op, params in (("create", {"name": "heavy"}), ("exec", {"cmd": "echo hi"}),
                           ("suspend", None), ("delete", None)):
            outcome = self.plug.act(op, machine="m_abc123", params=params)
            self.assertEqual(outcome.status, "needs_approval", op)
            self.assertEqual(outcome.reason_code, "approval_required")
        self.assertEqual(self.transport.calls, [])

    def test_reads_dispatch_without_approval_in_live_mode(self):
        outcome = self.plug.act("list")
        self.assertEqual(outcome.status, "executed")
        self.assertEqual(self.transport.calls[0]["path"], "/v1/machines")

    def test_destructive_command_is_blocked_by_the_gate(self):
        outcome = self.plug.act("exec", machine="m_abc123",
                                params={"cmd": "rm -rf /"}, approved=True)
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.reason_code, "gate_block")
        self.assertEqual(self.transport.calls, [])

    def test_exec_dispatches_once_and_receipts_are_hash_only(self):
        outcome = self.plug.act("exec", machine="m_abc123",
                                params={"cmd": "python3 train.py --secret-value"}, approved=True)
        self.assertEqual(outcome.status, "executed")
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(self.transport.calls[0]["path"], "/v1/machines/m_abc123/exec")
        self.assertEqual(self.transport.calls[0]["json_body"], {"cmd": "python3 train.py --secret-value"})
        text = (Path(self._tmp.name) / "receipts.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("train.py", text)
        self.assertNotIn("m_abc123", text)
        self.assertTrue(verify(self.receipts.path))

    def test_non_2xx_is_not_reported_as_executed(self):
        server_error = InstaboxPlug(FakeTransport(response=json_response(500, {"error": {"code": "server_error"}})),
                                    mode=ActuationMode.DRIVE, unavailable_cooldown_s=0)
        outcome = server_error.act("list")
        self.assertEqual(outcome.status, "unavailable")
        self.assertEqual(outcome.reason_code, "upstream_error")
        self.assertEqual(outcome.result.status_code, 500)
        rejected = InstaboxPlug(FakeTransport(response=json_response(400, {"error": {"code": "bad_request"}})),
                                mode=ActuationMode.DRIVE, unavailable_cooldown_s=0)
        outcome = rejected.act("list")
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.reason_code, "upstream_rejected")

    def test_auth_error_marks_unavailable_and_cools_down(self):
        transport = FakeTransport(error=InstaboxAuthError("bad key"))
        plug = InstaboxPlug(transport, mode=ActuationMode.DRIVE, unavailable_cooldown_s=30,
                            clock=lambda: 100.0)
        first = plug.act("list")
        self.assertEqual(first.status, "unavailable")
        self.assertEqual(first.reason_code, "auth_denied")
        second = plug.act("list")
        self.assertEqual(second.status, "unavailable")
        self.assertEqual(second.reason_code, "cooldown")
        self.assertEqual(len(transport.calls), 1)

    def test_timeout_and_unreachable_are_unavailable(self):
        for error, code in ((InstaboxTimeout("slow"), "timeout"),
                            (InstaboxUnreachable("down"), "unreachable")):
            plug = InstaboxPlug(FakeTransport(error=error), mode=ActuationMode.DRIVE,
                                unavailable_cooldown_s=0)
            outcome = plug.act("list")
            self.assertEqual(outcome.status, "unavailable")
            self.assertEqual(outcome.reason_code, code)

    def test_not_found_and_validation_are_blocked(self):
        plug = InstaboxPlug(FakeTransport(error=InstaboxNotFound("gone")), mode=ActuationMode.DRIVE)
        outcome = plug.act("get", machine="m_abc123")
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.reason_code, "not_found")
        outcome = plug.act("get", machine="not-a-machine")
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.reason_code, "validation")

    def test_unknown_operation_and_missing_command_are_blocked(self):
        self.assertEqual(self.plug.act("explode").reason_code, "unknown_operation")
        self.assertEqual(self.plug.act("exec", machine="m_abc123", approved=True).reason_code,
                         "missing_command")

    def test_wait_ready_polls_until_running(self):
        transport = FakeTransport(routes={
            ("GET", "/v1/machines/m_new1"): [
                json_response(200, {"id": "m_new1", "state": "queued"}),
                json_response(200, {"id": "m_new1", "state": "starting"}),
                json_response(200, {"id": "m_new1", "state": "running"}),
            ],
        })
        plug = InstaboxPlug(transport, mode=ActuationMode.DRIVE)
        ready = plug.wait_ready("m_new1", timeout_s=30, interval_s=0, sleep=lambda _: None)
        self.assertTrue(ready["ok"])
        self.assertEqual(ready["state"], "running")
        self.assertEqual(len(transport.calls), 3)

    def test_wait_ready_reports_failed_and_timeout(self):
        failed = InstaboxPlug(FakeTransport(routes={
            ("GET", "/v1/machines/m_new1"): json_response(200, {"id": "m_new1", "state": "error"}),
        }), mode=ActuationMode.DRIVE)
        result = failed.wait_ready("m_new1", timeout_s=30, interval_s=0, sleep=lambda _: None)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason_code"], "machine_failed")
        ticks = iter([0.0, 1.0, 2.0, 3.0, 4.0, 5.0])
        slow = InstaboxPlug(FakeTransport(routes={
            ("GET", "/v1/machines/m_new1"): json_response(200, {"id": "m_new1", "state": "queued"}),
        }), mode=ActuationMode.DRIVE)
        result = slow.wait_ready("m_new1", timeout_s=2, interval_s=0,
                                 sleep=lambda _: None, clock=lambda: next(ticks))
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason_code"], "timeout")

    def test_wait_ready_never_dispatches_in_dry_run_or_guide(self):
        for mode in (ActuationMode.DRY_RUN, ActuationMode.GUIDE):
            transport = FakeTransport()
            plug = InstaboxPlug(transport, mode=mode)
            result = plug.wait_ready("m_new1", timeout_s=30, interval_s=0, sleep=lambda _: None)
            self.assertFalse(result["ok"])
            self.assertEqual(result["reason_code"], "mode_forbids_dispatch")
            self.assertEqual(transport.calls, [])

    def test_wait_ready_rejects_unbounded_timeouts(self):
        transport = FakeTransport()
        plug = InstaboxPlug(transport, mode=ActuationMode.DRIVE)
        for kwargs in ({"timeout_s": float("inf")}, {"timeout_s": float("nan")},
                       {"timeout_s": -1}, {"interval_s": float("inf")}, {"interval_s": -1}):
            result = plug.wait_ready("m_new1", **kwargs)
            self.assertFalse(result["ok"])
            self.assertEqual(result["reason_code"], "validation")
        self.assertEqual(transport.calls, [])

    def test_wait_ready_bounds_each_request_to_the_remaining_time(self):
        transport = FakeTransport(routes={
            ("GET", "/v1/machines/m_new1"): [
                json_response(200, {"id": "m_new1", "state": "queued"}),
                json_response(200, {"id": "m_new1", "state": "running"}),
            ],
        })
        plug = InstaboxPlug(transport, mode=ActuationMode.DRIVE)
        ready = plug.wait_ready("m_new1", timeout_s=5, interval_s=0, sleep=lambda _: None)
        self.assertTrue(ready["ok"])
        self.assertTrue(all(0 < call["timeout_s"] <= 5 for call in transport.calls))

    def test_close_drops_the_transport_and_fails_closed(self):
        self.plug.close()
        self.assertTrue(self.transport.closed)
        outcome = self.plug.act("list")
        self.assertEqual(outcome.status, "unavailable")
        self.assertEqual(outcome.reason_code, "no_transport")

    def test_plug_registry_exposes_sandbox_instabox(self):
        registry = default_registry()
        self.assertIn("instabox", registry.names("sandbox"))
        plug = registry.create("sandbox", "instabox", FakeTransport())
        self.assertIsInstance(plug, InstaboxPlug)

    def test_exec_rejects_invalid_timeout_before_dispatch(self):
        transport = FakeTransport()
        plug = InstaboxPlug(transport, mode=ActuationMode.DRIVE)
        for bad in (0, 601, True, 1.5):
            outcome = plug.act("exec", machine="m_abc123",
                               params={"cmd": "echo hi", "timeoutSeconds": bad}, approved=True)
            self.assertEqual(outcome.status, "blocked")
            self.assertEqual(outcome.reason_code, "validation")
        self.assertEqual(transport.calls, [])

    def test_gate_confirm_on_a_read_requires_approval(self):
        transport = FakeTransport()
        plug = InstaboxPlug(transport, mode=ActuationMode.DRIVE)
        outcome = plug.act("get", machine="m_delete")
        self.assertEqual(outcome.status, "needs_approval")
        self.assertEqual(outcome.reason_code, "approval_required")
        self.assertEqual(transport.calls, [])
        approved = plug.act("get", machine="m_delete", approved=True)
        self.assertEqual(approved.status, "executed")

    def test_dispatched_stays_true_when_the_transport_raises(self):
        plug = InstaboxPlug(FakeTransport(error=InstaboxTimeout("slow")), mode=ActuationMode.DRIVE,
                            unavailable_cooldown_s=0)
        outcome = plug.act("list")
        self.assertEqual(outcome.status, "unavailable")
        self.assertTrue(outcome.dispatched)
        self.assertIsNone(outcome.result)

    def test_upstream_5xx_marks_unavailable_and_cools_down(self):
        transport = FakeTransport(response=json_response(500, {"error": {"code": "server_error"}}))
        plug = InstaboxPlug(transport, mode=ActuationMode.DRIVE, unavailable_cooldown_s=30,
                            clock=lambda: 100.0)
        first = plug.act("list")
        self.assertEqual(first.status, "unavailable")
        second = plug.act("list")
        self.assertEqual(second.reason_code, "cooldown")
        self.assertEqual(len(transport.calls), 1)

    def test_wait_ready_respects_the_cooldown(self):
        transport = FakeTransport(error=InstaboxAuthError("bad key"))
        plug = InstaboxPlug(transport, mode=ActuationMode.DRIVE, unavailable_cooldown_s=30,
                            clock=lambda: 100.0)
        plug.act("list")
        result = plug.wait_ready("m_new1", timeout_s=30, interval_s=0, sleep=lambda _: None)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason_code"], "cooldown")
        self.assertEqual(len(transport.calls), 1)


if __name__ == "__main__":
    unittest.main()
