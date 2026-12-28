"""InstaBox plug tests: transport, client, gate-first dry-run, approvals,
hash-only receipts, cooldown, readiness wait and CLI. No network."""
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from savvy.gate import ActuationMode  # noqa: E402
from savvy.instabox import (  # noqa: E402
    InstaboxAuthError,
    InstaboxClient,
    InstaboxNotFound,
    InstaboxPlug,
    InstaboxProtocolError,
    InstaboxResponse,
    InstaboxTimeout,
    InstaboxUnreachable,
    InstaboxValidationError,
    UrllibInstaboxTransport,
    _RefuseRedirects,
)
from savvy.instabox_cli import main as instabox_main  # noqa: E402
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


class TransportTests(unittest.TestCase):
    def test_base_url_must_be_https_or_loopback(self):
        with self.assertRaises(ValueError):
            UrllibInstaboxTransport("http://api.instabox.sh")
        UrllibInstaboxTransport("http://127.0.0.1:9999")
        UrllibInstaboxTransport("https://api.instabox.sh")

    def test_repr_masks_the_api_key(self):
        transport = UrllibInstaboxTransport("https://api.instabox.sh", api_key="ibk_supersecret")
        self.assertNotIn("ibk_supersecret", repr(transport))
        self.assertIn("auth=set", repr(transport))

    def test_missing_key_fails_closed_before_any_request(self):
        transport = UrllibInstaboxTransport("https://api.instabox.sh")
        with self.assertRaises(InstaboxAuthError):
            transport.request("GET", "/v1/machines")

    def test_path_validation_rejects_traversal_and_queries(self):
        transport = UrllibInstaboxTransport("https://api.instabox.sh", api_key="ibk_x")
        for bad in ("v1/machines", "/v1/../admin", "/v1/machines?x=1", "/v1/machines#f"):
            with self.assertRaises(InstaboxValidationError):
                transport.request("GET", bad)

    def test_response_sanitizes_headers_and_rejects_bad_json(self):
        response = InstaboxResponse(200, {"X-API-Key": "ibk_secret", "Content-Type": "application/json"}, b"{}")
        self.assertNotIn("X-API-Key", response.headers)
        self.assertEqual(response.json(), {})
        with self.assertRaises(InstaboxProtocolError):
            InstaboxResponse(200, {}, b"not json").json()

    def test_redirects_are_refused_so_the_key_never_leaves_the_origin(self):
        self.assertIsNone(_RefuseRedirects().redirect_request(None, None, 302, "Found", {}, "https://evil.invalid/"))

        class RedirectingOpener:
            def open(self, request, timeout=None):
                raise urllib.error.HTTPError(request.full_url, 302, "Found", {}, io.BytesIO(b""))

        transport = UrllibInstaboxTransport("https://api.instabox.sh", api_key="ibk_probe")
        transport._opener = RedirectingOpener()
        with self.assertRaises(InstaboxProtocolError) as caught:
            transport.request("GET", "/v1/machines")
        self.assertEqual(caught.exception.code, "bad_response")
        self.assertEqual(caught.exception.status, 302)


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.transport = FakeTransport()
        self.keys = iter(["key-1", "key-2", "key-3", "key-4", "key-5", "key-6", "key-7"])
        self.client = InstaboxClient(self.transport, idempotency_key=lambda: next(self.keys))

    def test_reads_use_get_on_the_documented_paths(self):
        self.client.list_machines()
        self.client.get_machine("m_abc123")
        self.client.usage()
        self.client.get_operation("op_abc123")
        self.assertEqual([c["method"] for c in self.transport.calls], ["GET", "GET", "GET", "GET"])
        self.assertEqual([c["path"] for c in self.transport.calls],
                         ["/v1/machines", "/v1/machines/m_abc123", "/v1/usage", "/v1/operations/op_abc123"])

    def test_create_sends_idempotency_key_and_body(self):
        self.client.create_machine(name="heavy", vcpus=8, mem_mib=16384, template_id="agent-browser")
        call = self.transport.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["path"], "/v1/machines")
        self.assertEqual(call["headers"]["Idempotency-Key"], "key-1")
        self.assertEqual(call["json_body"],
                         {"name": "heavy", "vcpus": 8, "memMiB": 16384, "templateId": "agent-browser"})

    def test_exec_takes_exactly_one_of_cmd_or_argv(self):
        self.client.exec_command("m_abc123", cmd="python3 train.py", cwd="/data/home", timeout_seconds=600)
        call = self.transport.calls[0]
        self.assertEqual(call["path"], "/v1/machines/m_abc123/exec")
        self.assertEqual(call["json_body"],
                         {"cmd": "python3 train.py", "cwd": "/data/home", "timeoutSeconds": 600})
        self.assertEqual(call["timeout_s"], 630)
        self.client.exec_command("m_abc123", argv=["echo", "hi"])
        self.assertEqual(self.transport.calls[1]["json_body"], {"argv": ["echo", "hi"]})
        self.assertEqual(self.transport.calls[1]["timeout_s"], 90)
        with self.assertRaises(InstaboxValidationError):
            self.client.exec_command("m_abc123")
        with self.assertRaises(InstaboxValidationError):
            self.client.exec_command("m_abc123", cmd="x", argv=["y"])
        with self.assertRaises(InstaboxValidationError):
            self.client.exec_command("m_abc123", cmd="x", timeout_seconds=601)

    def test_lifecycle_posts_with_idempotency_key(self):
        for action in ("suspend", "resume", "stop", "start"):
            getattr(self.client, action)("m_abc123")
        self.assertEqual([c["path"] for c in self.transport.calls],
                         [f"/v1/machines/m_abc123/{a}" for a in ("suspend", "resume", "stop", "start")])
        self.assertTrue(all(c["method"] == "POST" for c in self.transport.calls))
        self.assertEqual([c["headers"]["Idempotency-Key"] for c in self.transport.calls],
                         ["key-1", "key-2", "key-3", "key-4"])

    def test_delete_echoes_the_machine_id_in_confirm_delete(self):
        self.client.delete_machine("m_abc123")
        call = self.transport.calls[0]
        self.assertEqual(call["method"], "DELETE")
        self.assertEqual(call["path"], "/v1/machines/m_abc123")
        self.assertEqual(call["headers"]["X-Confirm-Delete"], "m_abc123")
        self.assertEqual(call["headers"]["Idempotency-Key"], "key-1")

    def test_invalid_machine_id_is_refused_before_the_transport(self):
        for bad in ("", "abc", "m_../x", "m_abc/def"):
            with self.assertRaises(InstaboxValidationError):
                self.client.get_machine(bad)
        for bad in ("", "../x", "op/1", "op 1"):
            with self.assertRaises(InstaboxValidationError):
                self.client.get_operation(bad)
        self.assertEqual(self.transport.calls, [])

    def test_find_machine_matches_exact_name(self):
        found = self.client.find_machine("heavy")
        self.assertEqual(found["id"], "m_abc123")
        self.assertIsNone(self.client.find_machine("other"))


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


