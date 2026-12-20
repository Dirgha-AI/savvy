"""Journaled dispatch: put the reconciliation WAL in front of every dispatch.

Why this module exists: a task adapter that calls the actuator directly has a
crash window between "the command left the machine" and "the task recorded the
result". The WAL closes it. An entry is written as ``in_flight`` *before*
dispatch, settled to ``verified``/``failed`` after, and any entry a crash left
``in_flight`` is reconciled against observed state before anything is retried.

The journal is keyed by ``<task_id>:<action_hash>``. At most one dispatch of a
given action per task is allowed straight through: ``failed`` entries may be
retried, while ``in_flight``/``uncertain``/``verified`` entries refuse a second
dispatch. ``uncertain`` is the fail-closed state -- the world may or may not
have changed, so only a probe (or a human) can clear it.

Deliberately absent: the action's text. The key hash identifies the action;
carrying the text would put typed secrets into the journal for no gain.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .approval import action_hash
from .gate import Action
from .wal import ActionJournal, DuplicateAction, JournalEntry, JournalError

#: Outcomes that prove nothing was dispatched, so a retry is safe.
PRE_DISPATCH_REFUSALS = frozenset({
    "approval_denied", "approval_required", "executor_unavailable", "gate_block",
    "identity_failed", "mode_forbidden", "readback_unavailable", "target_error",
    "verify_failed",
})
#: Outcomes that mean "dispatched, but confirmation failed" -> uncertain.
UNCONFIRMED_STATUSES = frozenset({"actuator_error", "readback_failed"})
#: Journal states that refuse a second dispatch outright.
BLOCKING_STATES = frozenset({"in_flight", "uncertain", "verified"})


class DispatchBlocked(JournalError):
    """A dispatch was refused by the journal before anything was sent."""

    code = "dispatch_blocked"


class DuplicateDispatch(DispatchBlocked):
    """The same action is already in flight or verified for this task."""

    code = "duplicate_action"


class RetryBlockedUnknown(DispatchBlocked):
    """A previous dispatch of this action is unresolved; reconcile it first."""

    code = "retry_blocked_unknown"


@dataclass(frozen=True)
class Settled:
    """Journal state after settling one dispatch."""

    key: str
    state: str
    evidence: str = ""


def dispatch_key(task_id: str, action: Action) -> str:
    """Stable per-task action key (task IDs cannot contain ``:``)."""
    return f"{task_id}:{action_hash(action)}"


def journal_payload(action: Action) -> dict[str, Any]:
    """What the journal keeps about an action: identity only, never text."""
    return {
        "kind": action.kind,
        "target": action.target,
        "action_hash": action_hash(action),
    }


def settle_state(status: str, code: str = "") -> tuple[str, str]:
    """Map an adapter outcome to a journal state plus its evidence code.

    ``readback_failed`` and ``actuator_error`` are *uncertain*, not failed:
    something was sent and could not be confirmed, so a blind retry is unsafe.
    Anything refused before dispatch is a plain ``failed`` and may retry.
    """
    if status in ("executed", "verified"):
        return "verified", (code or "executed")
    if status in UNCONFIRMED_STATUSES or code in UNCONFIRMED_STATUSES:
        return "uncertain", (code or status)
    return "failed", (code or status)


def _unknown_probe(entry: JournalEntry) -> str:
    """Default probe: an unobserved world is unknown, never "not applied".

    Fail closed. A host that can observe the world injects a real probe; the
    core has no observation table and must not assume a dispatch did not land.
    """
    return "unknown"


class JournaledDispatch:
    """Write-ahead journaling for one dispatch, keyed by task + action hash."""

    def __init__(self, journal: ActionJournal,
                 probe: Callable[[JournalEntry], str] | None = None) -> None:
        if not isinstance(journal, ActionJournal):
            raise TypeError("journal must be an ActionJournal")
        self.journal = journal
        self.probe = probe if probe is not None else _unknown_probe

    @classmethod
    def open(cls, path: str | Path,
             probe: Callable[[JournalEntry], str] | None = None) -> "JournaledDispatch":
        """Open (or create) a journal file and wrap it."""
        return cls(ActionJournal(path), probe=probe)

    # -- write-ahead -------------------------------------------------------
    def blocking_state(self, key: str) -> str | None:
        """Current state when it refuses a dispatch, else ``None``."""
        try:
            state = self.journal.status(key)
        except JournalError:
            return None
        return state if state in BLOCKING_STATES else None

    def refusal(self, task_id: str, action: Action) -> DispatchBlocked | None:
        """Refusal for this action without writing anything, or ``None``.

        Checked before approval consumption so a refused dispatch cannot burn
        a single-use token. :meth:`begin` re-checks under the journal itself.
        """
        key = dispatch_key(task_id, action)
        state = self.blocking_state(key)
        if state is None:
            return None
        return self._blocked(key, state)

    def begin(self, task_id: str, action: Action, *, step_id: str = "") -> str:
        """Journal ``in_flight`` BEFORE dispatch; return the key.

        Raises :class:`DuplicateDispatch` (already in flight/verified) or
        :class:`RetryBlockedUnknown` (unresolved earlier dispatch).
        """
        key = dispatch_key(task_id, action)
        try:
            self.journal.begin(key, journal_payload(action), step_id=step_id)
        except DuplicateAction:
            state = self.blocking_state(key) or "in_flight"
            raise self._blocked(key, state) from None
        return key

    def settle(self, key: str, status: str, code: str = "") -> Settled:
        """Settle an in-flight dispatch to verified / failed / uncertain."""
        state, evidence = settle_state(status, code)
        try:
            return self._settle(key, state, evidence)
        except JournalError:
            # Already settled by a concurrent path: report the stored truth
            # instead of overwriting a decision someone else made.
            return Settled(key=key, state=self._stored_state(key), evidence=evidence)

    def settle_interrupted(self, key: str, code: str = "dispatch_interrupted") -> Settled:
        """A dispatch that raised or was cancelled may have landed: uncertain."""
        try:
            return self._settle(key, "uncertain", code)
        except JournalError:
            return Settled(key=key, state=self._stored_state(key), evidence=code)

    # -- reconciliation ----------------------------------------------------
    def reconcile(self, probe: Callable[[JournalEntry], str] | None = None
                  ) -> dict[str, Any]:
        """Probe every unresolved entry; never replay blind."""
        return self.journal.reconcile(probe if probe is not None else self.probe)

    def plan_resume(self):
        return self.journal.plan_resume()

    def entries(self) -> list[JournalEntry]:
        return self.journal.entries()

    def status(self, key: str) -> str:
        return self.journal.status(key)

    # -- internals ---------------------------------------------------------
    def _settle(self, key: str, state: str, evidence: str) -> Settled:
        if state == "uncertain":
            entry = self.journal.mark_uncertain(key, evidence)
        else:
            entry = self.journal.complete(key, state=state, evidence=evidence)
        return Settled(key=key, state=entry.state, evidence=entry.evidence)

    def _stored_state(self, key: str) -> str:
        try:
            return self.journal.status(key)
        except JournalError:
            return "unknown"

    @staticmethod
    def _blocked(key: str, state: str) -> DispatchBlocked:
        if state == "uncertain":
            return RetryBlockedUnknown(
                f"dispatch {key} is unresolved ({state}); reconcile before retry")
        return DuplicateDispatch(
            f"dispatch {key} is already {state}; duplicate submit refused")


__all__ = [
    "BLOCKING_STATES",
    "DispatchBlocked",
    "DuplicateDispatch",
    "JournaledDispatch",
    "PRE_DISPATCH_REFUSALS",
    "RetryBlockedUnknown",
    "Settled",
    "UNCONFIRMED_STATUSES",
    "dispatch_key",
    "journal_payload",
    "settle_state",
]
