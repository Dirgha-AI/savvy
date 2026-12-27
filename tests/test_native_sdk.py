"""Tests for SDK parity: status enum, event stream, abort, timing, OperatorAdapter (CU-61)."""
import base64
import contextlib
import io
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy import native_cli  # noqa: E402
from savvy.actuator import ActOutcome  # noqa: E402
from savvy.gate import Action  # noqa: E402
from savvy.native_loop import (  # noqa: E402
    ModelTransportError,
    NativeLoop,
    OperatorAdapter,
    RunResult,
    RunStatus,
    ScriptedTransport,
    StaticObserver,
    StepRecord,
    sdk_status,
)
from savvy.receipts import ReceiptLog  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def click_reply(x=500, y=500, thought="click it"):
    return (f"Thought: {thought}\n"
            f"Action: click(start_box='<|box_start|>({x},{y})<|box_end|>')")


def run_cli(func, argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = func(argv)
    return code, out.getvalue(), err.getvalue()


class FakeActuator:
    def __init__(self, status="executed"):
        self.calls = []
        self.status = status

    def act(self, action, element, point, width=1080, height=2400, approved=False, **kwargs):
        self.calls.append({"action": action, "element": element, "point": point})
        return ActOutcome(status=self.status, action=action,
                          command=f"{action.kind} {action.target}".strip(),
                          receipt_hash="f" * 64, reason="dispatched")


class AbortAfterReplyTransport(ScriptedTransport):
    def __init__(self, replies, loop_ref):
        super().__init__(replies)
        self.loop_ref = loop_ref

    def complete(self, messages):
        reply = super().complete(messages)
        if self.loop_ref[0] is not None:
            self.loop_ref[0].abort()
        return reply


class FailingTransport:
    def __init__(self):
        self.calls = 0

    def complete(self, messages):
        self.calls += 1
        raise ModelTransportError("boom")


class FakeOperator:
    def __init__(self):
        self.executed = []
        self.screenshots = 0

    def screenshot(self):
        self.screenshots += 1
        return {"base64": base64.b64encode(PNG).decode("ascii"),
                "width": 640, "height": 480, "scaleFactor": 1}

    def execute(self, params):
        self.executed.append(params)
        return "ok"


class SdkStatusTests(unittest.TestCase):
    def test_status_mapping(self):
        cases = {
            "done": RunStatus.END,
            "step_budget_exhausted": RunStatus.MAX_LOOP,
            "cancelled": RunStatus.CANCELLED,
            "needs_approval": RunStatus.NEEDS_APPROVAL,
            "user_input_required": RunStatus.USER_INPUT_REQUIRED,
            "blocked": RunStatus.BLOCKED,
            "model_error": RunStatus.ERROR,
            "observe_failed": RunStatus.ERROR,
            "parse_failed": RunStatus.ERROR,
            "verify_failed": RunStatus.ERROR,
            "identity_failed": RunStatus.ERROR,
            "readback_failed": RunStatus.ERROR,
            "something_unknown": RunStatus.ERROR,
        }
        for status, expected in cases.items():
            with self.subTest(status=status):
                self.assertIs(sdk_status(status), expected)

    def test_status_enum_values(self):
        self.assertEqual(RunStatus.INIT.value, "INIT")
        self.assertEqual(RunStatus.RUNNING.value, "RUNNING")
        self.assertEqual(RunStatus.END.value, "END")
        self.assertEqual(RunStatus.MAX_LOOP.value, "MAX_LOOP")

    def test_result_and_step_dicts_include_sdk_fields(self):
        result = RunResult(status="done", instruction="x", model="ui-tars-1.5-7b",
                           elapsed_ms=12.5)
        self.assertIs(result.sdk_status, RunStatus.END)
        payload = result.to_dict()
        self.assertEqual(payload["sdk_status"], "END")
        self.assertEqual(payload["elapsed_ms"], 12.5)
        step = StepRecord(index=1, status="dry_run", elapsed_ms=3.25)
        self.assertEqual(step.to_dict()["elapsed_ms"], 3.25)


class EventStreamTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.receipts = ReceiptLog(self.tmp / "receipts.jsonl")

    def test_event_sequence_and_file(self):
        events = []
        events_path = self.tmp / "events.jsonl"
        loop = NativeLoop(
            receipts=self.receipts,
            transport=ScriptedTransport([click_reply(), "Action: finished(content='ok')"]),
            observer=StaticObserver(), mode="dry-run",
            on_event=events.append, events_path=events_path)
        result = loop.run("Search for the quarterly report")
        self.assertEqual(result.status, "done")
        types = [event["type"] for event in events]
        self.assertEqual(types[0], "run_started")
        self.assertEqual(types[-1], "run_finished")
        self.assertIn("step_started", types)
        self.assertIn("observation", types)
        self.assertIn("model_reply", types)
        self.assertIn("action", types)
        self.assertEqual(types.count("step_started"), 2)
        self.assertEqual(types.count("action"), 2)
        finished = events[-1]
        self.assertEqual(finished["sdk_status"], "END")
        self.assertEqual(finished["steps"], 2)
        self.assertEqual(finished["receipts"], result.receipts)
        self.assertGreaterEqual(finished["elapsed_ms"], 0.0)
        lines = [json.loads(line) for line in events_path.read_text().splitlines()]
        self.assertEqual(len(lines), len(events))
        self.assertEqual(lines[0]["type"], "run_started")
        self.assertEqual(lines[-1]["type"], "run_finished")
        self.assertEqual(loop.events, events)

    def test_events_redact_credentials(self):
        events = []
        loop = NativeLoop(
            receipts=self.receipts,
            transport=ScriptedTransport([
                "Thought: type the password\nAction: type(content='password: hunter2')",
                "Action: finished()"]),
            observer=StaticObserver(), mode="dry-run", on_event=events.append)
        loop.run("Log in")
        blob = json.dumps(events)
        self.assertNotIn("hunter2", blob)
        self.assertIn("[redacted credential]", blob)

    def test_model_error_emits_error_event_and_calls_on_error(self):
        events, errors = [], []
        loop = NativeLoop(
            receipts=self.receipts, transport=FailingTransport(),
            observer=StaticObserver(), mode="dry-run",
            on_event=events.append, on_error=errors.append)
        result = loop.run("Do something")
        self.assertEqual(result.status, "model_error")
        self.assertIs(result.sdk_status, RunStatus.ERROR)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["type"], "error")
        self.assertEqual(errors[0]["error"], "model_error")
        self.assertIn("ModelTransportError", errors[0]["message"])
        self.assertEqual(events[-1]["type"], "run_finished")
        self.assertEqual(events[-1]["sdk_status"], "ERROR")

    def test_callback_exception_does_not_break_run(self):
        def bad_callback(event):
            raise RuntimeError("ui crashed")

        loop = NativeLoop(
            receipts=self.receipts,
            transport=ScriptedTransport(["Action: finished()"]),
            observer=StaticObserver(), mode="dry-run", on_event=bad_callback)
        result = loop.run("Finish")
        self.assertEqual(result.status, "done")
        callback_errors = [e for e in loop.events if e["type"] == "callback_error"]
        self.assertTrue(callback_errors)
        self.assertEqual(callback_errors[0]["callback"], "on_event")
        self.assertEqual(callback_errors[0]["error"], "RuntimeError")

    def test_step_timing_recorded(self):
        loop = NativeLoop(
            receipts=self.receipts,
            transport=ScriptedTransport([click_reply(), "Action: finished()"]),
            observer=StaticObserver(), mode="dry-run")
        result = loop.run("Click and finish")
        self.assertGreaterEqual(result.elapsed_ms, 0.0)
        for step in result.steps:
            self.assertIsInstance(step.elapsed_ms, float)
            self.assertGreaterEqual(step.elapsed_ms, 0.0)
        self.assertIn("elapsed_ms", result.to_dict()["steps"][0])


class AbortTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.receipts = ReceiptLog(self.tmp / "receipts.jsonl")

    def test_abort_before_run_cancels_without_model_call(self):
        transport = ScriptedTransport([click_reply(), "Action: finished()"])
        loop = NativeLoop(receipts=self.receipts, transport=transport,
                          observer=StaticObserver(), mode="dry-run")
        loop.abort()
        result = loop.run("Do something")
        self.assertEqual(result.status, "cancelled")
        self.assertIs(result.sdk_status, RunStatus.CANCELLED)
        self.assertEqual(result.steps, [])
        self.assertEqual(transport.calls, [])
        loop.reset_abort()
        result = loop.run("Do something")
        self.assertEqual(result.status, "done")

    def test_abort_during_model_call_stops_before_dispatch(self):
        ref = [None]
        transport = AbortAfterReplyTransport([click_reply(), "Action: finished()"], ref)
        actuator = FakeActuator()
        loop = NativeLoop(receipts=self.receipts, transport=transport,
                          observer=StaticObserver(), mode="dry-run", actuator=actuator)
        ref[0] = loop
        result = loop.run("Click it")
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(len(result.steps), 1)
        self.assertEqual(result.steps[0].status, "cancelled")
        self.assertEqual(actuator.calls, [])
        self.assertEqual(len(transport.calls), 1)

    def test_external_cancel_event(self):
        cancel = threading.Event()
        cancel.set()
        loop = NativeLoop(receipts=self.receipts,
                          transport=ScriptedTransport(["Action: finished()"]),
                          observer=StaticObserver(), mode="dry-run",
                          cancel_event=cancel)
        result = loop.run("Do something")
        self.assertEqual(result.status, "cancelled")


