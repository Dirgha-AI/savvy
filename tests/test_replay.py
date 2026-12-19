"""Replay tests: a compiled workflow re-runs through the gate, a fake
executor and a verifier, receipting every step on a hash chain.

No screen, no network, no model: an in-memory executor and a temporary
ReceiptLog stand in for the device.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.receipts import ReceiptLog, verify  # noqa: E402
from savvy.replay import ReplayEngine, ReplayResult, load_workflow  # noqa: E402


class FakeExecutor:
    """Records commands; optionally raises on one call to exercise fail-closed."""

    def __init__(self, result="ok", error=None, fail_on=None):
        self.calls = []
        self.result = result
        self.error = error
        self.fail_on = fail_on

    def run(self, command):
        index = len(self.calls)
        self.calls.append(command)
        if self.error is not None and (self.fail_on is None or index == self.fail_on):
            raise self.error
        return self.result


def step(kind="click", text="", target="OK"):
    return {"kind": kind, "text": text, "target": target}


def workflow(*steps, version=1):
    return {"version": version, "steps": list(steps)}


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.path = self.dir / "receipts.jsonl"
        self.receipts = ReceiptLog(self.path)

    def records(self):
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def assert_chain_ok(self, count=None):
        ok, message = verify(self.path)
        self.assertTrue(ok, message)
        if count is not None:
            self.assertEqual(len(self.records()), count)

    # -- happy path --------------------------------------------------------

    def test_happy_three_step_replay(self):
        executor = FakeExecutor()
        result = ReplayEngine(executor, self.receipts).replay(workflow(
            step("click", "", "OK"),
            step("type", "hello", "field"),
            step("key", "enter", ""),
        ))
        self.assertIsInstance(result, ReplayResult)
        self.assertTrue(result.ok)
        self.assertEqual(result.steps, 3)
        self.assertEqual(result.succeeded, 3)
        self.assertIsNone(result.failed_at)
        self.assertEqual(result.model_calls, 0)
        self.assertIsNotNone(result.receipt_hash)
        self.assertEqual(executor.calls, ["click OK", "hello", "enter"])
        payload = self.records()[0]["payload"]
        for key in ("observe", "inference", "dispatch", "step", "status",
                    "command_sha256", "verified"):
            self.assertIn(key, payload)
        self.assert_chain_ok(3)

    def test_command_falls_back_to_kind_and_target(self):
        executor = FakeExecutor()
        result = ReplayEngine(executor, self.receipts).replay(
            workflow(step("scroll", "", "down")))
        self.assertTrue(result.ok)
        self.assertEqual(executor.calls, ["scroll down"])

    def test_empty_steps_is_ok(self):
        executor = FakeExecutor()
        result = ReplayEngine(executor, self.receipts).replay(workflow())
        self.assertTrue(result.ok)
        self.assertEqual(result.steps, 0)
        self.assertEqual(result.succeeded, 0)
        self.assertIsNone(result.failed_at)
        self.assertIsNone(result.receipt_hash)
        self.assertEqual(result.model_calls, 0)
        self.assertEqual(executor.calls, [])
        self.assertEqual(self.records(), [])

    # -- failures stop the run --------------------------------------------

    def test_blocked_step_stops_and_is_receipted(self):
        executor = FakeExecutor()
        result = ReplayEngine(executor, self.receipts).replay(workflow(
            step("click", "", "OK"),
            step("script", "sudo rm -rf /", ""),
            step("click", "", "OK"),
        ))
        self.assertFalse(result.ok)
        self.assertEqual(result.failed_at, 1)
        self.assertEqual(result.succeeded, 1)
        self.assertIn("hard rule", result.detail)
        self.assertEqual(executor.calls, ["click OK"])
        payload = self.records()[-1]["payload"]
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["step"], 1)
        self.assert_chain_ok(2)

    def test_verifier_rejection_stops_at_the_right_index(self):
        executor = FakeExecutor()

        def verifier(step_data, result_text):
            return step_data.get("target") != "bad"

        result = ReplayEngine(executor, self.receipts, verifier=verifier).replay(
            workflow(
                step("click", "", "OK"),
                step("click", "", "bad"),
                step("click", "", "OK"),
            ))
        self.assertFalse(result.ok)
        self.assertEqual(result.failed_at, 1)
        self.assertEqual(result.succeeded, 1)
        self.assertEqual(len(executor.calls), 2)  # the rejected step did run
        self.assertIn("verification failed at step 1", result.detail)
        self.assertEqual(self.records()[-1]["payload"]["status"], "verify_failed")
        self.assert_chain_ok(2)

    def test_executor_exception_is_receipted_not_raised(self):
        executor = FakeExecutor(error=RuntimeError("boom"), fail_on=1)
        result = ReplayEngine(executor, self.receipts).replay(
            workflow(step("click"), step("click"), step("click")))
        self.assertFalse(result.ok)
        self.assertEqual(result.failed_at, 1)
        self.assertEqual(result.succeeded, 1)
        self.assertIn("boom", result.detail)
        self.assertEqual(len(executor.calls), 2)
        payload = self.records()[-1]["payload"]
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["reason"], "executor error")
        self.assert_chain_ok(2)

    # -- validation and caps ----------------------------------------------

    def test_bad_version_or_shape_raises_value_error(self):
        engine = ReplayEngine(FakeExecutor(), self.receipts)
        bad = [
            {"version": 2, "steps": []},
            {"steps": []},
            {"version": 1, "steps": "nope"},
            {"version": 1, "steps": [42]},
            {"version": 1, "steps": [{"text": "no kind"}]},
            {"version": 1, "steps": [{"kind": 3}]},
            {"version": 1, "steps": [{"kind": "click", "text": 5}]},
            [],
        ]
        for workflow_data in bad:
            with self.subTest(workflow=workflow_data):
                with self.assertRaises(ValueError):
                    engine.replay(workflow_data)
        self.assertEqual(self.records(), [])

    def test_max_steps_caps_the_run(self):
        executor = FakeExecutor()
        engine = ReplayEngine(executor, self.receipts, max_steps=2)
        result = engine.replay(workflow(*[step("click", "", f"t{i}") for i in range(5)]))
        self.assertTrue(result.ok)
        self.assertEqual(result.steps, 2)
        self.assertEqual(result.succeeded, 2)
        self.assertEqual(executor.calls, ["click t0", "click t1"])
        self.assert_chain_ok(2)

    # -- invariants --------------------------------------------------------

    def test_model_calls_is_always_zero(self):
        engine = ReplayEngine(FakeExecutor(), self.receipts)
        results = [
            engine.replay(workflow(step("click"))),
            engine.replay(workflow(step("script", "sudo shutdown now", ""))),
            engine.replay(workflow()),
        ]
        for result in results:
            self.assertEqual(result.model_calls, 0)

    def test_sequence_numbers_grow_and_chain_verifies_across_runs(self):
        engine = ReplayEngine(FakeExecutor(), self.receipts)
        engine.replay(workflow(step("click"), step("click"), step("click")))
        engine.replay(workflow(step("click"), step("click")))
        records = self.records()
        self.assertEqual([r["seq"] for r in records], [0, 1, 2, 3, 4])
        self.assert_chain_ok(5)

    def test_receipts_never_carry_raw_command_text(self):
        engine = ReplayEngine(FakeExecutor(), self.receipts)
        engine.replay(workflow(step("type", "hunter2 secret plan", "field")))
        self.assertNotIn("hunter2", self.path.read_text(encoding="utf-8"))
        self.assert_chain_ok(1)

    # -- file loading ------------------------------------------------------

    def test_replay_file_loads_json(self):
        executor = FakeExecutor()
        path = self.dir / "workflow.json"
        path.write_text(json.dumps(workflow(step("click", "", "OK"))), encoding="utf-8")
        loaded = load_workflow(path)
        self.assertEqual(loaded["version"], 1)
        result = ReplayEngine(executor, self.receipts).replay_file(path)
        self.assertTrue(result.ok)
        self.assertEqual(executor.calls, ["click OK"])

    def test_load_workflow_rejects_invalid_json(self):
        path = self.dir / "broken.json"
        path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            load_workflow(path)


if __name__ == "__main__":
    unittest.main()
