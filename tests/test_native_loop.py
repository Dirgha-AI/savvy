"""Tests for savvy.native_loop: governed multi-step native VLM loop (stdlib only)."""
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.actuator import ActOutcome, Actuator  # noqa: E402
from savvy.gate import ActuationMode  # noqa: E402
from savvy.locate import Element  # noqa: E402
from savvy.model_profiles import get_profile  # noqa: E402
from savvy.native_loop import (  # noqa: E402
    ModelTransportError,
    NativeLoop,
    OpenAICompatibleTransport,
    RunResult,
    ScriptedTransport,
    StaticObserver,
    StepRecord,
    build_native_messages,
    resolve_element,
    write_trace,
)
from savvy.native_actions import parse_native_action  # noqa: E402
from savvy.overlay import OverlayHud  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


class FakeExecutor:
    def __init__(self):
        self.calls = []

    def run(self, command):
        self.calls.append(command)
        return "ok"


class FakeToolExecutor:
    def __init__(self, result="tool-output"):
        self.calls = []
        self.result = result

    def __call__(self, action):
        self.calls.append(action)
        return self.result


class FakeActuator:
    def __init__(self, status="executed"):
        self.calls = []
        self.status = status

    def act(self, action, element, point, width=1080, height=2400, approved=False, **kwargs):
        self.calls.append({"action": action, "element": element, "point": point,
                           "approved": approved, "width": width, "height": height})
        return ActOutcome(status=self.status, action=action,
                          command=f"{action.kind} {action.target}".strip(),
                          receipt_hash="f" * 64, reason="dispatched")


def click_reply(x=500, y=500, thought="click it"):
    return (f"Thought: {thought}\n"
            f"Action: click(start_box='<|box_start|>({x},{y})<|box_end|>')")


class NativeLoopTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.receipts_path = self.tmp / "receipts.jsonl"
        self.receipts = ReceiptLog(self.receipts_path)

    def make_loop(self, replies, **kwargs):
        transport = ScriptedTransport(replies)
        kwargs.setdefault("observer", StaticObserver())
        kwargs.setdefault("mode", "dry-run")
        loop = NativeLoop(receipts=self.receipts, transport=transport,
                          model=kwargs.pop("model", "ui-tars-1.5-7b"), **kwargs)
        return loop, transport

    def test_dry_run_completes_with_receipts_and_trace(self):
        loop, transport = self.make_loop([
            click_reply(177, 549, "click the search box"),
            "Thought: type the query.\nAction: type(content='quarterly report')",
            "Thought: done.\nAction: finished(content='Searched for quarterly report')",
        ])
        trace = self.tmp / "trace.jsonl"
        result = loop.run("Search for the quarterly report", trace_path=trace)
        self.assertEqual(result.status, "done")
        self.assertEqual([s.status for s in result.steps], ["dry_run", "dry_run", "done"])
        self.assertEqual(result.receipts, 3)
        self.assertTrue(result.receipts_verified)
        self.assertEqual(result.final_text, "Searched for quarterly report")
        self.assertEqual(len(transport.calls), 3)
        ok, message = verify(self.receipts_path)
        self.assertTrue(ok, message)
        lines = [json.loads(line) for line in trace.read_text().splitlines()]
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[-1]["type"], "summary")
        self.assertEqual(lines[-1]["status"], "done")
        self.assertEqual(lines[0]["action"]["name"], "click")
        # The receipts never carry raw action text.
        raw_receipts = self.receipts_path.read_text()
        self.assertNotIn("quarterly report", raw_receipts)

    def test_dry_run_never_dispatches_even_with_executor(self):
        executor = FakeExecutor()
        loop, _ = self.make_loop([click_reply(), "Action: finished()"],
                                 executor=executor)
        result = loop.run("click")
        self.assertEqual(result.status, "done")
        self.assertEqual(executor.calls, [])
        self.assertEqual(result.steps[0].status, "dry_run")

    def test_blocked_action_reflects_and_recovers(self):
        loop, transport = self.make_loop([
            "Thought: type the password.\nAction: type(content='password: hunter2')",
            click_reply(900, 100, "click search"),
            "Action: finished(content='ok')",
        ], max_reflections=2)
        trace = self.tmp / "trace.jsonl"
        result = loop.run("Search", trace_path=trace)
        self.assertEqual(result.status, "done")
        self.assertEqual(result.reflections, 1)
        self.assertEqual([s.status for s in result.steps],
                         ["blocked", "dry_run", "done"])
        self.assertIn("credential", result.steps[0].reason)
        self.assertIn("Propose a different action", result.steps[0].reflection)
        # The reflection reached the model on the next call.
        self.assertTrue(any("Reflection:" in json.dumps(m)
                            for m in transport.calls[1]))
        trace_text = trace.read_text()
        self.assertNotIn("hunter2", trace_text)
        self.assertIn("[redacted credential]", trace_text)
        self.assertNotIn("hunter2", self.receipts_path.read_text())

    def test_reflection_budget_exhausted(self):
        loop, _ = self.make_loop([
            "Action: type(content='password: hunter2')",
            "Action: type(content='password: hunter3')",
            "Action: finished()",
        ], max_reflections=1)
        result = loop.run("type a password")
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.reflections, 1)
        self.assertEqual(len(result.steps), 2)

    def test_call_user_returns_user_input_required(self):
        loop, _ = self.make_loop([
            "Thought: login needed.\nAction: call_user(content='Please sign in')",
        ])
        result = loop.run("Open the dashboard")
        self.assertEqual(result.status, "user_input_required")
        self.assertEqual(result.final_text, "Please sign in")
        self.assertEqual(result.steps[0].status, "user_input_required")
        kinds = [json.loads(line)["kind"] for line in self.receipts_path.read_text().splitlines()]
        self.assertEqual(kinds, ["native.call_user"])

    def test_step_budget_exhausted(self):
        loop, _ = self.make_loop([click_reply(), click_reply(), click_reply()],
                                 max_steps=2)
        result = loop.run("click forever")
        self.assertEqual(result.status, "step_budget_exhausted")
        self.assertEqual(len(result.steps), 2)

    def test_parse_failure_reflects_then_stops(self):
        loop, _ = self.make_loop(["I am not sure what to do.",
                                  "Still no action."], max_reflections=1)
        result = loop.run("do something")
        self.assertEqual(result.status, "parse_failed")
        self.assertEqual(result.reflections, 1)
        self.assertEqual(len(result.steps), 2)
        self.assertIn("did not contain a valid Action", result.steps[0].reflection)

    def test_needs_approval_stops_without_approve(self):
        loop, _ = self.make_loop([
            "Action: type(content='delete file')",
            "Action: finished()",
        ])
        result = loop.run("delete the file")
        self.assertEqual(result.status, "needs_approval")
        self.assertEqual(len(result.steps), 1)
        self.assertEqual(result.steps[0].status, "needs_approval")

    def test_approved_confirm_action_continues(self):
        loop, _ = self.make_loop([
            "Action: type(content='delete file')",
            "Action: finished()",
        ], approved=True)
        result = loop.run("delete the file")
        self.assertEqual(result.status, "done")
        self.assertEqual([s.status for s in result.steps], ["dry_run", "done"])

    def test_hybrid_tool_actions_dry_run(self):
        tool_executor = FakeToolExecutor()
        loop, _ = self.make_loop([
            "Action: run(command='echo hi')",
            "Action: tool(name='search', arguments='{\"q\": \"x\"}')",
            "Action: finished()",
        ], tool_executor=tool_executor)
        result = loop.run("run a command and a tool")
        self.assertEqual(result.status, "done")
        self.assertEqual([s.status for s in result.steps],
                         ["dry_run", "dry_run", "done"])
        self.assertEqual(tool_executor.calls, [])
        kinds = [json.loads(line)["kind"] for line in self.receipts_path.read_text().splitlines()]
        self.assertEqual(kinds, ["native.tool_dry_run", "native.tool_dry_run", "native.done"])

    def test_hybrid_tool_actions_live_dispatch(self):
        tool_executor = FakeToolExecutor("42")
        loop, _ = self.make_loop([
            "Action: run(command='echo hi')",
            "Action: tool(name='search', arguments='{\"q\": \"x\"}')",
            "Action: finished()",
        ], mode="live", actuator=FakeActuator(), tool_executor=tool_executor)
        result = loop.run("run a command and a tool")
        self.assertEqual(result.status, "done")
        self.assertEqual([s.status for s in result.steps],
                         ["executed", "executed", "done"])
        self.assertEqual([a.kind for a in tool_executor.calls], ["script", "api"])
        kinds = [json.loads(line)["kind"] for line in self.receipts_path.read_text().splitlines()]
        self.assertEqual(kinds, ["native.tool_executed", "native.tool_executed", "native.done"])

    def test_hybrid_tool_blocked_and_live_without_executor(self):
        loop, _ = self.make_loop([
            "Action: run(command='sudo rm -rf /')",
        ], mode="live", actuator=FakeActuator(), tool_executor=FakeToolExecutor(),
            max_reflections=0)
        result = loop.run("wipe the disk")
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.steps[0].status, "blocked")

        self.receipts = ReceiptLog(self.tmp / "receipts2.jsonl")
        loop2, _ = self.make_loop([
            "Action: run(command='echo hi')",
        ], mode="live", actuator=FakeActuator(), tool_executor=None, max_reflections=0)
        result2 = loop2.run("run a command")
        self.assertEqual(result2.status, "blocked")
        self.assertIn("tool executor", result2.steps[0].reason)

    def test_live_mode_without_executor_blocks_upfront(self):
        loop, _ = self.make_loop([click_reply()], mode="live")
        result = loop.run("click")
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.reason, "live mode requires an executor")
        self.assertEqual(result.steps, [])

    def test_live_real_actuator_fails_closed_on_identity(self):
        executor = FakeExecutor()
        loop, _ = self.make_loop([click_reply()], mode="live", executor=executor,
                                 max_reflections=0)
        result = loop.run("click")
        self.assertEqual(result.status, "identity_failed")
        self.assertEqual(executor.calls, [])

    def test_live_fake_actuator_executes_and_resolves_element(self):
        actuator = FakeActuator()
        loop, _ = self.make_loop([click_reply(500, 500), "Action: finished()"],
                                 mode="live", actuator=actuator)
        result = loop.run("click")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.steps[0].status, "executed")
        self.assertEqual(len(actuator.calls), 1)
        call = actuator.calls[0]
        self.assertEqual(call["action"].kind, "click")
        self.assertEqual(call["point"], (640.0, 400.0))
        self.assertIsNotNone(call["element"])
        self.assertEqual(call["element"].ref, 1)

    def test_verify_failed_when_point_outside_elements(self):
        small = [Element(ref=7, source="uia", role="button", name="small",
                         bounds=(0, 0, 10, 10), enabled=True, score=1.0)]
        loop, _ = self.make_loop([click_reply(500, 500)], max_reflections=0,
                                 observer=StaticObserver(elements=small))
        result = loop.run("click the middle")
        self.assertEqual(result.status, "verify_failed")
        self.assertEqual(result.steps[0].status, "verify_failed")

    def test_right_click_is_verified(self):
        small = [Element(ref=7, source="uia", role="button", name="small",
                         bounds=(0, 0, 10, 10), enabled=True, score=1.0)]
        loop, _ = self.make_loop([
            "Action: right_single(start_box='<|box_start|>(500,500)<|box_end|>')",
        ], max_reflections=0, observer=StaticObserver(elements=small))
        result = loop.run("right-click the middle")
        self.assertEqual(result.status, "verify_failed")

    def test_dry_run_rejects_live_actuator(self):
        live = Actuator(self.receipts, mode=ActuationMode.DRIVE,
                        executor=FakeExecutor())
        with self.assertRaises(ValueError):
            NativeLoop(receipts=self.receipts, transport=ScriptedTransport([]),
                       model="ui-tars-1.5-7b", observer=StaticObserver(),
                       mode="dry-run", actuator=live)

    def test_model_error_and_observe_failed(self):
        loop, _ = self.make_loop([])
        result = loop.run("click")
        self.assertEqual(result.status, "model_error")

        def broken():
            raise RuntimeError("no screen")

        self.receipts = ReceiptLog(self.tmp / "receipts3.jsonl")
        loop2, _ = self.make_loop([click_reply()], observer=broken)
        result2 = loop2.run("click")
        self.assertEqual(result2.status, "observe_failed")

    def test_run_result_to_dict(self):
        loop, _ = self.make_loop([click_reply(), "Action: finished(content='ok')"])
        result = loop.run("click")
        payload = result.to_dict()
        self.assertEqual(payload["status"], "done")
        self.assertEqual(len(payload["steps"]), 2)
        self.assertEqual(payload["steps"][0]["action"]["name"], "click")
        self.assertIsInstance(result, RunResult)


