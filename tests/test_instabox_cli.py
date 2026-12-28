"""InstaBox CLI tests: dry-run default, approvals, offload flow, exit codes, receipts. No network."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from savvy.gate import ActuationMode  # noqa: E402
from savvy.instabox import InstaboxResponse  # noqa: E402
from savvy.instabox_cli import main as instabox_main  # noqa: E402
from savvy.instabox_plug import InstaboxPlug  # noqa: E402
from savvy.receipts import verify  # noqa: E402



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


class CliTests(unittest.TestCase):
    def setUp(self):
        self._home = tempfile.TemporaryDirectory()
        self.addCleanup(self._home.cleanup)
        patcher = mock.patch.dict(os.environ, {"SAVVY_HOME": self._home.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, argv):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = instabox_main(argv)
        return code, json.loads(buffer.getvalue())

    def _patch_plug(self, transport):
        import savvy.instabox_cli as cli
        original = cli._plug
        cli._plug = lambda args, **kwargs: InstaboxPlug(transport, mode=ActuationMode.DRIVE,
                                                        unavailable_cooldown_s=0, **kwargs)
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
                                   "--wait-timeout", "5", "--", "python3", "train.py"])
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

    def test_dry_run_writes_a_hash_only_receipt(self):
        code, payload = self._run(["machines"])
        self.assertEqual(code, 0)
        self.assertTrue(payload["receipt_hash"])
        receipts = Path(self._home.name) / "instabox" / "receipts.jsonl"
        self.assertTrue(receipts.exists())
        self.assertIn(payload["receipt_hash"], receipts.read_text(encoding="utf-8"))

    def test_offload_create_fails_closed_on_unreadable_machine_list(self):
        transport = FakeTransport(routes={
            ("GET", "/v1/machines"): InstaboxResponse(200, {"Content-Type": "application/json"}, b"not json"),
        })
        self._patch_plug(transport)
        code, payload = self._run(["offload", "heavy", "--create", "--live", "--approved", "--", "echo", "hi"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["reason_code"], "bad_response")
        self.assertEqual([c["path"] for c in transport.calls], ["/v1/machines"])

    def test_exec_nonzero_remote_exit_code_exits_nonzero(self):
        transport = FakeTransport(routes={
            ("POST", "/v1/machines/m_abc123/exec"): json_response(200, {"stdout": "", "exitCode": 7}),
        })
        self._patch_plug(transport)
        code, payload = self._run(["exec", "m_abc123", "--live", "--approved", "--", "python3", "train.py"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "executed")
        self.assertEqual(payload["body"]["exitCode"], 7)

    def test_offload_nonzero_remote_exit_code_exits_nonzero(self):
        transport = FakeTransport(routes={
            ("GET", "/v1/machines"): json_response(200, {"machines": [{"id": "m_abc123", "name": "heavy", "state": "running"}]}),
            ("GET", "/v1/machines/m_abc123"): json_response(200, {"id": "m_abc123", "name": "heavy", "state": "running"}),
            ("POST", "/v1/machines/m_abc123/exec"): json_response(200, {"stdout": "", "exitCode": 7}),
        })
        self._patch_plug(transport)
        code, payload = self._run(["offload", "heavy", "--live", "--approved", "--", "python3", "train.py"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "executed")

    def test_offload_dry_run_reports_gate_block_not_approval(self):
        code, payload = self._run(["offload", "heavy", "--approved", "--", "rm", "-rf", "/"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["reason_code"], "gate_block")

    def test_live_offload_blocks_before_any_mutation(self):
        transport = FakeTransport()
        self._patch_plug(transport)
        code, payload = self._run(["offload", "heavy", "--create", "--live", "--approved", "--", "rm", "-rf", "/"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["reason_code"], "gate_block")
        self.assertEqual(transport.calls, [])
        self.assertTrue(payload["receipt_hash"])
        receipts = Path(self._home.name) / "instabox" / "receipts.jsonl"
        self.assertTrue(receipts.exists())

    def test_live_offload_validates_timeout_before_any_mutation(self):
        transport = FakeTransport()
        self._patch_plug(transport)
        code, payload = self._run(["offload", "heavy", "--create", "--live", "--approved",
                                   "--timeout", "0", "--", "echo", "hi"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["reason_code"], "validation")
        self.assertEqual(transport.calls, [])

    def test_live_offload_validates_wait_timeout_before_any_mutation(self):
        transport = FakeTransport()
        self._patch_plug(transport)
        code, payload = self._run(["offload", "heavy", "--create", "--live", "--approved",
                                   "--wait-timeout", "-1", "--", "echo", "hi"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["reason_code"], "validation")
        self.assertEqual(transport.calls, [])
        self.assertTrue(payload["receipt_hash"])
        receipts = Path(self._home.name) / "instabox" / "receipts.jsonl"
        records = [json.loads(line) for line in receipts.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["hash"], payload["receipt_hash"])
        self.assertEqual(records[0]["payload"]["status"], "blocked")
        self.assertEqual(records[0]["payload"]["reason_code"], "validation")
        self.assertEqual(verify(receipts), (True, "chain ok (1 records)"))

    def test_successful_live_offload_keeps_a_verifiable_receipt_chain(self):
        transport = FakeTransport(routes={
            ("GET", "/v1/machines"): json_response(200, {"machines": [{"id": "m_abc123", "name": "heavy", "state": "running"}]}),
            ("GET", "/v1/machines/m_abc123"): json_response(200, {"id": "m_abc123", "name": "heavy", "state": "running"}),
            ("POST", "/v1/machines/m_abc123/exec"): json_response(200, {"stdout": "hi\n", "exitCode": 0}),
        })
        self._patch_plug(transport)
        code, payload = self._run(["offload", "heavy", "--live", "--approved", "--", "echo", "hi"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "executed")
        receipts = Path(self._home.name) / "instabox" / "receipts.jsonl"
        ok, message = verify(receipts)
        self.assertTrue(ok, message)
        self.assertIn(payload["receipt_hash"], receipts.read_text(encoding="utf-8"))

    def test_live_offload_without_approval_writes_a_receipt(self):
        transport = FakeTransport()
        self._patch_plug(transport)
        code, payload = self._run(["offload", "heavy", "--create", "--live", "--", "echo", "hi"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "needs_approval")
        self.assertEqual(transport.calls, [])
        self.assertTrue(payload["receipt_hash"])

    def test_offload_create_fails_closed_on_malformed_machine_entries(self):
        transport = FakeTransport(routes={
            ("GET", "/v1/machines"): json_response(200, {"machines": ["bad"]}),
        })
        self._patch_plug(transport)
        code, payload = self._run(["offload", "heavy", "--create", "--live", "--approved", "--", "echo", "hi"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["reason_code"], "bad_response")
        self.assertEqual([c["path"] for c in transport.calls], ["/v1/machines"])

    def test_offload_missing_command_writes_a_receipt(self):
        code, payload = self._run(["offload", "heavy"])
        self.assertEqual(code, 2)
        self.assertEqual(payload["reason_code"], "missing_command")
        self.assertTrue(payload["receipt_hash"])
        receipts = Path(self._home.name) / "instabox" / "receipts.jsonl"
        self.assertTrue(receipts.exists())


if __name__ == "__main__":
    unittest.main()
