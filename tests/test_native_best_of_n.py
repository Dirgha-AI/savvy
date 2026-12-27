"""Tests for Best-of-N inference-time scaling in the native loop (CU-62)."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy import native_cli  # noqa: E402
from savvy.native_loop import (  # noqa: E402
    ModelTransportError,
    NativeLoop,
    ScriptedTransport,
    StaticObserver,
)
from savvy.receipts import ReceiptLog  # noqa: E402


def click_reply(x=500, y=500, thought="click it"):
    return (f"Thought: {thought}\n"
            f"Action: click(start_box='<|box_start|>({x},{y})<|box_end|>')")


def run_cli(func, argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = func(argv)
    return code, out.getvalue(), err.getvalue()


class FlakyTransport:
    """Raises on the first call of each group, then delegates to replies."""

    def __init__(self, replies, fail_every=2):
        self.replies = list(replies)
        self.fail_every = fail_every
        self.calls = 0

    def complete(self, messages):
        self.calls += 1
        if self.fail_every and (self.calls - 1) % self.fail_every == 0:
            raise ModelTransportError("flaky")
        if not self.replies:
            raise ModelTransportError("exhausted")
        return self.replies.pop(0)


class BestOfNTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.receipts = ReceiptLog(self.tmp / "receipts.jsonl")

    def make_loop(self, transport, **kwargs):
        kwargs.setdefault("observer", StaticObserver())
        kwargs.setdefault("mode", "dry-run")
        return NativeLoop(receipts=self.receipts, transport=transport,
                          model="ui-tars-1.5-7b", **kwargs)

    def test_best_of_n_must_be_positive(self):
        with self.assertRaises(ValueError):
            self.make_loop(ScriptedTransport([]), best_of_n=0)

    def test_default_calls_transport_once_per_step(self):
        transport = ScriptedTransport([click_reply(), "Action: finished()"])
        loop = self.make_loop(transport)
        result = loop.run("Click and finish")
        self.assertEqual(result.status, "done")
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual([s.samples for s in result.steps], [1, 1])
        self.assertEqual([s.chosen for s in result.steps], [0, 0])

    def test_selects_valid_allow_over_invalid_and_blocked(self):
        transport = ScriptedTransport([
            "Thought: no action here",
            click_reply(177, 549, "click the search box"),
            "Action: run(command='sudo rm -rf /')",
            "Action: finished(content='ok')",
            "Action: finished(content='ok')",
            "Action: finished(content='ok')",
        ])
        loop = self.make_loop(transport, best_of_n=3)
        result = loop.run("Search for the quarterly report")
        self.assertEqual(result.status, "done")
        self.assertEqual(len(transport.calls), 6)
        first = result.steps[0]
        self.assertEqual(first.samples, 3)
        self.assertEqual(first.chosen, 1)
        self.assertEqual(first.action.name, "click")
        self.assertEqual(first.action.point, (0.177, 0.549))
        self.assertEqual(result.steps[1].chosen, 0)
        self.assertEqual(result.steps[1].action.name, "done")

    def test_all_invalid_samples_parse_failed(self):
        transport = ScriptedTransport(["Thought: nothing", "Thought: still nothing"])
        loop = self.make_loop(transport, best_of_n=2, max_reflections=0)
        result = loop.run("Do something")
        self.assertEqual(result.status, "parse_failed")
        self.assertEqual(result.steps[0].samples, 2)
        self.assertEqual(len(transport.calls), 2)

    def test_partial_transport_failure_uses_successful_sample(self):
        transport = FlakyTransport([click_reply(), "Action: finished()"], fail_every=2)
        loop = self.make_loop(transport, best_of_n=2)
        result = loop.run("Click and finish")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.steps[0].chosen, 1)
        self.assertEqual(result.steps[0].samples, 1)
        self.assertEqual(result.steps[0].action.name, "click")
        self.assertEqual(transport.calls, 4)

    def test_negative_scorer_cannot_outrank_gate(self):
        def scorer(native, obs):
            return 10.0 if native.name == "script" else -10.0

        transport = ScriptedTransport([
            click_reply(),
            "Action: run(command='sudo rm -rf /')",
            "Action: finished()",
            "Action: finished()",
        ])
        loop = self.make_loop(transport, best_of_n=2, sample_scorer=scorer)
        result = loop.run("Click and finish")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.steps[0].chosen, 0)
        self.assertEqual(result.steps[0].action.name, "click")

    def test_all_samples_failing_is_model_error(self):
        transport = FlakyTransport([], fail_every=1)
        loop = self.make_loop(transport, best_of_n=2)
        result = loop.run("Do something")
        self.assertEqual(result.status, "model_error")
        self.assertIn("all 2 samples failed", result.reason)
        self.assertEqual(transport.calls, 2)

    def test_tie_prefers_first_sample(self):
        transport = ScriptedTransport([
            click_reply(), "Action: finished(content='early')",
            "Action: finished(content='ok')", "Action: finished(content='ok')",
        ])
        loop = self.make_loop(transport, best_of_n=2)
        result = loop.run("Click and finish")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.steps[0].chosen, 0)
        self.assertEqual(result.steps[0].action.name, "click")

    def test_custom_sample_scorer_selects_done(self):
        def scorer(native, obs):
            return 5.0 if native.name == "done" else 0.0

        transport = ScriptedTransport([click_reply(), "Action: finished(content='ok')"])
        loop = self.make_loop(transport, best_of_n=2, sample_scorer=scorer)
        result = loop.run("Finish now")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.steps[0].chosen, 1)
        self.assertEqual(result.steps[0].action.name, "done")
        self.assertEqual(len(transport.calls), 2)

    def test_scorer_exception_falls_back_to_gate_score(self):
        def bad_scorer(native, obs):
            raise RuntimeError("scorer down")

        transport = ScriptedTransport([
            "Thought: invalid", click_reply(), "Action: finished()"])
        loop = self.make_loop(transport, best_of_n=2, sample_scorer=bad_scorer)
        result = loop.run("Click and finish")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.steps[0].chosen, 1)

    def test_events_report_samples_and_chosen(self):
        events = []
        transport = ScriptedTransport([
            "Thought: invalid", click_reply(), "Action: finished()"])
        loop = self.make_loop(transport, best_of_n=2, on_event=events.append)
        loop.run("Click and finish")
        replies = [e for e in events if e["type"] == "model_reply" and e["step"] == 1]
        self.assertEqual(len(replies), 2)
        self.assertEqual([e["chosen"] for e in replies], [False, True])
        actions = [e for e in events if e["type"] == "action"]
        self.assertEqual((actions[0]["samples"], actions[0]["chosen"]), (2, 1))

    def test_step_dict_includes_samples_and_chosen(self):
        transport = ScriptedTransport([click_reply(), "Action: finished()"])
        loop = self.make_loop(transport, best_of_n=2)
        result = loop.run("Click and finish")
        payload = result.to_dict()
        self.assertEqual(payload["steps"][0]["samples"], 2)
        self.assertEqual(payload["steps"][0]["chosen"], 0)


class BestOfNCliTests(unittest.TestCase):
    def test_cli_best_of_n(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            script = tmp_path / "script.jsonl"
            script.write_text("\n".join(json.dumps(r) for r in [
                "Thought: invalid", click_reply(),
                "Action: finished()", "Action: finished()"]) + "\n")
            code, out, _err = run_cli(native_cli.cmd_run, [
                "--instruction", "Search", "--script", str(script),
                "--best-of-n", "2", "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(payload["status"], "done")
            self.assertEqual(payload["steps"][0]["samples"], 2)
            self.assertEqual(payload["steps"][0]["chosen"], 1)

    def test_cli_rejects_zero_best_of_n(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "script.jsonl"
            script.write_text(json.dumps("Action: finished()") + "\n")
            code, _out, err = run_cli(native_cli.cmd_run, [
                "--instruction", "Search", "--script", str(script),
                "--best-of-n", "0"])
            self.assertEqual(code, 2)
            self.assertIn("--best-of-n", err)


if __name__ == "__main__":
    unittest.main()