class OperatorAdapterTests(unittest.TestCase):
    def test_observe_decodes_frame_and_size(self):
        operator = FakeOperator()
        adapter = OperatorAdapter(operator)
        obs = adapter.observe()
        self.assertEqual(obs.frame, PNG)
        self.assertEqual((obs.width, obs.height), (640, 480))
        self.assertEqual(len(obs.frame_sha256), 64)
        self.assertEqual(operator.screenshots, 1)

    def test_observe_falls_back_to_adapter_size(self):
        class NoSizeOperator:
            def screenshot(self):
                return {"base64": base64.b64encode(PNG).decode("ascii")}

            def execute(self, params):
                return "ok"

        obs = OperatorAdapter(NoSizeOperator(), width=1024, height=768).observe()
        self.assertEqual((obs.width, obs.height), (1024, 768))

    def test_execute_bridges_action(self):
        operator = FakeOperator()
        adapter = OperatorAdapter(operator)
        out = adapter(Action(kind="click", text="", target="10,20"))
        self.assertEqual(out, "ok")
        self.assertEqual(operator.executed[0]["action_type"], "click")
        self.assertEqual(operator.executed[0]["action_inputs"]["target"], "10,20")

    def test_adapter_wires_live_loop_and_still_fails_closed_on_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipts = ReceiptLog(Path(tmp) / "receipts.jsonl")
            operator = FakeOperator()
            adapter = OperatorAdapter(operator)
            loop = NativeLoop(
                receipts=receipts,
                transport=ScriptedTransport([click_reply(), "Action: finished()"]),
                observer=adapter, executor=adapter, mode="live", max_reflections=0)
            result = loop.run("Click it")
            self.assertEqual(result.status, "identity_failed")
            self.assertEqual(operator.screenshots, 1)
            self.assertEqual(operator.executed, [])


class RunEventsCliTests(unittest.TestCase):
    def test_run_writes_events_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            script = tmp_path / "script.jsonl"
            script.write_text("\n".join(json.dumps(r) for r in [
                click_reply(), "Action: finished(content='ok')"]) + "\n")
            events_path = tmp_path / "events.jsonl"
            code, out, _err = run_cli(native_cli.cmd_run, [
                "--instruction", "Search", "--script", str(script),
                "--events", str(events_path), "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(payload["sdk_status"], "END")
            self.assertIn("elapsed_ms", payload)
            lines = [json.loads(line) for line in events_path.read_text().splitlines()]
            self.assertEqual(lines[0]["type"], "run_started")
            self.assertEqual(lines[-1]["type"], "run_finished")
            self.assertEqual(lines[-1]["sdk_status"], "END")


if __name__ == "__main__":
    unittest.main()
