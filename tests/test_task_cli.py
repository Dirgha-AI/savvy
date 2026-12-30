"""CLI tests for `savvy task`: JSON output, exit codes, HTTP/in-process modes."""
import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy import cli  # noqa: E402
from savvy import task_cli  # noqa: E402
from savvy.task_http import TaskServer, write_token_file  # noqa: E402
from savvy.task_service import TaskService  # noqa: E402


class FakeAdapter:
    def __init__(self):
        self.calls = []

    def execute(self, action, context, *, approved=False):
        self.calls.append((action.kind, action.text, approved))
        return {"status": "executed", "reason": "fake"}

    def capture(self, context):
        return b"\x89PNG\r\n\x1a\nfake"


class CliTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = mock.patch.dict(
            os.environ,
            {
                "SAVVY_HOME": str(self.home),
                "SAVVY_TASK_URL": "",
                "SAVVY_TASK_STATE_DIR": "",
            },
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["task", *argv])
        return code, out.getvalue(), err.getvalue()

    @property
    def state_dir(self) -> Path:
        return self.home / "task"


class InProcessCliTests(CliTestBase):
    def test_lifecycle_json_and_events(self):
        code, out, err = self.run_cli("start", "--goal", "open mail", "--task-id", "cli-1")
        self.assertEqual(code, 0, err)
        started = json.loads(out)
        self.assertEqual(started["task_id"], "cli-1")
        self.assertEqual(started["state"], "running")

        code, out, _ = self.run_cli("status", "--task-id", "cli-1")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["goal"], "open mail")

        code, out, _ = self.run_cli("inject", "--task-id", "cli-1", "type hello")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["event"]["kind"], "task.injected")

        code, out, _ = self.run_cli("pause", "--task-id", "cli-1")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["state"], "paused")

        code, out, _ = self.run_cli("resume", "--task-id", "cli-1")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["state"], "running")

        code, out, _ = self.run_cli("events", "--task-id", "cli-1", "--after", "1")
        self.assertEqual(code, 0)
        events = json.loads(out)["events"]
        self.assertEqual([e["seq"] for e in events], [2, 3, 4])
        self.assertEqual([e["kind"] for e in events],
                         ["task.injected", "task.paused", "task.resumed"])

        code, out, _ = self.run_cli("stop", "--task-id", "cli-1")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["state"], "stopped")

        # Invalid transition is a clear non-zero JSON error.
        code, out, err = self.run_cli("pause", "--task-id", "cli-1")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        payload = json.loads(err)
        self.assertEqual(payload["code"], "invalid_transition")

    def test_json_flag_is_accepted_on_task_verbs(self):
        code, out, err = self.run_cli("start", "--goal", "g", "--task-id", "j-1", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["task_id"], "j-1")
        for argv in (
            ("status", "--task-id", "j-1", "--json"),
            ("inject", "--task-id", "j-1", "hi", "--json"),
            ("pause", "--task-id", "j-1", "--json"),
            ("resume", "--task-id", "j-1", "--json"),
            ("events", "--task-id", "j-1", "--json"),
            ("screenshots", "--task-id", "j-1", "--json"),
            ("stop", "--task-id", "j-1", "--json"),
        ):
            code, out, err = self.run_cli(*argv)
            self.assertEqual(code, 0, f"{argv}: {err}")
            self.assertIsInstance(json.loads(out), dict)

    def test_screenshots_list_and_unsupported_capture_fail_closed(self):
        self.run_cli("start", "--goal", "g", "--task-id", "s-cli")
        code, out, _ = self.run_cli("screenshots", "--task-id", "s-cli")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["screenshots"], [])
        code, out, err = self.run_cli("screenshots", "--task-id", "s-cli", "--capture")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        payload = json.loads(err)
        self.assertEqual(payload["code"], "screenshot_unsupported")

    def test_respond_against_persisted_pending_request(self):
        svc = TaskService(self.state_dir)
        svc.start_task("ask", task_id="r-cli")
        req = svc.request_input("r-cli", "which file?")
        code, out, _ = self.run_cli(
            "respond", "--task-id", "r-cli", "--request-id", req, "report.csv"
        )
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["event"]["kind"], "task.responded")
        self.assertEqual(payload["request_id"], req)
        code, out, _ = self.run_cli("status", "--task-id", "r-cli")
        status = json.loads(out)
        self.assertEqual(status["answered_requests"], [req])
        self.assertEqual(status["pending_requests"], [])
        code, _, err = self.run_cli("respond", "--task-id", "r-cli", "x")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(err)["code"], "unknown_request")

    def test_action_dry_run_and_approval_required_exit_code(self):
        self.run_cli("start", "--goal", "g", "--task-id", "a-cli")
        code, out, _ = self.run_cli(
            "action", "--task-id", "a-cli", "--json", '{"kind":"observe"}'
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["status"], "dry_run")
        code, out, _ = self.run_cli(
            "action", "--task-id", "a-cli",
            "--json", '{"kind":"click","text":"save"}',
        )
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "needs_approval")
        self.assertEqual(payload["code"], "approval_required")

    def test_approve_decision_is_idempotent(self):
        self.run_cli("start", "--goal", "g", "--task-id", "decide-cli")
        action = '{"kind":"click","text":"save","target":"save-button"}'
        code, out, err = self.run_cli(
            "approve", "--task-id", "decide-cli",
            "--approval-id", "ap-cli-decide", "--decision", "approved",
            "--actor", "operator-cli", "--json", action,
        )
        self.assertEqual(code, 0, err)
        first = json.loads(out)
        self.assertEqual(first["decision"], "approved")
        self.assertEqual(first["actor"], "operator-cli")
        code, out, err = self.run_cli(
            "approve", "--task-id", "decide-cli",
            "--approval-id", "ap-cli-decide", "--decision", "approved",
            "--actor", "operator-cli", "--json", action,
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), first)

    def test_action_adapter_selection_and_actuator_writes_need_approval(self):
        self.run_cli("start", "--goal", "g", "--task-id", "ad-cli")
        # Actuator selection still plans a read (guidance is never dispatched).
        code, out, err = self.run_cli(
            "action", "--task-id", "ad-cli", "--adapter", "actuator",
            "--json", '{"kind":"read","target":"title"}',
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "dry_run")

        # A write through the live actuator is refused without an approval id.
        code, out, err = self.run_cli(
            "action", "--task-id", "ad-cli", "--adapter", "actuator",
            "--json", '{"kind":"click","text":"save"}',
        )
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(json.loads(err)["code"], "approval_required")

        # Default adapter stays dry-run: the service reports needs_approval.
        code, out, _ = self.run_cli(
            "action", "--task-id", "ad-cli",
            "--json", '{"kind":"click","text":"save"}',
        )
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["status"], "needs_approval")

    def test_resolve_client_defaults_to_dry_run_and_can_select_actuator(self):
        ns = argparse.Namespace(state_dir=str(self.state_dir), url=None,
                                token_file=None, timeout=1.0)
        client, _ = task_cli._resolve_client(ns)
        self.assertEqual(client.service.adapter.actuator.mode.value, "dry-run")
        self.assertEqual(client.service.adapter_name, "dry-run")
        client, _ = task_cli._resolve_client(ns, adapter_kind="actuator")
        self.assertEqual(client.service.adapter.actuator.mode.value, "drive")
        self.assertEqual(client.service.adapter_name, "actuator")

    def test_unknown_adapter_is_usage_exit_2(self):
        with self.assertRaises(SystemExit) as ctx:
            with contextlib.redirect_stderr(io.StringIO()):
                self.run_cli("action", "--adapter", "bogus", "--json",
                             '{"kind":"read"}')
        self.assertEqual(ctx.exception.code, 2)

    def test_unknown_verb_is_usage_exit_2(self):
        with self.assertRaises(SystemExit) as ctx:
            with contextlib.redirect_stderr(io.StringIO()):
                self.run_cli("bogus")
        self.assertEqual(ctx.exception.code, 2)

    def test_discovery_falls_back_to_in_process_when_server_unreachable(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "server.json").write_text(
            json.dumps({"url": "http://127.0.0.1:1"}), encoding="utf-8"
        )
        code, out, err = self.run_cli("start", "--goal", "fallback")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["state"], "running")