class HistoryAndMessageTests(unittest.TestCase):
    def test_history_window_keeps_last_observations(self):
        profile = get_profile("ui-tars-1.5-7b")
        history = []
        for i in range(6):
            history.append(StepRecord(
                index=i + 1, thought=f"t{i}", action_raw=f"click(start_box='(1,1)')",
                status="dry_run", reason="dry-run", frame=PNG))
        messages = build_native_messages(
            "do the task", history, profile, current_frame=PNG,
            current_step=7, max_steps=10, max_observations=3)
        self.assertEqual(messages[0]["role"], "system")
        self.assertIn("do the task", messages[0]["content"])
        image_messages = [m for m in messages
                          if isinstance(m.get("content"), list)
                          and any(p.get("type") == "image_url" for p in m["content"])]
        # last 2 history frames + the current observation
        self.assertEqual(len(image_messages), 3)
        self.assertIn("Step 7 of 10", json.dumps(messages[-1]))

    def test_history_trim_drops_oldest_groups(self):
        profile = get_profile("ui-tars-1.5-7b")
        history = [StepRecord(index=i + 1, thought="x" * 200,
                              action_raw="click(start_box='(1,1)')",
                              status="dry_run", reason="r" * 200)
                   for i in range(5)]
        messages = build_native_messages("task", history, profile,
                                         max_history_chars=500)
        text = json.dumps(messages)
        self.assertNotIn("Step 1 observation", text)
        self.assertIn("Step 5 observation", text)

    def test_allow_tools_toggle(self):
        profile = get_profile("ui-tars-1.5-7b")
        with_tools = build_native_messages("task", [], profile, allow_tools=True)
        without = build_native_messages("task", [], profile, allow_tools=False)
        self.assertIn("run(command=", with_tools[0]["content"])
        self.assertNotIn("run(command=", without[0]["content"])

    def test_mobile_template(self):
        profile = get_profile("ui-tars-1.5-7b")
        mobile = build_native_messages("task", [], profile, allow_tools=False)
        self.assertIn("click(start_box=", mobile[0]["content"])

    def test_resolve_element_smallest_enabled(self):
        elements = [
            Element(ref=1, source="pixel", role="screen", name="screen",
                    bounds=(0, 0, 1280, 800), enabled=True, score=1.0),
            Element(ref=2, source="uia", role="button", name="ok",
                    bounds=(100, 100, 200, 50), enabled=True, score=1.0),
            Element(ref=3, source="uia", role="button", name="disabled",
                    bounds=(100, 100, 200, 50), enabled=False, score=1.0),
        ]
        self.assertEqual(resolve_element((0.15, 0.15), elements, 1280, 800).ref, 2)
        self.assertEqual(resolve_element((0.9, 0.9), elements, 1280, 800).ref, 1)
        self.assertIsNone(resolve_element(None, elements, 1280, 800))

    def test_write_trace_redacts(self):
        result = RunResult(status="done", instruction="secret task", model="m",
                           steps=[StepRecord(index=1, thought="password: hunter2",
                                             status="blocked", reason="credential")])
        path = Path(tempfile.mkdtemp()) / "trace.jsonl"
        write_trace(path, result)
        text = path.read_text()
        self.assertNotIn("hunter2", text)
        self.assertIn("[redacted credential]", text)


