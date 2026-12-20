"""Reconciliation WAL tests: write-ahead begin, duplicate protection,
probe-driven reconcile (applied / not_applied / unknown) and resume plans."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from savvy.wal import (  # noqa: E402
    ActionJournal,
    DuplicateAction,
    InvalidJournalState,
    JournalError,
)


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        self.now += 1.0
        return self.now


class WalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "wal.jsonl"
        self.journal = ActionJournal(self.path, clock=FakeClock())

    def tearDown(self):
        self.tmp.cleanup()

    def test_begin_before_dispatch_then_complete(self):
        entry = self.journal.begin("k1", {"tool": "desktop.click", "x": 1, "y": 2})
        self.assertEqual(entry.state, "in_flight")
        self.assertEqual(self.journal.status("k1"), "in_flight")
        done = self.journal.complete("k1", state="verified", evidence="screen_diff")
        self.assertEqual(done.state, "verified")
        self.assertEqual(done.evidence, "screen_diff")
        lines = self.path.read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual([json.loads(line)["state"] for line in lines],
                         ["in_flight", "verified"])

    def test_duplicate_submit_refused_while_in_flight_or_verified(self):
        self.journal.begin("k1", {"tool": "pay", "amount": 5})
        with self.assertRaises(DuplicateAction) as ctx:
            self.journal.begin("k1", {"tool": "pay", "amount": 5})
        self.assertEqual(ctx.exception.code, "duplicate_action")
        self.journal.complete("k1")
        with self.assertRaises(DuplicateAction):
            self.journal.begin("k1", {"tool": "pay", "amount": 5})

    def test_failed_action_may_retry_with_same_key(self):
        self.journal.begin("k1", {"tool": "desktop.click"})
        self.journal.complete("k1", state="failed", evidence="error")
        retried = self.journal.begin("k1", {"tool": "desktop.click"})
        self.assertEqual(retried.state, "in_flight")

    def test_invalid_state_transitions_fail_closed(self):
        self.journal.begin("k1", {"tool": "x"})
        with self.assertRaises(ValueError):
            self.journal.complete("k1", state="in_flight")
        self.journal.mark_uncertain("k1", "interrupted")
        with self.assertRaises(InvalidJournalState):
            self.journal.mark_uncertain("k1")
        self.journal.complete("k1", state="verified", evidence="probe")
        with self.assertRaises(InvalidJournalState):
            self.journal.complete("k1")
        with self.assertRaises(JournalError):
            self.journal.status("missing")

    def test_reconcile_applied_not_applied_unknown_and_probe_error(self):
        self.journal.begin("applied", {"tool": "click"})
        self.journal.begin("pending", {"tool": "type"})
        self.journal.begin("unknown", {"tool": "scroll"})
        self.journal.begin("broken", {"tool": "key"})
        self.journal.begin("done", {"tool": "wait"})
        self.journal.complete("done")

        def probe(entry):
            if entry.idempotency_key == "applied":
                return "applied"
            if entry.idempotency_key == "pending":
                return "not_applied"
            if entry.idempotency_key == "unknown":
                return "unknown"
            raise RuntimeError("probe failed")

        report = self.journal.reconcile(probe)
        self.assertEqual(report["applied"], ["applied"])
        self.assertEqual(report["replayable"], ["pending"])
        self.assertEqual(report["uncertain"], ["unknown", "broken"])
        plan = self.journal.plan_resume()
        self.assertEqual([e.idempotency_key for e in plan.replay], ["pending"])
        self.assertEqual([e.idempotency_key for e in plan.uncertain],
                         ["unknown", "broken"])
        self.assertEqual([e.idempotency_key for e in plan.verified],
                         ["applied", "done"])
        # uncertain entries block a duplicate submit until resolved
        with self.assertRaises(DuplicateAction):
            self.journal.begin("unknown", {"tool": "scroll"})

    def test_reconcile_is_idempotent_and_reloadable(self):
        self.journal.begin("k1", {"tool": "click"})
        self.journal.reconcile(lambda entry: "not_applied")
        reloaded = ActionJournal(self.path, clock=FakeClock())
        self.assertEqual(reloaded.status("k1"), "not_applied")
        second = reloaded.reconcile(lambda entry: "applied")
        self.assertEqual(second, {"applied": [], "replayable": [], "uncertain": []})
        self.assertEqual(len(reloaded.entries()), 1)

    def test_actions_are_redacted_and_truncated_on_disk(self):
        self.journal.begin("k1", {"tool": "type", "text": "password=hunter2",
                                  "token": "tok-123", "blob": "x" * 5000})
        text = self.path.read_text()
        self.assertNotIn("tok-123", text)
        self.assertNotIn("hunter2", text)
        self.assertIn("truncated", text)
        self.assertNotIn("x" * 3000, text)

    def test_corrupt_journal_and_bad_keys(self):
        self.path.write_text("not-json\n", encoding="utf-8")
        with self.assertRaises(JournalError):
            ActionJournal(self.path)
        with self.assertRaises(ValueError):
            self.journal.begin("  ", {"tool": "x"})
        with self.assertRaises(TypeError):
            self.journal.begin("k", ["not", "a", "mapping"])
        with self.assertRaises(TypeError):
            self.journal.reconcile("not-callable")


if __name__ == "__main__":
    unittest.main()
