"""Journaled dispatch tests: WAL in front of the actuator task adapter.

Proves the integration contract: an entry is written *before* dispatch, settled
after, a crash leaves an in-flight entry that a probe resolves before any retry,
an unresolved entry blocks a blind retry, a duplicate dispatch is refused with a
typed code, a gate-blocked action never journals, and replay is idempotent.
"""
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.actuator import Actuator  # noqa: E402
from savvy.approval import action_hash  # noqa: E402
from savvy.gate import Action, ActuationMode  # noqa: E402
from savvy.receipts import ReceiptLog  # noqa: E402
from savvy.task_service import (  # noqa: E402
    ActuatorTaskAdapter,
    TaskContext,
    TaskService,
)
from savvy.wal import ActionJournal  # noqa: E402
from savvy.wal_dispatch import (  # noqa: E402
    JournaledDispatch,
    dispatch_key,
    settle_state,
)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        self.now += 0.001
        return self.now


class ScriptedActuator(Actuator):
    """Fake actuator: records dispatches and returns a scripted outcome.

    Subclassing keeps the real type contract while making the ladder
    deterministic -- the test never reaches a device.
    """

    def __init__(self, root: Path, *, mode: str = ActuationMode.DRIVE,
                 status: str = "executed", reason: str = "dispatched",
                 on_act=None, raises=None) -> None:
        super().__init__(ReceiptLog(root / "actuator-receipts.jsonl"), mode=mode)
        self.status_name = status
        self.reason = reason
        self.on_act = on_act
        self.raises = raises
        self.calls = []
        # Live dispatch requires an executor; the ladder is scripted anyway.
        self.executor = SimpleNamespace(run=lambda command: "")

    def act(self, action, element, point, **kwargs):
        self.calls.append(action)
        if self.on_act is not None:
            self.on_act(action)
        if self.raises is not None:
            raise self.raises
        readback = None
        if self.status_name == "readback_failed":
            readback = SimpleNamespace(
                ok=False, reason_code="poll_timeout", attempts=3,
                evidence_sha256="")
        return SimpleNamespace(
            status=self.status_name, reason=self.reason,
            receipt_hash="actuator-receipt", readback=readback, identity=None)


class JournaledDispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "wal.jsonl"
        self.action = Action(kind="click", text="save", target="save-button")
        self.key = dispatch_key("t1", self.action)

    # -- helpers -----------------------------------------------------------
    def adapter(self, journal, actuator=None, receipts=None):
        actuator = actuator or ScriptedActuator(self.root)
        return ActuatorTaskAdapter(
            actuator,
            receipts=receipts or ReceiptLog(self.root / "adapter-receipts.jsonl"),
            journal=journal,
        ), actuator

    @staticmethod
    def context(task_id="t1"):
        return TaskContext(None, task_id, "goal", threading.Event(), approved=True)

    def dispatch(self, adapter, action=None, task_id="t1"):
        return adapter.execute(action or self.action, self.context(task_id),
                               approved=True)

    # -- ordering ----------------------------------------------------------
    def test_journal_is_in_flight_before_dispatch_and_verified_after(self):
        journal = JournaledDispatch(ActionJournal(self.path))
        seen = {}

        def during_dispatch(action):
            # The whole point: the entry exists *before* the call leaves.
            seen["state"] = journal.status(self.key)
            seen["lines_during"] = len(self.path.read_text().splitlines())

        adapter, actuator = self.adapter(
            journal, ScriptedActuator(self.root, on_act=during_dispatch))
        result = self.dispatch(adapter)

        self.assertEqual(seen["state"], "in_flight")
        self.assertEqual(seen["lines_during"], 1)
        self.assertEqual(result["status"], "executed")
        self.assertEqual(result["wal_state"], "verified")
        self.assertEqual(journal.status(self.key), "verified")
        states = [line for line in self.path.read_text().splitlines()]
        self.assertIn('"in_flight"', states[0])
        self.assertIn('"verified"', states[1])
        self.assertEqual(len(actuator.calls), 1)

    def test_gate_blocked_action_writes_no_journal_entry(self):
        journal = JournaledDispatch(ActionJournal(self.path))
        blocked = Action(kind="click", text="sudo reboot", target="power")
        adapter, actuator = self.adapter(journal)

        result = self.dispatch(adapter, blocked)

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason_code"], "gate_block")
        self.assertNotIn("wal_state", result)
        self.assertEqual(journal.entries(), [])
        self.assertFalse(self.path.exists())
        self.assertEqual(actuator.calls, [])

    def test_dry_run_dispatch_is_not_journaled(self):
        journal = JournaledDispatch(ActionJournal(self.path))
        adapter, actuator = self.adapter(
            journal,
            ScriptedActuator(self.root, mode=ActuationMode.DRY_RUN,
                             status="dry_run", reason="planned"))
        result = self.dispatch(adapter)

        self.assertEqual(result["status"], "dry_run")
        self.assertNotIn("wal_state", result)
        self.assertEqual(journal.entries(), [])

    # -- settling ----------------------------------------------------------
    def test_success_settles_verified_and_pre_dispatch_refusal_settles_failed(self):
        journal = JournaledDispatch(ActionJournal(self.path))
        adapter, actuator = self.adapter(journal)
        self.assertEqual(self.dispatch(adapter)["wal_state"],
                         "verified")

        other = Action(kind="click", text="other", target="other-button")
        refused, refused_actuator = self.adapter(
            journal,
            ScriptedActuator(self.root, status="blocked",
                             reason="readback_unavailable: no probe"))
        result = self.dispatch(refused, other, "t2")
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["wal_state"], "failed")
        self.assertEqual(journal.status(dispatch_key("t2", other)), "failed")
        # A failed entry may be retried: nothing was dispatched the first time.
        self.assertEqual(journal.blocking_state(dispatch_key("t2", other)), None)

    def test_unconfirmed_dispatch_settles_uncertain_and_blocks_retry(self):
        journal = JournaledDispatch(ActionJournal(self.path))
        actuator = ScriptedActuator(self.root, status="readback_failed",
                                    reason="readback_failed: poll_timeout")
        adapter, _ = self.adapter(journal, actuator)

        first = self.dispatch(adapter)
        self.assertEqual(first["status"], "failed")
        self.assertEqual(first["wal_state"], "uncertain")
        self.assertEqual(journal.status(self.key), "uncertain")

        second = self.dispatch(adapter)
        self.assertEqual(second["status"], "blocked")
        self.assertEqual(second["reason_code"], "retry_blocked_unknown")
        self.assertEqual(len(actuator.calls), 1)  # never retried blind

    def test_cancelled_dispatch_is_settled_uncertain_before_reraise(self):
        from savvy.task_service import TaskCancelled

        journal = JournaledDispatch(ActionJournal(self.path))
        adapter, _ = self.adapter(
            journal, ScriptedActuator(self.root, raises=TaskCancelled("stop")))
        with self.assertRaises(TaskCancelled):
            self.dispatch(adapter)
        self.assertEqual(journal.status(self.key), "uncertain")

    def test_settle_state_mapping_is_explicit(self):
        self.assertEqual(settle_state("executed")[0], "verified")
        self.assertEqual(settle_state("failed", "gate_block")[0], "failed")
        self.assertEqual(settle_state("failed", "readback_failed")[0], "uncertain")
        self.assertEqual(settle_state("failed", "actuator_error")[0], "uncertain")

    # -- duplicates --------------------------------------------------------
    def test_duplicate_dispatch_refused_with_explicit_code(self):
        journal = JournaledDispatch(ActionJournal(self.path))
        adapter, actuator = self.adapter(journal)

        self.assertEqual(self.dispatch(adapter)["status"],
                         "executed")
        again = self.dispatch(adapter)

        self.assertEqual(again["status"], "blocked")
        self.assertEqual(again["reason_code"], "duplicate_action")
        self.assertEqual(again["wal_state"], "blocked")
        self.assertEqual(len(actuator.calls), 1)

    # -- crash + reconcile -------------------------------------------------
    def test_crash_then_reconcile_probes_the_in_flight_entry(self):
        crashed = JournaledDispatch(ActionJournal(self.path))
        crashed.begin("t1", self.action)

        probed = []
        reopened = JournaledDispatch(
            ActionJournal(self.path),
            probe=lambda entry: probed.append(entry.idempotency_key) or "not_applied",
        )
        report = reopened.reconcile()

        self.assertEqual(probed, [self.key])
        self.assertEqual(report["replayable"], [self.key])
        self.assertEqual(reopened.status(self.key), "not_applied")

        # A confirmed not-applied entry may be dispatched again.
        adapter, actuator = self.adapter(reopened)
        result = self.dispatch(adapter)
        self.assertEqual(result["status"], "executed")
        self.assertEqual(len(actuator.calls), 1)

    def test_unknown_probe_marks_uncertain_and_blocks_retry(self):
        journal = JournaledDispatch(ActionJournal(self.path))
        journal.begin("t1", self.action)
        journal.reconcile()  # default probe: unknown, never "not applied"

        self.assertEqual(journal.status(self.key), "uncertain")
        adapter, actuator = self.adapter(journal)
        result = self.dispatch(adapter)

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason_code"], "retry_blocked_unknown")
        self.assertEqual(actuator.calls, [])
        self.assertEqual(journal.status(self.key), "uncertain")

    def test_reconcile_replay_is_idempotent(self):
        journal = JournaledDispatch(ActionJournal(self.path))
        journal.begin("t1", self.action)
        journal.reconcile(lambda entry: "applied")
        lines = self.path.read_text().splitlines()

        second = journal.reconcile(lambda entry: "not_applied")
        JournaledDispatch(ActionJournal(self.path))

        self.assertEqual(second, {"applied": [], "replayable": [], "uncertain": []})
        self.assertEqual(len(self.path.read_text().splitlines()), len(lines))
        self.assertEqual(journal.status(self.key), "verified")