class HttpCliTests(CliTestBase):
    def setUp(self):
        super().setUp()
        self.token_file = self.root / "token"
        write_token_file(self.token_file, "cli-token-0123456789")
        self.state = self.root / "server-state"
        self.adapter = FakeAdapter()
        self.service = TaskService(self.state, adapter=self.adapter)
        self.addCleanup(self.service.close)
        self.server = TaskServer(self.service, self.token_file, port=0).start()
        self.addCleanup(self.server.stop)

    def http_cli(self, *argv):
        return self.run_cli(*argv, "--url", self.server.url,
                            "--token-file", str(self.token_file))

    def test_http_verbs_and_json(self):
        code, out, err = self.http_cli("start", "--goal", "remote", "--task-id", "h1")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["state"], "running")
        code, out, _ = self.http_cli("status", "--task-id", "h1")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["goal"], "remote")
        code, out, _ = self.http_cli("inject", "--task-id", "h1", "focus")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["event"]["kind"], "task.injected")
        code, out, _ = self.http_cli("pause", "--task-id", "h1")
        self.assertEqual(json.loads(out)["state"], "paused")
        code, out, _ = self.http_cli("resume", "--task-id", "h1")
        self.assertEqual(json.loads(out)["state"], "running")
        code, out, _ = self.http_cli("events", "--task-id", "h1", "--limit", "2")
        self.assertEqual(len(json.loads(out)["events"]), 2)
        code, out, _ = self.http_cli("screenshots", "--task-id", "h1", "--capture")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["artifact_kind"], "screenshot")
        code, out, _ = self.http_cli("stop", "--task-id", "h1")
        self.assertEqual(json.loads(out)["state"], "stopped")

    def test_http_approval_flow_and_denied_exit(self):
        self.http_cli("start", "--goal", "g", "--task-id", "h2")
        action = '{"kind":"click","text":"save","target":"save-button"}'
        code, out, err = self.http_cli(
            "approve", "--task-id", "h2", "--json", action
        )
        self.assertEqual(code, 0, err)
        approval_id = json.loads(out)["approval_id"]
        code, out, _ = self.http_cli(
            "action", "--task-id", "h2", "--json", action,
            "--approval-id", approval_id,
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["status"], "executed")
        # Missing approval id -> HTTP 409 mapped to exit 1 + JSON error.
        code, out, err = self.http_cli("action", "--task-id", "h2", "--json", action)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(json.loads(err)["code"], "approval_required")
        # Reusing the consumed id -> HTTP 403 mapped to exit 1.
        code, out, err = self.http_cli(
            "action", "--task-id", "h2", "--json", action,
            "--approval-id", approval_id,
        )
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(err)["code"], "approval_denied")

    def test_http_refuses_per_request_adapter_selection(self):
        self.http_cli("start", "--goal", "g", "--task-id", "h-adapter")
        code, out, err = self.http_cli(
            "action", "--task-id", "h-adapter", "--adapter", "actuator",
            "--json", '{"kind":"read"}',
        )
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(json.loads(err)["code"], "invalid_action")

    def test_http_auth_and_token_errors_exit_3(self):
        other = self.root / "other-token"
        write_token_file(other, "wrong-token-0123456789")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main([
                "task", "status", "--url", self.server.url,
                "--token-file", str(other),
            ])
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(err.getvalue())["code"], "unauthorized")

        missing = self.root / "missing-token"
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main([
                "task", "status", "--url", self.server.url,
                "--token-file", str(missing),
            ])
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(err.getvalue())["code"], "invalid_token_file")

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main([
                "task", "status", "--url", "http://127.0.0.1:1",
                "--token-file", str(self.token_file), "--timeout", "0.5",
            ])
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(err.getvalue())["code"], "transport_error")

    def test_discovery_uses_reachable_server(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        write_token_file(self.state_dir / "token", "cli-token-0123456789")
        (self.state_dir / "server.json").write_text(
            json.dumps({"url": self.server.url}), encoding="utf-8"
        )
        code, out, err = self.run_cli("start", "--goal", "via-discovery",
                                      "--task-id", "disc-1")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["state"], "running")
        # The task lives in the server's service, not an in-process copy.
        self.assertEqual(self.service.status("disc-1")["goal"], "via-discovery")


if __name__ == "__main__":
    unittest.main()
