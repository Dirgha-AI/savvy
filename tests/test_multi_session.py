"""Multi-target parallel session tests: isolation, admission, budget, receipts.

No screen, network, device or model: the runner, clock and receipt sink are
injected fakes, so every assertion is deterministic.
"""
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.multi_session import (  # noqa: E402
    BLOCKED,
    DONE,
    FAILED,
    REFUSED,
    AdmissionExceeded,
    Budget,
    BudgetExceeded,
    DuplicateTarget,
    InvalidTarget,
    MultiSessionSupervisor,
    SupervisorHalted,
    Target,
    TargetBusy,
    UnknownTarget,
)
from savvy.receipts import ReceiptLog, verify  # noqa: E402


class FakeClock:
    """Monotonic clock the test advances explicitly (seconds)."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def browser():
    return Target("browser", "browser", "Chrome")


def desktop():
    return Target("desktop", "desktop", "Files")


def phone():
    return Target("phone", "phone", "Handset")


class RecordingRunner:
    def __init__(self, steps=1, fail=(), slow=None):
        self.calls = []
        self.steps = steps
        self.fail = set(fail)
        self.slow = slow or {}

    def __call__(self, target, instruction, budget):
        self.calls.append((target.id, instruction))
        for _ in range(self.steps):
            budget.tick()
        if target.id in self.fail:
            raise RuntimeError("device lost")
        gate = self.slow.get(target.id)
        if gate is not None:
            gate.wait(timeout=5.0)


class OwnershipTests(unittest.TestCase):
    def test_registration_refuses_duplicates_and_bad_kinds(self):
        sup = MultiSessionSupervisor([browser()], RecordingRunner())
        with self.assertRaises(DuplicateTarget):
            sup.register(browser())
        with self.assertRaises(InvalidTarget):
            Target("tablet", "tablet")
        with self.assertRaises(InvalidTarget):
            Target("", "browser")
        with self.assertRaises(InvalidTarget):
            Target("a\nb", "browser")

    def test_target_limit_refused(self):
        sup = MultiSessionSupervisor([browser()], RecordingRunner(), max_targets=1)
        with self.assertRaises(InvalidTarget):
            sup.register(desktop())
        self.assertEqual([t.id for t in sup.targets()], ["browser"])

    def test_constructor_rejects_zero_concurrency(self):
        with self.assertRaises(ValueError):
            MultiSessionSupervisor([browser()], RecordingRunner(), concurrency=0)
        with self.assertRaises(ValueError):
            Budget(max_steps=0)


class HappyPathTests(unittest.TestCase):
    def test_plan_runs_every_target_and_orders_outcomes(self):
        runner = RecordingRunner(steps=2)
        sup = MultiSessionSupervisor([phone(), browser(), desktop()], runner,
                                     concurrency=3)
        out = sup.run_all({"phone": "read code", "browser": "open dashboard"})
        self.assertEqual([o.target_id for o in out], ["browser", "phone"])
        self.assertTrue(all(o.status == DONE for o in out))
        self.assertEqual([o.steps for o in out], [2, 2])
        self.assertEqual(len(runner.calls), 2)

    def test_targets_actually_run_concurrently(self):
        barrier = threading.Barrier(2)
        runner = RecordingRunner(slow={"browser": barrier, "phone": barrier})
        sup = MultiSessionSupervisor([browser(), phone()], runner, concurrency=2)
        out = sup.run_all({"browser": "a", "phone": "b"})
        self.assertEqual({o.status for o in out}, {DONE})

    def test_receipts_chain_and_never_carry_instruction_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = ReceiptLog(Path(tmp) / "receipts.jsonl")
            sup = MultiSessionSupervisor([browser(), phone()], RecordingRunner(),
                                         concurrency=2, receipts=log)
            sup.run_all({"browser": "type hunter2-password",
                         "phone": "read the one-time code"})
            ok, detail = verify(Path(tmp) / "receipts.jsonl")
            self.assertTrue(ok, detail)
            raw = (Path(tmp) / "receipts.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("hunter2-password", raw)
            self.assertNotIn("one-time code", raw)
            self.assertIn('"status": "done"', raw)


class RefusalTests(unittest.TestCase):
    def test_unknown_target_runs_nothing(self):
        runner = RecordingRunner()
        sup = MultiSessionSupervisor([browser()], runner)
        with self.assertRaises(UnknownTarget):
            sup.run_all({"browser": "go", "tablet": "go"})
        self.assertEqual(runner.calls, [])
        self.assertEqual(sup.outcomes(), ())

    def test_empty_instruction_refused_before_dispatch(self):
        runner = RecordingRunner()
        sup = MultiSessionSupervisor([browser(), phone()], runner, concurrency=2)
        with self.assertRaises(InvalidTarget):
            sup.run_all({"browser": "go", "phone": "   "})
        self.assertEqual(runner.calls, [])

    def test_admission_above_concurrency_refused(self):
        runner = RecordingRunner()
        sup = MultiSessionSupervisor([browser(), phone()], runner, concurrency=1)
        with self.assertRaises(AdmissionExceeded):
            sup.run_all({"browser": "a", "phone": "b"})
        self.assertEqual(runner.calls, [])

    def test_busy_target_refused_while_in_flight(self):
        started, release = threading.Event(), threading.Event()

        def blocking(target, instruction, budget):
            started.set()
            release.wait(timeout=5.0)

        sup = MultiSessionSupervisor([browser()], blocking)
        thread = threading.Thread(target=sup.run_all, args=({"browser": "a"},))
        thread.start()
        self.assertTrue(started.wait(timeout=5.0))
        with self.assertRaises(TargetBusy):
            sup.run_all({"browser": "b"})
        release.set()
        thread.join(timeout=5.0)
        self.assertFalse(thread.is_alive())

    def test_halted_supervisor_refuses_new_plans(self):
        sup = MultiSessionSupervisor([browser()], RecordingRunner())
        sup.halt("operator_stop")
        with self.assertRaises(SupervisorHalted):
            sup.run_all({"browser": "go"})
        self.assertTrue(sup.status()["halted"])


class IsolationTests(unittest.TestCase):
    def test_one_target_failure_does_not_stop_siblings(self):
        runner = RecordingRunner(fail={"desktop"})
        sup = MultiSessionSupervisor([browser(), desktop(), phone()], runner,
                                     concurrency=3)
        out = sup.run_all({"browser": "a", "desktop": "b", "phone": "c"})
        by_id = {o.target_id: o for o in out}
        self.assertEqual(by_id["browser"].status, DONE)
        self.assertEqual(by_id["phone"].status, DONE)
        self.assertEqual(by_id["desktop"].status, FAILED)
        self.assertEqual(by_id["desktop"].reason, "runner_error:RuntimeError")

    def test_budget_overrun_blocks_only_that_target(self):
        class Hungry:
            def __call__(self, target, instruction, budget):
                while True:
                    budget.tick()

        sup = MultiSessionSupervisor([browser(), phone()], Hungry(), concurrency=2)
        out = sup.run_all({"browser": "a", "phone": "b"},
                          budget=Budget(max_steps=3, max_seconds=60))
        self.assertEqual({o.status for o in out}, {BLOCKED})
        self.assertTrue(all(o.steps == 4 for o in out))

    def test_deadline_blocks_even_with_steps_left(self):
        clock = FakeClock()

        class Slow:
            def __call__(self, target, instruction, budget):
                for _ in range(5):
                    clock.now += 10.0
                    budget.tick()

        sup = MultiSessionSupervisor([browser()], Slow(), clock=clock)
        out = sup.run_all({"browser": "a"}, budget=Budget(max_steps=50,
                                                          max_seconds=15))
        self.assertEqual(out[0].status, BLOCKED)
        self.assertIn("time budget", out[0].reason)

    def test_receipt_failure_halts_and_blocks(self):
        class BrokenSink:
            def append(self, kind, payload):
                raise OSError("disk full")

        sup = MultiSessionSupervisor([browser()], RecordingRunner(),
                                     receipts=BrokenSink())
        out = sup.run_all({"browser": "go"})
        self.assertEqual(out[0].status, BLOCKED)
        self.assertEqual(out[0].reason, "receipt_unavailable:OSError")
        self.assertTrue(sup.halted)
        with self.assertRaises(SupervisorHalted):
            sup.run_all({"browser": "again"})

    def test_outcome_vocabulary_rejects_unknown_status(self):
        from savvy.multi_session import Outcome

        with self.assertRaises(ValueError):
            Outcome("browser", "browser", "maybe")


if __name__ == "__main__":
    unittest.main()
