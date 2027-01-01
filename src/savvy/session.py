"""Enum-only session state machine + governed worker.

The state machine holds only fixed states and fixed event codes - no
transcript, screenshot, audio or free-text payload enters session state.
Side effects run only through injected callables, only after a policy gate
returns literal True.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Callable


class SessionState(Enum):
    IDLE = "idle"
    NOTICE_PENDING = "notice_pending"
    CONSENT_PENDING = "consent_pending"
    LISTENING = "listening"
    PLANNING = "planning"
    ACTING = "acting"
    APPROVAL_PENDING = "approval_pending"
    VERIFYING = "verifying"
    DONE = "done"
    FAILED = "failed"
    STOPPED = "stopped"


# Fixed event vocabulary shared by the Python and Rust cores.
_TRANSITIONS: dict[SessionState, dict[str, SessionState]] = {
    SessionState.IDLE: {"session.start": SessionState.NOTICE_PENDING},
    SessionState.NOTICE_PENDING: {"notice.ack": SessionState.CONSENT_PENDING},
    SessionState.CONSENT_PENDING: {
        "consent.granted": SessionState.LISTENING,
        "consent.denied": SessionState.STOPPED,
    },
    SessionState.LISTENING: {
        "speech.heard": SessionState.PLANNING,
        "session.stop": SessionState.STOPPED,
    },
    SessionState.PLANNING: {
        "plan.ready": SessionState.ACTING,
        "approval.required": SessionState.APPROVAL_PENDING,
        "plan.failed": SessionState.FAILED,
    },
    SessionState.ACTING: {
        "action.done": SessionState.VERIFYING,
        "approval.required": SessionState.APPROVAL_PENDING,
        "session.stop": SessionState.STOPPED,
    },
    SessionState.APPROVAL_PENDING: {
        "approval.granted": SessionState.ACTING,
        "approval.denied": SessionState.STOPPED,
    },
    SessionState.VERIFYING: {
        "verify.passed": SessionState.DONE,
        "verify.failed": SessionState.FAILED,
        "session.stop": SessionState.STOPPED,
    },
    SessionState.DONE: {"session.reset": SessionState.IDLE},
    SessionState.FAILED: {"session.reset": SessionState.IDLE},
    SessionState.STOPPED: {"session.reset": SessionState.IDLE},
}


class IllegalTransition(ValueError):
    pass


class PolicyDenied(PermissionError):
    pass


@dataclass
class SessionMachine:
    state: SessionState = SessionState.IDLE
    superseded_count: int = 0

    def supersede(self) -> bool:
        """Spoken correction mid-task (Nexting/UllrAI pattern): cancel the
        unfinished plan/step and return to listening; completed steps stand.
        Outside planning/acting/approval this is a no-op (returns False)."""
        if self.state in (SessionState.PLANNING, SessionState.ACTING, SessionState.APPROVAL_PENDING):
            self.state = SessionState.LISTENING
            self.superseded_count += 1
            return True
        return False

    def stop(self) -> bool:
        """User interrupt: STOPPED from any non-terminal state.

        Unlike ``transition("session.stop")`` this is defined from every
        working state (including APPROVAL_PENDING and PLANNING), so an
        interrupt can never be refused mid-task. A terminal session stays put
        and returns False.
        """
        if self.terminal:
            return False
        self.state = SessionState.STOPPED
        return True

    def transition(self, event: str) -> SessionState:
        nxt = _TRANSITIONS.get(self.state, {}).get(event)
        if nxt is None:
            raise IllegalTransition(f"{self.state.value} --{event!r}--> undefined")
        self.state = nxt
        return self.state

    @property
    def terminal(self) -> bool:
        return self.state in (SessionState.DONE, SessionState.FAILED, SessionState.STOPPED)


class Admission:
    """Bounded concurrent sessions."""

    def __init__(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        self.limit = limit
        self.active = 0

    def acquire(self) -> bool:
        if self.active >= self.limit:
            return False
        self.active += 1
        return True

    def release(self) -> None:
        self.active = max(0, self.active - 1)


Gate = Callable[[str, SessionState, str], bool]


class Worker:
    """Runs a side effect only when mode + gate allow it.

    - mode == "disabled": nothing runs, ever.
    - mode == "dry-run": nothing runs; the would-be action is receipted by caller.
    - mode == "live": runs only if gate(...) is literal True (fail closed).
    """

    def __init__(self, mode: str, gate: Gate | None = None) -> None:
        self.mode = mode
        self.gate = gate

    def execute(self, action: str, state: SessionState, event: str, fn: Callable[[], object]) -> object | None:
        if self.mode == "disabled":
            raise PolicyDenied("savvy disabled: no side effects")
        if self.mode == "dry-run":
            return None
        if self.mode != "live":
            raise PolicyDenied(f"unknown mode {self.mode!r}")
        if self.gate is None or self.gate(action, state, event) is not True:
            raise PolicyDenied("policy gate did not return literal True")
        return fn()