class _Handler(BaseHTTPRequestHandler):
    response = {"choices": [{"message": {"content": "Action: finished()"}}]}
    status = 200
    seen = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        type(self).seen.append({"path": self.path, "body": json.loads(body),
                                "auth": self.headers.get("Authorization")})
        payload = json.dumps(type(self).response).encode()
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class OpenAICompatibleTransportTests(unittest.TestCase):
    def setUp(self):
        _Handler.seen = []
        _Handler.status = 200
        _Handler.response = {"choices": [{"message": {"content": "Action: finished()"}}]}
        self.server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)
        self.base = f"http://127.0.0.1:{self.server.server_port}/v1"

    def test_complete_posts_messages_and_returns_content(self):
        transport = OpenAICompatibleTransport(self.base, model="ui-tars-1.5-7b",
                                              api_key="test-key", max_tokens=64)
        reply = transport.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(reply, "Action: finished()")
        seen = _Handler.seen[0]
        self.assertEqual(seen["path"], "/v1/chat/completions")
        self.assertEqual(seen["body"]["model"], "ui-tars-1.5-7b")
        self.assertEqual(seen["body"]["max_tokens"], 64)
        self.assertEqual(seen["auth"], "Bearer test-key")

    def test_content_parts_are_joined(self):
        _Handler.response = {"choices": [{"message": {"content": [
            {"type": "text", "text": "Action: "}, {"type": "text", "text": "finished()"}]}}]}
        transport = OpenAICompatibleTransport(self.base, model="m")
        self.assertEqual(transport.complete([]), "Action: finished()")

    def test_http_error_and_bad_json_fail_closed(self):
        _Handler.status = 500
        transport = OpenAICompatibleTransport(self.base, model="m")
        with self.assertRaises(ModelTransportError):
            transport.complete([])
        _Handler.status = 200
        _Handler.response = {"choices": []}
        with self.assertRaises(ModelTransportError):
            transport.complete([])