class CliTests(unittest.TestCase):
    def _run(self, argv):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = instabox_main(argv)
        return code, json.loads(buffer.getvalue())

    def _patch_plug(self, transport):
        import savvy.instabox_cli as cli
        original = cli._plug
        cli._plug = lambda args: InstaboxPlug(transport, mode=ActuationMode.DRIVE,
                                              unavailable_cooldown_s=0)
        self.addCleanup(setattr, cli, "_plug", original)

    def test_machines_dry_run_sends_nothing(self):
        code, payload = self._run(["machines"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "dry_run")
        self.assertEqual(payload["operation"], "list")

    def test_exec_dry_run_plans_the_command(self):
        code, payload = self._run(["exec", "m_abc123", "--approved", "--", "echo", "hi"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "dry_run")
        self.assertEqual(payload["operation"], "exec")

    def test_exec_without_approval_exits_nonzero(self):
        code, payload = self._run(["exec", "m_abc123", "--", "echo", "hi"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "needs_approval")

    def test_create_without_approval_exits_nonzero(self):
        code, payload = self._run(["create", "--name", "heavy", "--live"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "needs_approval")

    def test_offload_dry_run_lists_planned_steps(self):
        code, payload = self._run(["offload", "heavy", "--create", "--approved", "--", "python3", "train.py"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "dry_run")
        self.assertEqual([step["operation"] for step in payload["steps"]], ["create", "exec"])

    def test_offload_dry_run_without_approval_exits_nonzero(self):
        code, payload = self._run(["offload", "heavy", "--create", "--", "python3", "train.py"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "needs_approval")

    def test_live_offload_uses_the_fake_transport(self):
        transport = FakeTransport(routes={
            ("GET", "/v1/machines"): json_response(200, {"machines": [{"id": "m_abc123", "name": "heavy", "state": "running"}]}),
            ("GET", "/v1/machines/m_abc123"): json_response(200, {"id": "m_abc123", "name": "heavy", "state": "running"}),
            ("POST", "/v1/machines/m_abc123/exec"): json_response(200, {"stdout": "hi\n", "stderr": "", "exitCode": 0}),
        })
        self._patch_plug(transport)
        code, payload = self._run(["offload", "heavy", "--live", "--approved", "--", "echo", "hi"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "executed")
        self.assertEqual([c["path"] for c in transport.calls],
                         ["/v1/machines", "/v1/machines/m_abc123", "/v1/machines/m_abc123/exec"])

    def test_live_offload_create_waits_for_ready_and_uses_machine_id(self):
        transport = FakeTransport(routes={
            ("GET", "/v1/machines"): json_response(200, {"machines": []}),
            ("POST", "/v1/machines"): json_response(202, {"id": "op_1", "machineId": "m_new1", "state": "queued"}),
            ("GET", "/v1/machines/m_new1"): [
                json_response(200, {"id": "m_new1", "state": "queued"}),
                json_response(200, {"id": "m_new1", "state": "running"}),
            ],
            ("POST", "/v1/machines/m_new1/exec"): json_response(200, {"stdout": "ok\n", "exitCode": 0}),
        })
        self._patch_plug(transport)
        code, payload = self._run(["offload", "heavy", "--create", "--live", "--approved",
                                   "--wait-timeout", "1", "--", "python3", "train.py"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "executed")
        self.assertEqual([c["path"] for c in transport.calls],
                         ["/v1/machines", "/v1/machines", "/v1/machines/m_new1",
                          "/v1/machines/m_new1", "/v1/machines/m_new1/exec"])

    def test_live_offload_create_failure_reports_machine_failed(self):
        transport = FakeTransport(routes={
            ("GET", "/v1/machines"): json_response(200, {"machines": []}),
            ("POST", "/v1/machines"): json_response(202, {"id": "op_1", "machineId": "m_new1", "state": "queued"}),
            ("GET", "/v1/machines/m_new1"): json_response(200, {"id": "m_new1", "state": "error"}),
        })
        self._patch_plug(transport)
        code, payload = self._run(["offload", "heavy", "--create", "--live", "--approved",
                                   "--wait-timeout", "1", "--", "echo", "hi"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["reason_code"], "machine_failed")
        self.assertNotIn("/v1/machines/m_new1/exec", [c["path"] for c in transport.calls])

    def test_live_offload_starts_a_stopped_machine(self):
        transport = FakeTransport(routes={
            ("GET", "/v1/machines"): json_response(200, {"machines": [{"id": "m_abc123", "name": "heavy", "state": "stopped"}]}),
            ("POST", "/v1/machines/m_abc123/start"): json_response(202, {"id": "op_2", "state": "queued"}),
            ("GET", "/v1/machines/m_abc123"): json_response(200, {"id": "m_abc123", "state": "running"}),
            ("POST", "/v1/machines/m_abc123/exec"): json_response(200, {"stdout": "ok\n", "exitCode": 0}),
        })
        self._patch_plug(transport)
        code, payload = self._run(["offload", "heavy", "--live", "--approved", "--", "echo", "hi"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "executed")
        self.assertEqual([c["path"] for c in transport.calls],
                         ["/v1/machines", "/v1/machines/m_abc123/start",
                          "/v1/machines/m_abc123", "/v1/machines/m_abc123/exec"])

    def test_live_exec_non_2xx_exits_nonzero(self):
        transport = FakeTransport(routes={
            ("POST", "/v1/machines/m_abc123/exec"): json_response(500, {"error": {"code": "server_error"}}),
        })
        self._patch_plug(transport)
        code, payload = self._run(["exec", "m_abc123", "--live", "--approved", "--", "echo", "hi"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "unavailable")
        self.assertEqual(payload["reason_code"], "upstream_error")


if __name__ == "__main__":
    unittest.main()
