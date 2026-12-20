"""Replay tests: a compiled workflow re-runs through the gate, a fake
executor and a verifier, receipting every step on a hash chain.

No screen, no network, no model: an in-memory executor and a temporary
ReceiptLog stand in for the device.
"""
import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.clock import ClockError, FakeClock, SeededRng  # noqa: E402
from savvy.jcs import canonical_jcs  # noqa: E402
from savvy.receipt_v1 import Ed25519Signer, ReceiptLogV1, verify_v1  # noqa: E402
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


class ReplayDeterminismTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.path = self.dir / "receipts.jsonl"
        self.receipts = ReceiptLog(self.path)

    def records(self):
        if not self.path.exists():
            return []
        return [json.loads(line) for line in
                self.path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_confirm_blocked_unless_step_approved(self):
        executor = FakeExecutor()
        result = ReplayEngine(executor, self.receipts).replay(workflow(
            step("click", "delete file", "element"),
        ))
        self.assertFalse(result.ok)
        self.assertEqual(result.failed_at, 0)
        self.assertEqual(executor.calls, [])
        payload = self.records()[-1]["payload"]
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["reason"], "confirmation required")
        self.assertIn("confirmation required", result.detail)

        executor2 = FakeExecutor()
        result2 = ReplayEngine(executor2, self.receipts).replay(workflow(
            {"kind": "click", "text": "delete file", "target": "element", "approved": True},
        ))
        self.assertTrue(result2.ok)
        self.assertEqual(executor2.calls, ["delete file"])

    def test_clock_fields_are_integers_from_injected_clock(self):
        clock = FakeClock([0, 10, 20, 35])
        engine = ReplayEngine(FakeExecutor(), self.receipts, clock=clock,
                              rng=SeededRng(1), trace_id="clock-trace")
        result = engine.replay(workflow(step("click"), step("click")))
        self.assertTrue(result.ok)
        self.assertEqual(result.clock_ms, 35)
        payloads = [r["payload"] for r in self.records()]
        self.assertEqual([p["dispatch_ms"] for p in payloads], [10, 15])
        self.assertEqual([p["clock_ms"] for p in payloads], [10, 35])
        for payload in payloads:
            self.assertIsInstance(payload["dispatch_ms"], int)
            self.assertIsInstance(payload["clock_ms"], int)
            self.assertEqual(payload["trace_id"], "clock-trace")
            self.assertIn("identity_ok", payload)
            self.assertIn("readback_ok", payload)
            self.assertIsNotNone(payload["workflow_sha256"])

    def test_default_trace_id_is_workflow_jcs_hash_prefix(self):
        wf = workflow(step("click"), step("type", "hello", "field"))
        expected_id = hashlib.sha256(canonical_jcs(wf)).hexdigest()[:16]
        result = ReplayEngine(FakeExecutor(), self.receipts).replay(wf)
        self.assertEqual(result.trace_id, expected_id)
        self.assertEqual(result.rng_draws, 0)
        self.assertEqual(self.records()[0]["payload"]["trace_id"], expected_id)
        self.assertEqual(self.records()[0]["payload"]["workflow_sha256"],
                         hashlib.sha256(canonical_jcs(wf)).hexdigest())

    def test_explicit_and_seeded_rng_trace_ids(self):
        wf = workflow(step("click"))
        explicit = ReplayEngine(FakeExecutor(), self.receipts,
                                rng=SeededRng(0), trace_id="fixed-id").replay(wf)
        self.assertEqual(explicit.trace_id, "fixed-id")
        self.assertEqual(explicit.rng_draws, 0)
        rng_a = ReplayEngine(FakeExecutor(), self.receipts, rng=SeededRng(7)).replay(wf)
        rng_b = ReplayEngine(FakeExecutor(), self.receipts, rng=SeededRng(8)).replay(wf)
        self.assertEqual(rng_a.rng_draws, 1)
        self.assertEqual(rng_b.rng_draws, 1)
        self.assertNotEqual(rng_a.trace_id, rng_b.trace_id)
        self.assertEqual(rng_a.steps, rng_b.steps)
        with self.assertRaises(ValueError):
            ReplayEngine(FakeExecutor(), self.receipts, trace_id="")

    def test_receipt_sha_and_hashes_and_to_dict(self):
        result = ReplayEngine(FakeExecutor(), self.receipts).replay(
            workflow(step("click"), step("click")))
        records = self.records()
        self.assertEqual(result.receipt_hashes, [r["hash"] for r in records])
        self.assertEqual(result.receipt_sha256,
                         hashlib.sha256(self.path.read_bytes()).hexdigest())
        as_dict = result.to_dict()
        self.assertEqual(as_dict["receipt_hashes"], result.receipt_hashes)
        self.assertEqual(as_dict["trace_id"], result.trace_id)
        self.assertEqual(canonical_jcs(as_dict), canonical_jcs(result.to_dict()))
        self.assertEqual(json.loads(result.canonical_json()), as_dict)
        self.assertEqual(as_dict["model_calls"], 0)

    def test_same_inputs_twice_produce_byte_identical_logs(self):
        counter = iter(range(2))

        def run_once():
            path = self.dir / f"run-{next(counter)}.jsonl"
            log = ReceiptLog(path)
            engine = ReplayEngine(
                FakeExecutor(), log, clock=FakeClock([0, 10, 20, 30]),
                rng=SeededRng(99), trace_id="repeat")
            result = engine.replay(workflow(step("click"), step("type", "hi", "f")))
            return path.read_bytes(), result.to_dict()

        first_bytes, first_result = run_once()
        second_bytes, second_result = run_once()
        self.assertEqual(first_bytes, second_bytes)
        self.assertEqual(first_result, second_result)

    def test_clock_regression_fails_closed(self):
        class BackwardsClock:
            def __init__(self):
                self.values = iter([10, 5])

            def now_ms(self):
                return next(self.values)

            def monotonic_ns(self):
                return 0

        engine = ReplayEngine(FakeExecutor(), self.receipts, clock=BackwardsClock())
        with self.assertRaises(ClockError):
            engine.replay(workflow(step("click")))
        self.assertEqual(self.records(), [])

    def test_replay_uses_no_ambient_time_or_randomness(self):
        saved = (time.time, time.time_ns, time.perf_counter, time.monotonic_ns, os.urandom)

        def boom(*args, **kwargs):
            raise AssertionError("ambient time/randomness used")

        time.time = time.time_ns = time.perf_counter = time.monotonic_ns = boom
        os.urandom = boom
        try:
            engine = ReplayEngine(FakeExecutor(), self.receipts,
                                  clock=FakeClock(0), rng=SeededRng(3))
            result = engine.replay(workflow(step("click"), step("type", "hi", "f")))
        finally:
            time.time, time.time_ns, time.perf_counter, time.monotonic_ns, os.urandom = saved
        self.assertTrue(result.ok)
        self.assertEqual(result.steps, 2)

    def test_deep_oversized_and_bad_workflows_write_zero_receipts(self):
        deep = {"version": 1, "steps": [{"kind": "click"}]}
        node = deep
        for _ in range(20):
            node["nested"] = {}
            node = node["nested"]
        huge = workflow(*[step("click", "", "x" * 5000) for _ in range(300)])
        engine = ReplayEngine(FakeExecutor(), self.receipts)
        for bad in (deep, huge, workflow({"kind": "click", "approved": "yes"})):
            with self.subTest(bad=str(bad)[:40]):
                with self.assertRaises(ValueError):
                    engine.replay(bad)
        self.assertEqual(self.records(), [])

    def test_compile_workflow_preserves_only_explicit_approval_and_flags(self):
        from savvy.receipts import compile_workflow
        workflow_data = compile_workflow([
            {"kind": "click", "text": "delete file", "target": "element",
             "executed": True, "verified": True, "approved": True,
             "identity_ok": True, "readback_ok": False},
            {"kind": "click", "text": "delete file", "target": "element",
             "executed": True, "verified": True},
            {"kind": "click", "text": "delete file", "target": "element",
             "executed": True, "verified": True, "approved": "yes"},
        ])
        self.assertEqual(len(workflow_data["steps"]), 3)
        self.assertIs(workflow_data["steps"][0]["approved"], True)
        self.assertIs(workflow_data["steps"][0]["identity_ok"], True)
        self.assertIs(workflow_data["steps"][0]["readback_ok"], False)
        self.assertNotIn("approved", workflow_data["steps"][1])
        self.assertNotIn("approved", workflow_data["steps"][2])

    def test_s4_gate_arguments_fail_closed_until_wired(self):
        with self.assertRaises(ValueError):
            ReplayEngine(FakeExecutor(), self.receipts, identity_gate=object())
        with self.assertRaises(ValueError):
            ReplayEngine(FakeExecutor(), self.receipts, readback=object())

    def test_replay_chain_verifies_with_signed_receipt_v1(self):
        seed = bytes.fromhex(
            "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
        )
        signer = Ed25519Signer(seed)
        path = self.dir / "v1.jsonl"
        log = ReceiptLogV1(path, signer)
        engine = ReplayEngine(FakeExecutor(), log, clock=FakeClock([0, 10, 20, 30]),
                              rng=SeededRng(5), trace_id="signed-replay")
        result = engine.replay(workflow(step("click"), step("type", "hello", "field")))
        self.assertTrue(result.ok)
        ok, errors = verify_v1(path, signer.public_key)
        self.assertTrue(ok, errors)
        records = [json.loads(line) for line in
                   path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual([r["v"] for r in records], [1, 1])
        self.assertEqual([r["seq"] for r in records], [0, 1])
        self.assertNotIn("hello", path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
