"""Post-action verification tests: expectation predicates, bounded retry/abort
and evidence hashes on receipts."""
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from savvy.post_action import (  # noqa: E402
    Expectation,
    GroundedActionRunner,
    RetryPolicy,
    Snapshot,
    verify_expectations,
)
from savvy.receipts import ReceiptLog, verify  # noqa: E402


def snap(seq=1, screen="aa", **fields):
    elements = fields.pop("elements", {})
    return Snapshot(seq=seq, screen_sha256=screen, fields=fields, elements=elements)


class ExpectationTests(unittest.TestCase):
    def test_all_expectation_kinds(self):
        before = snap(1, "aa", url="https://old", value="0", elements={"btn": {}})
        after = snap(2, "bb", url="https://new", value="1", msg="saved ok",
                     elements={"ok": {}})
        passing = [
            Expectation("screen_changed"),
            Expectation("field_equals", "url", "https://new"),
            Expectation("field_present", "value"),
            Expectation("field_absent", "missing"),
            Expectation("text_contains", "msg", "saved"),
            Expectation("element_present", "ok"),
            Expectation("element_absent", "btn"),
        ]
        for expectation in passing:
            ok, _ = expectation.check(before, after)
            self.assertTrue(ok, expectation)
        failing = [
            Expectation("screen_changed"),
            Expectation("field_equals", "url", "https://old"),
            Expectation("field_present", "nope"),
            Expectation("field_absent", "url"),
            Expectation("text_contains", "url", "not-there"),
            Expectation("element_present", "btn"),
            Expectation("element_absent", "ok"),
            Expectation("unknown_kind"),
        ]
        for expectation in failing:
            ok, _ = expectation.check(after, after)
            self.assertFalse(ok, expectation)

    def test_missing_screen_hash_fails_closed(self):
        ok, reason = Expectation("screen_changed").check(
            snap(1, ""), snap(2, "bb"))
        self.assertFalse(ok)
        self.assertIn("hash missing", reason)

    def test_empty_expectations_rejected(self):
        with self.assertRaises(ValueError):
            verify_expectations(snap(), snap(), [])


class RunnerTests(unittest.TestCase):
    def test_verified_on_first_attempt_and_receipted(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipts = ReceiptLog(Path(tmp) / "r.jsonl")
            state = {"n": 0}

            def observe():
                return snap(state["n"], "aa" if state["n"] == 0 else "bb",
                            value=str(state["n"]))

            def act(attempt):
                state["n"] += 1

            runner = GroundedActionRunner(
                observe, act, [Expectation("screen_changed"),
                               Expectation("field_equals", "value", "1")],
                receipts=receipts)
            result = runner.run()
            self.assertEqual(result.status, "verified")
            self.assertEqual(result.attempts, 1)
            self.assertEqual(len(result.checks), 2)
            self.assertTrue(result.receipt_hash)
            ok, detail = verify(Path(tmp) / "r.jsonl")
            self.assertTrue(ok, detail)

    def test_abort_policy_stops_after_first_failure(self):
        attempts = []
        runner = GroundedActionRunner(
            lambda: snap(1, "aa", value="0"),
            lambda attempt: attempts.append(attempt),
            [Expectation("field_equals", "value", "1")],
            policy=RetryPolicy(max_attempts=3, on_failure="abort"))
        result = runner.run()
        self.assertEqual(result.status, "aborted")
        self.assertEqual(result.attempts, 1)
        self.assertEqual(attempts, [1])
        self.assertEqual(result.evidence["passed"], 0)

    def test_retry_succeeds_on_later_attempt(self):
        state = {"n": 0}

        def observe():
            return snap(state["n"], "same", value=str(state["n"]))

        def act(attempt):
            state["n"] += 1

        runner = GroundedActionRunner(
            observe, act, [Expectation("field_equals", "value", "2")],
            policy=RetryPolicy(max_attempts=3, on_failure="retry"))
        result = runner.run()
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.attempts, 2)

    def test_retry_exhausted_is_unverified(self):
        runner = GroundedActionRunner(
            lambda: snap(1, "aa", value="0"), lambda attempt: None,
            [Expectation("field_equals", "value", "1")],
            policy=RetryPolicy(max_attempts=2, on_failure="retry"))
        result = runner.run()
        self.assertEqual(result.status, "unverified")
        self.assertEqual(result.attempts, 2)

    def test_action_error_is_error_not_success(self):
        def boom(attempt):
            raise RuntimeError("device gone")

        runner = GroundedActionRunner(
            lambda: snap(1, "aa"), boom, [Expectation("screen_changed")])
        result = runner.run()
        self.assertEqual(result.status, "error")
        self.assertIn("RuntimeError", result.reason)

    def test_policy_validation(self):
        with self.assertRaises(ValueError):
            RetryPolicy(max_attempts=0)
        with self.assertRaises(ValueError):
            RetryPolicy(on_failure="ignore")
        with self.assertRaises(ValueError):
            GroundedActionRunner(lambda: snap(), lambda n: None, [])


if __name__ == "__main__":
    unittest.main()