class ServiceJournalTests(unittest.TestCase):
    """Service level: start reconcile, duplicate refusal, gate-blocked purity."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state"
        self.action = {"kind": "click", "text": "save", "target": "save-button"}

    def service(self, **kwargs):
        self.state.mkdir(parents=True, exist_ok=True)
        actuator = ScriptedActuator(self.state)
        svc = TaskService(
            self.state,
            adapter=ActuatorTaskAdapter(actuator),
            clock=FakeClock(),
            **kwargs,
        )
        # The service injects its own journal into the adapter it is given.
        return svc, actuator, svc.journal

    def test_service_start_reconciles_in_flight_entry(self):
        self.state.mkdir(parents=True, exist_ok=True)
        crashed = JournaledDispatch(ActionJournal(self.state / "wal.jsonl"))
        key = crashed.begin("t1", Action(**self.action))

        svc, _, journal = self.service(wal_probe=lambda entry: "applied")
        self.addCleanup(svc.close)

        self.assertEqual(svc.wal_report["applied"], [key])
        self.assertEqual(journal.status(key), "verified")

    def test_service_start_without_probe_blocks_a_blind_retry(self):
        self.state.mkdir(parents=True, exist_ok=True)
        crashed = JournaledDispatch(ActionJournal(self.state / "wal.jsonl"))
        crashed.begin("t1", Action(**self.action))

        svc, actuator, journal = self.service()
        self.addCleanup(svc.close)
        key = dispatch_key("t1", Action(**self.action))
        self.assertEqual(journal.status(key), "uncertain")
        self.assertEqual(svc.wal_report["uncertain"], [key])

        svc.start_task("g", task_id="t1")
        issued = svc.issue_approval(self.action, task_id="t1")
        refused = svc.submit_action("t1", self.action,
                                    approval_id=issued["approval_id"])

        self.assertEqual(refused["status"], "blocked")
        self.assertEqual(refused["code"], "retry_blocked_unknown")
        self.assertEqual(actuator.calls, [])

    def test_service_journals_dispatch_and_refuses_duplicate(self):
        svc, actuator, journal = self.service()
        self.addCleanup(svc.close)
        svc.start_task("g", task_id="t1")
        key = dispatch_key("t1", Action(**self.action))

        issued = svc.issue_approval(self.action, task_id="t1")
        ran = svc.submit_action("t1", self.action, approval_id=issued["approval_id"])
        self.assertEqual(ran["status"], "executed")
        self.assertEqual(ran["wal_state"], "verified")
        self.assertEqual(journal.status(key), "verified")

        second = svc.issue_approval(self.action, task_id="t1")
        dup = svc.submit_action("t1", self.action, approval_id=second["approval_id"])
        self.assertEqual(dup["status"], "blocked")
        self.assertEqual(dup["code"], "duplicate_action")
        self.assertEqual(len(actuator.calls), 1)
        # The refused duplicate did not burn the freshly issued token.
        self.assertIsNotNone(svc.approval_record(second["approval_id"]))

    def test_service_gate_blocked_action_has_no_journal_entry(self):
        svc, actuator, journal = self.service()
        self.addCleanup(svc.close)
        svc.start_task("g", task_id="t1")

        result = svc.submit_action("t1", {"kind": "click", "text": "sudo reboot"})

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["code"], "gate_block")
        self.assertEqual(journal.entries(), [])
        self.assertEqual(actuator.calls, [])


if __name__ == "__main__":
    unittest.main()