class ConfirmClock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class TimedConfirmTests(unittest.TestCase):
    """Policy-rendered overlay + timed confirm wired into the native loop."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.receipts_path = Path(self._tmp.name) / "receipts.jsonl"
        self.receipts = ReceiptLog(self.receipts_path)
        self.clock = ConfirmClock(1000.0)

    def make_hud(self, answer=None):
        def sleep(seconds):
            self.clock.t += 1.0
            pending = hud.current_approval()
            if pending is not None and answer in ("approve", "deny"):
                getattr(hud, answer)(pending.approval_id)
        hud = OverlayHud(receipts=self.receipts, now=self.clock, sleep=sleep)
        return hud

    def make_loop(self, replies, overlay, **kwargs):
        kwargs.setdefault("observer", StaticObserver())
        kwargs.setdefault("mode", "dry-run")
        kwargs.setdefault("confirm_timeout_s", 5.0)
        kwargs.setdefault("confirm_poll_s", 0.001)
        return NativeLoop(receipts=self.receipts, transport=ScriptedTransport(replies),
                          model="ui-tars-1.5-7b", overlay=overlay, **kwargs)

    def records(self):
        return [json.loads(line) for line in
                self.receipts_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_human_approve_inside_window_dispatches_the_confirm_action(self):
        hud = self.make_hud("approve")
        loop = self.make_loop([
            "Action: type(content='delete file')",
            "Action: finished(content='deleted')",
        ], hud)
        result = loop.run("delete the file")
        self.assertEqual(result.status, "done")
        self.assertEqual([s.status for s in result.steps], ["dry_run", "done"])
        approvals = [r for r in self.records() if r["kind"] == "overlay.approval"]
        self.assertEqual(len(approvals), 1)
        payload = approvals[0]["payload"]
        self.assertTrue(payload["granted"])
        self.assertEqual(payload["source"], "human")
        self.assertEqual(payload["step"], 1)
        self.assertEqual(len(payload["action_hash"]), 64)
        self.assertEqual(hud.state_dict()["verdict"]["verdict"], "ALLOW")
        self.assertTrue(result.receipts_verified)

    def test_no_answer_times_out_fail_closed_with_receipt_and_no_dispatch(self):
        hud = self.make_hud(None)
        actuator = FakeActuator()
        loop = self.make_loop([
            "Action: type(content='delete file')",
            "Action: finished()",
        ], hud, mode="live", actuator=actuator)
        result = loop.run("delete the file")
        self.assertEqual(result.status, "needs_approval")
        self.assertEqual(len(result.steps), 1)
        self.assertEqual(result.steps[0].status, "needs_approval")
        self.assertIn("expired", result.steps[0].reason)
        self.assertEqual(actuator.calls, [])
        records = self.records()
        self.assertEqual([r["kind"] for r in records], ["overlay.approval"])
        payload = records[0]["payload"]
        self.assertFalse(payload["granted"])
        self.assertEqual(payload["source"], "timeout")
        self.assertEqual(payload["reason"], "approval window expired")
        self.assertEqual(result.steps[0].receipt_hash, records[0]["hash"])
        self.assertEqual(hud.state_dict()["verdict"]["verdict"], "DENY")

    def test_human_deny_stops_without_dispatch(self):
        hud = self.make_hud("deny")
        actuator = FakeActuator()
        loop = self.make_loop([
            "Action: type(content='delete file')",
            "Action: finished()",
        ], hud, mode="live", actuator=actuator)
        result = loop.run("delete the file")
        self.assertEqual(result.status, "needs_approval")
        self.assertEqual(result.steps[0].reason, "denied")
        self.assertEqual(actuator.calls, [])
        records = self.records()
        self.assertEqual(records[-1]["payload"]["source"], "human")
        self.assertFalse(records[-1]["payload"]["granted"])
        self.assertEqual(hud.state_dict()["verdict"]["verdict"], "DENY")

    def test_approval_is_not_reused_for_a_later_confirm_step(self):
        granted = []
        def sleep(seconds):
            self.clock.t += 1.0
            pending = hud.current_approval()
            if pending is not None and not granted:
                granted.append(pending.approval_id)
                hud.approve(pending.approval_id)
        hud = OverlayHud(receipts=self.receipts, now=self.clock, sleep=sleep)
        loop = self.make_loop([
            "Action: type(content='delete file')",
            "Action: type(content='delete file')",
            "Action: finished()",
        ], hud)
        result = loop.run("delete twice")
        self.assertEqual(result.status, "needs_approval")
        self.assertEqual([s.status for s in result.steps], ["dry_run", "needs_approval"])
        approvals = [r for r in self.records() if r["kind"] == "overlay.approval"]
        self.assertEqual([a["payload"]["granted"] for a in approvals], [True, False])
        self.assertEqual(approvals[1]["payload"]["source"], "timeout")

    def test_tool_confirm_uses_the_timed_overlay(self):
        hud = self.make_hud("approve")
        tool_executor = FakeToolExecutor()
        loop = self.make_loop([
            "Action: run(command='send email')",
            "Action: finished()",
        ], hud, tool_executor=tool_executor)
        result = loop.run("send the email")
        self.assertEqual(result.status, "done")
        self.assertEqual([s.status for s in result.steps], ["dry_run", "done"])
        self.assertEqual(tool_executor.calls, [])
        self.assertEqual([r["kind"] for r in self.records()],
                         ["overlay.approval", "native.tool_dry_run", "native.done"])

    def test_verdicts_render_for_allow_block_and_fallback_overlay(self):
        class VerdictOnlyOverlay:
            def __init__(self):
                self.verdicts = []
            def set_verdict(self, verdict, action=""):
                self.verdicts.append((verdict, action))

        overlay = VerdictOnlyOverlay()
        loop = self.make_loop([click_reply(), "Action: finished()"], overlay)
        self.assertEqual(loop.run("click").status, "done")
        self.assertEqual(overlay.verdicts[0][0], "ALLOW")

        overlay = VerdictOnlyOverlay()
        loop = self.make_loop([
            "Action: type(content='delete file')",
            "Action: finished()",
        ], overlay)
        result = loop.run("delete the file")
        self.assertEqual(result.status, "needs_approval")
        self.assertEqual([v[0] for v in overlay.verdicts], ["REQUIRE_APPROVAL"])

        hud = self.make_hud(None)
        loop = self.make_loop([
            click_reply(),
            "Action: run(command='rm -rf /')",
        ], hud, max_reflections=0)
        result = loop.run("click then try a blocked command")
        self.assertEqual(result.status, "blocked")
        verdict = hud.state_dict()["verdict"]
        self.assertEqual(verdict["verdict"], "DENY")
        self.assertIn("rm -rf", verdict["action"])
        self.assertFalse([r for r in self.records() if r["kind"] == "overlay.approval"])

    def test_confirm_timeout_is_bounded(self):
        hud = self.make_hud(None)
        for bad in (0, -1, 601, "10"):
            with self.assertRaises(ValueError):
                self.make_loop(["Action: finished()"], hud, confirm_timeout_s=bad)


if __name__ == "__main__":
    unittest.main()
