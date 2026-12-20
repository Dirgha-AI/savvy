"""Savvy NOCA-style adapter tests (in-process) and `savvy noca` CLI tests
against the loopback fake service fixture (no live VM)."""
import base64
import contextlib
import io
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

from savvy.cli import main as cli_main  # noqa: E402
from savvy.noca_adapter import SavvyLiteAdapter  # noqa: E402
from savvy.noca_controllers import InvalidPath, UnknownRoute  # noqa: E402
from savvy.noca_lite import (  # noqa: E402
    NoSession,
    SessionRunning,
    SessionTerminated,
    StaleStateId,
)
from savvy.noca_tasks import TaskControl, TaskStore  # noqa: E402
from savvy.tool_registry import (  # noqa: E402
    ToolRegistry,
    ToolSpec,
    UnknownTool,
    builtin_specs,
)

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA"
    "60e6kgAAAABJRU5ErkJggg==")


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli_main(argv)
    return code, out.getvalue(), err.getvalue()


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.registry = ToolRegistry()
        for spec in builtin_specs():
            self.registry.register(spec)
        self.registry.bind("browser.read", lambda args: {"url": "about:blank"})
        self.registry.bind("desktop.click",
                           lambda args: self.calls.append(("click", args)) or {"ok": True})
        self.registry.bind("terminal.exec",
                           lambda args: {"stdout": f"ran {args.get('command')}"})
        self.registry.bind("browser.navigate",
                           lambda args: {"url": args.get("url", "")})
        self.registry.register(ToolSpec(
            "browser.upload", "browser", "POST", "/v1/browser/upload",
            "Upload a file", mutating=True))
        self.approved_calls = []

        def approver(service, method, path, body):
            self.approved_calls.append((service, method, path))
            return True

        self.adapter = SavvyLiteAdapter(
            self.registry,
            observer=lambda: {"screenshot": TINY_PNG, "width": 640, "height": 480},
            approver=approver, dry_run=True)

    def test_catalog_is_noca_v2_with_honest_availability(self):
        catalog = self.adapter.tools_catalog()
        self.assertEqual(catalog["version"], 2)
        by_name = {tool["name"]: tool for tool in catalog["tools"]}
        self.assertEqual(set(by_name["desktop.click"]),
                         {"name", "service", "method", "path", "mutating",
                          "available", "description"})
        self.assertEqual(by_name["desktop.click"]["service"], "computer")
        self.assertTrue(by_name["browser.read"]["available"])
        self.assertFalse(by_name["browser.upload"]["available"])

    def test_session_lifecycle(self):
        with self.assertRaises(NoSession):
            self.adapter.view()
        self.assertEqual(self.adapter.session_start()["status"], "running")
        with self.assertRaises(SessionRunning):
            self.adapter.session_start("other")
        self.assertEqual(self.adapter.session_start("other", force=True)["status"],
                         "running")
        self.adapter.session_terminate()
        with self.assertRaises(SessionTerminated):
            self.adapter.send("browser", "GET", "/v1/browser/page")

    def test_view_issues_fresh_state_and_stale_is_refused(self):
        self.adapter.session_start()
        view1 = self.adapter.view()
        view2 = self.adapter.view()
        self.assertEqual((view1.state_id, view2.state_id), ("state-1", "state-2"))
        self.assertEqual(view2.width, 640)
        self.assertTrue(view2.screenshot_sha256)
        with self.assertRaises(StaleStateId):
            self.adapter.send("computer", "POST", "/v1/computer/click",
                              json_body={"x": 1, "y": 2}, state_id=view1.state_id,
                              approved=True)
        with self.assertRaises(StaleStateId):
            self.adapter.send("computer", "POST", "/v1/computer/click",
                              json_body={"x": 1, "y": 2}, state_id="never-issued",
                              approved=True)
        envelope = self.adapter.send("computer", "POST", "/v1/computer/click",
                                     json_body={"x": 1, "y": 2},
                                     state_id=view2.state_id, approved=True)
        self.assertEqual(envelope["status_code"], 200)
        self.assertEqual(envelope["body"], {"dry_run": True, "tool": "desktop.click"})
        self.assertEqual(self.calls, [])
        self.assertEqual(envelope["service"], "computer")
        self.assertEqual(envelope["route"], "desktop.click")

    def test_unknown_route_and_invalid_path_are_typed_errors(self):
        self.adapter.session_start()
        with self.assertRaises(UnknownRoute):
            self.adapter.send("browser", "GET", "/v1/browser/nope")
        with self.assertRaises(InvalidPath):
            self.adapter.send("browser", "GET", "/v1/browser/../page")
        with self.assertRaises(UnknownTool):
            self.registry.get("no.such.tool")

    def test_mutating_requires_approval_and_approver(self):
        self.adapter.session_start()
        envelope = self.adapter.send("browser", "POST", "/v1/browser/navigate",
                                     json_body={"url": "https://example.com"})
        self.assertEqual(envelope["status_code"], 403)
        self.assertEqual(envelope["body"]["error"], "approval_required")
        denied = SavvyLiteAdapter(self.registry, dry_run=True)
        denied.session_start()
        envelope = denied.send("browser", "POST", "/v1/browser/navigate",
                               json_body={"url": "https://example.com"}, approved=True)
        self.assertEqual(envelope["body"]["error"], "approval_required")
        envelope = self.adapter.send("browser", "POST", "/v1/browser/navigate",
                                     json_body={"url": "https://example.com"},
                                     approved=True)
        self.assertEqual(envelope["status_code"], 200)
        self.assertEqual(len(self.approved_calls), 1)

    def test_gate_blocks_destructive_command_body(self):
        self.adapter.session_start()
        envelope = self.adapter.send("terminal", "POST", "/v1/terminal/exec",
                                     json_body={"command": "rm -rf /"},
                                     approved=True)
        self.assertEqual(envelope["status_code"], 403)
        self.assertEqual(envelope["body"]["error"], "gate_block")

    def test_unavailable_tool_returns_503_envelope(self):
        self.adapter.session_start()
        envelope = self.adapter.send("browser", "POST", "/v1/browser/upload",
                                     approved=True)
        self.assertEqual(envelope["status_code"], 503)
        self.assertEqual(envelope["body"]["error"], "route_unavailable")
        self.assertEqual(self.adapter.status()["error_count"], 1)

    def test_live_mode_executes_handler_and_returns_envelope_data(self):
        live = SavvyLiteAdapter(self.registry, dry_run=False,
                                approver=lambda *args: True)
        live.session_start()
        view = live.view()
        envelope = live.send("computer", "POST", "/v1/computer/click",
                             json_body={"x": 5, "y": 6},
                             state_id=view.state_id, approved=True)
        self.assertEqual(envelope["status_code"], 200)
        self.assertEqual(envelope["body"], {"result": {"ok": True}})
        self.assertEqual(self.calls[0][1]["state_id"], view.state_id)


