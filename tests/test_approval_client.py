"""Dirgha approval-centre client: argv-only, fail-closed, schema-checked."""
from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from savvy.approval_client import (
    ApprovalClientError,
    DirghaApprovalClient,
    RequestSpec,
    approval_authority,
    find_dirgha_binary,
)
from savvy.gate import Action

RECORD = {
    "schema": "dirgha.approval/v1",
    "id": "apr_1",
    "workspaceId": "wsp_test",
    "kind": "tool_action",
    "requester": {"id": "savvy", "kind": "agent"},
    "action": {"tool": "gui.click", "action": "click", "target": "Save", "inputDigest": "sha256:" + "a" * 64},
    "resource": {"summary": "click Save", "diffRef": None, "contextRef": None},
    "riskLevel": "medium",
    "stepUp": {"required": False, "methods": []},
    "ttlSeconds": 300,
    "createdAt": "2027-01-02T00:00:00Z",
    "expiresAt": "2027-01-02T00:05:00Z",
    "status": "pending",
    "decision": None,
    "cancelled": None,
    "auditRef": None,
    "receiptRef": None,
}


def fake_dirgha(directory: str, responses: dict[str, dict], log: str) -> str:
    """A fake `dirgha` executable: writes argv to log, prints the matching JSON."""
    script = Path(directory) / "dirgha"
    body = ["#!/usr/bin/env python3", "import json, sys",
            f"open({log!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')",
            f"responses = json.loads({json.dumps(json.dumps(responses))})",
            "key = ' '.join(sys.argv[2:4])",
            "payload = responses.get(key) or responses.get(sys.argv[2]) or {'ok': False, 'error': {'code': 'unknown', 'message': 'no such command'}}",
            "print(json.dumps(payload))",
            "sys.exit(0 if payload.get('ok') else 1)"]
    script.write_text("\n".join(body) + "\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


class TestApprovalClient(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.log = os.path.join(self.tmp.name, "calls.log")
        self.responses = {
            "list": {"ok": True, "approvals": [RECORD]},
            "show apr_1": {"ok": True, "approval": RECORD},
            "request --kind=tool_action": {"ok": True, "approval": RECORD},
            "approve apr_1": {"ok": True, "approval": {**RECORD, "status": "approved"}},
        }
        self.binary = fake_dirgha(self.tmp.name, self.responses, self.log)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def calls(self) -> list[str]:
        return Path(self.log).read_text(encoding="utf-8").splitlines()

    def test_finds_binary_from_env_and_path(self) -> None:
        self.assertEqual(find_dirgha_binary({"DIRGHA_BIN": self.binary}), self.binary)
        self.assertIsNone(find_dirgha_binary({"DIRGHA_BIN": "/nope/dirgha"}))
        self.assertEqual(find_dirgha_binary({"PATH": self.tmp.name}), self.binary)

    def test_list_and_show_validate_records(self) -> None:
        client = DirghaApprovalClient(self.binary)
        self.assertEqual([row["id"] for row in client.list(status="pending")], ["apr_1"])
        self.assertEqual(client.show("apr_1")["status"], "pending")
        self.assertEqual(self.calls(), ["approvals list --status=pending --json", "approvals show apr_1 --json"])

    def test_request_maps_the_action_to_argv(self) -> None:
        client = DirghaApprovalClient(self.binary)
        action = Action(kind="gui.click", text="click", target="Save")
        spec = RequestSpec.from_action(action, workspace_id="wsp_test", target="Save")
        record = client.request(spec, action)
        self.assertEqual(record["id"], "apr_1")
        call = self.calls()[0]
        self.assertTrue(call.startswith("approvals request --kind=tool_action --tool=savvy --action=gui.click"))
        self.assertIn("--target=Save", call)
        self.assertIn("--workspace=wsp_test", call)

    def test_decide_rejects_an_unknown_verdict(self) -> None:
        client = DirghaApprovalClient(self.binary)
        with self.assertRaises(ApprovalClientError):
            client.decide("apr_1", "maybe")
        self.assertEqual(client.decide("apr_1", "approve")["status"], "approved")

    def test_invalid_record_fails_closed(self) -> None:
        broken = {key: value for key, value in RECORD.items() if key != "action"}
        self.responses["list"] = {"ok": True, "approvals": [broken]}
        fake_dirgha(self.tmp.name, self.responses, self.log)
        client = DirghaApprovalClient(self.binary)
        with self.assertRaises(ApprovalClientError) as caught:
            client.list()
        self.assertEqual(caught.exception.code, "approval_record_invalid")

    def test_cli_error_is_reported_with_its_code(self) -> None:
        self.responses["show apr_1"] = {"ok": False, "error": {"code": "not_found", "message": "Approval apr_1 not found"}}
        fake_dirgha(self.tmp.name, self.responses, self.log)
        client = DirghaApprovalClient(self.binary)
        with self.assertRaises(ApprovalClientError) as caught:
            client.show("apr_1")
        self.assertEqual(caught.exception.code, "not_found")

    def test_non_object_payload_fails_closed(self) -> None:
        script = Path(self.tmp.name) / "dirgha"
        script.write_text("#!/usr/bin/env python3\nprint('[]')\n", encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        client = DirghaApprovalClient(str(script))
        with self.assertRaises(ApprovalClientError) as caught:
            client.list()
        self.assertEqual(caught.exception.code, "approval_client_bad_output")

    def test_nested_schema_violation_fails_closed(self):
        broken = {**RECORD, "action": {"tool": "gui.click", "action": "click", "target": "Save"}}
        self.responses["list"] = {"ok": True, "approvals": [broken]}
        fake_dirgha(self.tmp.name, self.responses, self.log)
        client = DirghaApprovalClient(self.binary)
        with self.assertRaises(ApprovalClientError) as caught:
            client.list()
        self.assertEqual(caught.exception.code, "approval_record_invalid")
        self.assertIn("inputDigest", str(caught.exception))

    def test_authority_is_none_without_a_binary(self) -> None:
        self.assertIsNone(approval_authority(env={"PATH": "/nonexistent", "DIRGHA_BIN": ""}))
        self.assertIsInstance(approval_authority(env={"DIRGHA_BIN": self.binary}), DirghaApprovalClient)


if __name__ == "__main__":
    unittest.main()