class NocaCliTests(unittest.TestCase):
    def setUp(self):
        self.service = noca_fake_service.FakeNocaService()
        self.service.start()
        self.base = self.service.base_url
        self.token = noca_fake_service.TOKEN

    def tearDown(self):
        self.service.stop()

    def test_tools_local_and_remote(self):
        code, out, _ = run_cli(["noca", "tools", "--local"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["version"], 2)
        self.assertEqual(len(payload["tools"]), 10)
        code, out, err = run_cli(["noca", "tools", "--base-url", self.base,
                                  "--token", self.token])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(json.loads(out)["tools"]), 8)

    def test_health_probe_ok_and_auth_failure(self):
        code, out, _ = run_cli(["noca", "health", "--base-url", self.base,
                                "--service", "computer", "--token", self.token])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual([c["path"] for c in payload["checks"]],
                         ["/health/live", "/health/ready"])
        code, out, _ = run_cli(["noca", "health", "--base-url", self.base,
                                "--service", "browser", "--token", self.token])
        self.assertEqual(code, 0)
        self.assertEqual([c["path"] for c in json.loads(out)["checks"]], ["/health"])

    def test_send_dry_run_dispatches_nothing_and_live_dispatches(self):
        base_argv = ["noca", "send", "--base-url", self.base, "--token", self.token,
                     "--service", "browser", "--method", "POST",
                     "--path", "/v1/browser/navigate",
                     "--json", '{"url": "https://example.com"}']
        code, out, err = run_cli(base_argv + ["--approved"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "dry_run")
        self.assertFalse(any(r["path"].startswith("/v1/browser/navigate")
                             for r in self.service.requests))
        code, out, _ = run_cli(base_argv)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["status"], "needs_approval")
        code, out, err = run_cli(base_argv + ["--approved", "--mode", "live"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "executed")
        posts = [r for r in self.service.requests
                 if r["path"].startswith("/v1/browser/navigate")]
        self.assertEqual(len(posts), 1)
        self.assertIn("https://example.com", posts[0]["body"].decode())

    def test_send_blocked_by_gate_or_allowlist(self):
        code, out, _ = run_cli([
            "noca", "send", "--base-url", self.base, "--token", self.token,
            "--service", "terminal", "--method", "POST", "--path", "/v1/terminal/exec",
            "--json", '{"command": "rm -rf /"}', "--approved", "--mode", "live"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["status"], "blocked")
        code, out, _ = run_cli([
            "noca", "send", "--base-url", self.base, "--token", self.token,
            "--service", "browser", "--method", "POST", "--path", "/v1/browser/nope",
            "--approved"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["reason_code"], "unknown_route")
        self.assertFalse(any(r["path"].startswith("/v1/terminal/exec")
                             for r in self.service.requests))

    def test_import_and_export_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipts = Path(tmp) / "receipts.jsonl"
            code, out, err = run_cli([
                "noca", "import", "--traj", str(FIXTURES / "traj.jsonl"),
                "--summary", str(FIXTURES / "summary.json"),
                "--receipts", str(receipts),
                "--secret", "super-secret-token-123"])
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertTrue(payload["receipt_ok"])
            self.assertEqual(payload["events"], 5)
            self.assertEqual(len(payload["replay_plan"]["steps"]), 3)
            self.assertNotIn("super-secret-token-123", receipts.read_text())
            store_path = Path(tmp) / "tasks.jsonl"
            store = TaskStore(store_path)
            control = TaskControl(store, "t-export")
            control.start("demo")
            control.record_action("computer", "GET", "/v1/computer/state",
                                  "computer.state", status_code=200)
            control.stop("succeeded")
            out_dir = Path(tmp) / "out"
            code, out, err = run_cli([
                "noca", "export", "--store", str(store_path),
                "--task-id", "t-export", "--out", str(out_dir)])
            self.assertEqual(code, 0, err)
            self.assertTrue((out_dir / "traj.jsonl").exists())
            summary = json.loads((out_dir / "summary.json").read_text())
            self.assertEqual(summary["task_id"], "t-export")

    def test_cli_error_is_json_free_stderr_and_nonzero(self):
        code, out, err = run_cli([
            "noca", "send", "--base-url", self.base, "--token", "wrong-token",
            "--service", "browser", "--method", "GET", "--path", "/v1/browser/page"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("auth_denied", err)
        self.assertNotIn("wrong-token", err)


if __name__ == "__main__":
    unittest.main()
