"""Task surface service: task state machine, event log, approvals and artifacts.

This is the in-process engine behind ``savvy task ...`` and the loopback task
HTTP API. It reuses the existing Savvy primitives instead of forking them:

* :class:`savvy.task_persistence.TaskPersistence` persists tasks, state
  transitions, the append-only redacted event log and approvals in a 0600
  SQLite database (WAL mode) under the task state directory;
* :class:`savvy.receipts.ReceiptLog` records task lifecycle, action and
  artifact receipts (hash-only; screenshots are referenced by artifact hash and
  path, never embedded in receipts);
* :class:`savvy.browser_executor.ArtifactStore` stores content-addressed
  screenshots;
* :class:`savvy.gate.classify` classifies every action before dispatch;
* :class:`savvy.approval.ApprovalAuthority` issues single-use, action-bound
  approval tokens (an ``approval_id`` in the API);

State machine (``TaskState``)::

    pending -> running -> completed
       |         |  \\-> failed
       |         v
       |       paused -> running (resume)
       |         |
       v         v
     stopped <- stopped (also from running/paused)

Terminal states are ``stopped``, ``failed`` and ``completed``.

Execution goes through an injected ``TaskAdapter``. The default adapter wraps a
dry-run :class:`savvy.actuator.Actuator` (which can classify and plan, but
never dispatches) and does not support screenshots. Live screen control and
screenshot capture are only available when an embedding product injects an
adapter that actually implements them; otherwise actions and captures fail
closed with a clear code (``unsupported_action`` / ``screenshot_unsupported``).
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from .actuator import ActuationDenied, Actuator
from .approval import Approval, ApprovalAuthority, action_hash
from .browser_executor import ArtifactStore
from .gate import Action, ActuationMode, GateDecision, Risk, classify
from .privacy import redact_for_model
from .receipts import ReceiptLog
from .wal import ActionJournal, JournalEntry, JournalError
from .wal_dispatch import DispatchBlocked, JournaledDispatch
from .task_persistence import (
    DEFAULT_MAX_EVENTS_PER_TASK,
    DEFAULT_MAX_TERMINAL_TASKS,
    ApprovalActionMismatchError,
    ApprovalConflictError,
    EventConflictError,
    PersistenceError,
    StoreCorruptError,
    TaskAlreadyExistsError,
    TaskPersistence,
)

TASK_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
MAX_GOAL_CHARS = 2048
MAX_MESSAGE_CHARS = 8192
MAX_STEPS = 512
MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
# Bounded wait for worker threads on close(). Workers are daemons and cancel
# cooperatively; this only caps a wedged adapter so shutdown still releases the
# store's file handles instead of hanging on it.
WORKER_JOIN_TIMEOUT_S = 2.0


class TaskError(RuntimeError):
    """Base for typed task refusals; ``code`` is the stable machine name."""

    code = "task_error"
    http_status = 400


class TaskNotFound(TaskError):
    code = "task_not_found"
    http_status = 404


class TaskExists(TaskError):
    code = "task_exists"
    http_status = 409


class InvalidTransition(TaskError):
    code = "invalid_transition"
    http_status = 409


class InvalidAction(TaskError):
    code = "invalid_action"
    http_status = 400


class GateBlocked(TaskError):
    code = "gate_block"
    http_status = 403


class ApprovalRequired(TaskError):
    code = "approval_required"
    http_status = 409


class ApprovalDenied(TaskError):
    code = "approval_denied"
    http_status = 403


class UnknownRequest(TaskError):
    code = "unknown_request"
    http_status = 409


class RequestAlreadyAnswered(TaskError):
    code = "request_already_answered"
    http_status = 409


class UnsupportedAction(TaskError):
    code = "unsupported_action"
    http_status = 501


class ScreenshotUnsupported(UnsupportedAction):
    code = "screenshot_unsupported"


class TaskCancelled(TaskError):
    code = "cancelled"
    http_status = 409


class TaskStoreCorrupt(TaskError):
    """The durable task database is corrupt or partially written."""

    code = "task_store_corrupt"
    http_status = 500


class EventConflict(TaskError):
    """An event id was replayed with a different kind or payload."""

    code = "event_conflict"
    http_status = 409


class TaskState(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    STOPPED = "stopped"
    FAILED = "failed"
    COMPLETED = "completed"


TERMINAL_STATES = frozenset(
    {TaskState.STOPPED, TaskState.FAILED, TaskState.COMPLETED}
)
LIVE_STATES = frozenset({TaskState.RUNNING, TaskState.PAUSED})

#: Legal transitions keyed by event name.
_TRANSITIONS: dict[TaskState, dict[str, TaskState]] = {
    TaskState.PENDING: {
        "start": TaskState.RUNNING,
        "stop": TaskState.STOPPED,
    },
    TaskState.RUNNING: {
        "pause": TaskState.PAUSED,
        "stop": TaskState.STOPPED,
        "complete": TaskState.COMPLETED,
        "fail": TaskState.FAILED,
    },
    TaskState.PAUSED: {
        "resume": TaskState.RUNNING,
        "stop": TaskState.STOPPED,
        "fail": TaskState.FAILED,
    },
    TaskState.STOPPED: {},
    TaskState.FAILED: {},
    TaskState.COMPLETED: {},
}

_EVENT_FOR_TRANSITION = {
    "start": "task.started",
    "pause": "task.paused",
    "resume": "task.resumed",
    "stop": "task.stopped",
    "complete": "task.completed",
    "fail": "task.failed",
}


def transition_state(state: TaskState, event: str) -> TaskState:
    """Apply one named transition or raise :class:`InvalidTransition`."""
    if not isinstance(state, TaskState):
        raise TypeError("state must be a TaskState")
    nxt = _TRANSITIONS.get(state, {}).get(event)
    if nxt is None:
        raise InvalidTransition(
            f"cannot {event} task in state {state.value!r}"
        )
    return nxt


@dataclass
class AdapterResult:
    """Normalized adapter reply. ``artifacts`` may carry ``{"data": bytes}``.

    ``readback_*`` and ``identity_*`` are evidence from the actuator ladder. A
    live write is only ``executed`` when read-back succeeded, so these fields
    let the task event/receipt prove it instead of trusting the status alone.
    """

    # executed | dry_run | failed | unsupported | needs_approval | blocked
    # | approval_denied
    status: str
    reason: str = ""
    reason_code: str = ""
    receipt_hash: str = ""
    artifacts: tuple[Mapping[str, Any], ...] = ()
    readback_ok: bool | None = None
    readback_reason: str = ""
    readback_attempts: int = 0
    identity_ok: bool | None = None
    identity_reason: str = ""
    #: Journal state of this dispatch (verified/failed/uncertain); empty when
    #: the adapter did not journal (dry-run, guidance, gate refusal).
    wal_state: str = ""


_ADAPTER_STATUSES = frozenset({
    "executed", "dry_run", "failed", "unsupported", "needs_approval",
    "blocked", "approval_denied",
})


def _outcome_label(status: str) -> str:
    """Task-level outcome for one action event (started/succeeded/...)."""
    if status in ("executed", "dry_run"):
        return "succeeded"
    if status == "blocked":
        return "blocked"
    if status == "needs_approval":
        return "approval_required"
    return "failed"


def _as_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if value is None:
        return {}
    out: dict[str, Any] = {}
    for name in (
        "status", "reason", "reason_code", "receipt_hash", "artifacts",
        "readback_ok", "readback_reason", "readback_attempts",
        "identity_ok", "identity_reason", "wal_state",
    ):
        if hasattr(value, name):
            out[name] = getattr(value, name)
    return out


def _optional_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _normalize_result(raw: Any) -> AdapterResult:
    data = _as_mapping(raw)
    status = str(data.get("status") or "").strip().lower()
    if not status:
        raise TaskError("adapter returned no status")
    if status not in _ADAPTER_STATUSES:
        raise TaskError(f"adapter returned unknown status {status!r}")
    raw_artifacts = data.get("artifacts") or ()
    if isinstance(raw_artifacts, Mapping):
        raw_artifacts = (raw_artifacts,)
    if not isinstance(raw_artifacts, (list, tuple)):
        raise TaskError("adapter artifacts must be a sequence")
    artifacts = tuple(item for item in raw_artifacts if isinstance(item, Mapping))
    attempts = data.get("readback_attempts")
    return AdapterResult(
        status=status,
        reason=str(data.get("reason") or ""),
        reason_code=str(data.get("reason_code") or ""),
        receipt_hash=str(data.get("receipt_hash") or ""),
        artifacts=artifacts,
        readback_ok=_optional_bool(data.get("readback_ok")),
        readback_reason=str(data.get("readback_reason") or ""),
        readback_attempts=(attempts if isinstance(attempts, int)
                           and not isinstance(attempts, bool) else 0),
        identity_ok=_optional_bool(data.get("identity_ok")),
        identity_reason=str(data.get("identity_reason") or ""),
        wal_state=str(data.get("wal_state") or ""),
    )


class TaskAdapter(Protocol):
    """Pluggable task action/screenshot adapter (fake in tests, injected in live)."""

    def execute(self, action: Action, context: "TaskContext", *,
                approved: bool = False) -> Any:
        ...


class NullTaskAdapter:
    """Fail-closed adapter: no action dispatch and no screenshot capture."""

    def execute(self, action: Action, context: "TaskContext", *,
                approved: bool = False) -> AdapterResult:
        raise UnsupportedAction(
            "unsupported_action: no task adapter configured; "
            "screen control is unavailable in core"
        )

    def capture(self, context: "TaskContext") -> bytes:
        raise ScreenshotUnsupported(
            "screenshot_unsupported: no screenshot capture backend configured"
        )


@dataclass(frozen=True)
class ActuatorTarget:
    """What the actuator needs for one task action (all optional).

    The task surface carries no observation table, so an embedding product
    supplies the grounded element, its point, the planned context for the
    identity gate and the read-back expectation. Without them a live write
    fails closed in the actuator ladder -- the adapter never invents a target.
    """

    element: Any = None
    point: tuple[float, float] | None = None
    width: int = 1080
    height: int = 2400
    planned_context: Any = None
    readback_spec: Any = None
    scope: Any = None


#: Kinds the actuator renders as guidance and never dispatches.
_GUIDANCE_KINDS = frozenset({"point", "say", "done", "wait", "observe", "read"})
_LIVE_MODES = frozenset({ActuationMode.BACKGROUND, ActuationMode.DRIVE})


def _blocked_code(reason: str) -> str:
    """Stable code for an actuator ``blocked`` outcome (never a raw message)."""
    low = (reason or "").lower()
    if low.startswith("readback_unavailable"):
        return "readback_unavailable"
    if low.startswith("mode "):
        return "mode_forbidden"
    if low.startswith("executor error"):
        return "actuator_error"
    if "requires an executor" in low:
        return "executor_unavailable"
    if low.startswith(("hard rule", "domain guard", "fail-closed", "secret denied",
                       "credential")):
        return "gate_block"
    return "actuator_blocked"


class ActuatorTaskAdapter:
    """Adapter over :class:`savvy.actuator.Actuator`, the existing safety ladder.

    Every action is classified by :func:`savvy.gate.classify` here as well as
    in the service, so a direct (non-service) caller cannot skip a hard rule.
    A mutating action needs approval: either ``approved=True`` from a host that
    has already verified and consumed an action-bound ``ApprovalAuthority``
    token, or an ``approval_id`` resolved through the ``approvals`` mapper and
    consumed here. The actuator is called **once**; nothing is retried.

    A live write is reported ``executed`` only when the actuator's read-back
    succeeded. Identity and read-back evidence travel back to the task event
    and receipt. Dry-run remains the default: the actuator plans and receipts
    but dispatches nothing. Screenshot capture is not implemented and fails
    closed with ``screenshot_unsupported``.
    """

    #: The service verifies/consumes the token itself before calling execute().
    consumes_approval = False

    def __init__(
        self,
        actuator: Actuator,
        *,
        receipts: ReceiptLog | None = None,
        targets: Callable[[Action, "TaskContext"], ActuatorTarget | None] | None = None,
        approval_authority: ApprovalAuthority | None = None,
        approvals: Callable[[str], tuple[Action, Approval] | None] | None = None,
        journal: JournaledDispatch | None = None,
        live_capture: bool = False,
    ) -> None:
        if not isinstance(actuator, Actuator):
            raise TypeError("actuator must be an Actuator")
        self.actuator = actuator
        self.receipts = receipts
        self.targets = targets
        self.approval_authority = approval_authority
        self.approvals = approvals
        self.journal = journal
        self.live_capture = bool(live_capture)

    def execute(self, action: Action, context: "TaskContext", *,
                approved: bool = False,
                approval_id: str | None = None) -> dict[str, Any]:
        if context.cancelled:
            raise TaskCancelled("task cancelled")
        risk, decision, gate_reason = classify(action)
        if decision is GateDecision.BLOCK:
            return self._finish(
                action, "blocked", "gate_block",
                reason=gate_reason, approved=approved, approval_id=approval_id,
            )

        # A refused duplicate must not burn a single-use approval token, so
        # consult the journal before the approval path writes anything.
        refusal = self._journal_refusal(action, context)
        if refusal is not None:
            return self._finish(
                action, "blocked", refusal.code, reason=str(refusal),
                approved=approved, approval_id=approval_id, wal_state="blocked",
            )

        # Defense in depth: the service already refuses these, but a direct
        # caller must not reach the actuator without approval either.
        mutating = risk is not Risk.READ or decision is GateDecision.CONFIRM
        if mutating and not approved:
            if not approval_id:
                return self._finish(
                    action, "needs_approval", "approval_required",
                    reason="approval id required for mutating action",
                    approved=False, approval_id=None,
                )
            denial = self._consume_approval(action, approval_id)
            if denial is not None:
                return self._finish(
                    action, "approval_denied", "approval_denied",
                    reason=denial, approved=False, approval_id=approval_id,
                )
            approved = True

        # A live mode without an executor can only fail; say so before any
        # identity/read-back probe or dispatch is attempted.
        if (self.actuator.mode in _LIVE_MODES
                and action.kind not in _GUIDANCE_KINDS
                and self.actuator.executor is None):
            return self._finish(
                action, "failed", "executor_unavailable",
                reason="live actuation requires an executor",
                approved=approved, approval_id=approval_id,
            )

        target = self._target(action, context)
        if isinstance(target, str):  # resolver_error
            return self._finish(
                action, "failed", "target_error", reason=target,
                approved=approved, approval_id=approval_id,
            )
        dispatch_key: str | None = None
        if self._journals(action):
            try:
                dispatch_key = self.journal.begin(
                    context.task_id, action, step_id=action.kind)
            except DispatchBlocked as exc:
                # Fail closed: nothing was sent, and the refusal is explicit.
                return self._finish(
                    action, "blocked", exc.code, reason=str(exc),
                    approved=approved, approval_id=approval_id,
                    wal_state="blocked",
                )
        try:
            outcome = self.actuator.act(
                action,
                target.element,
                target.point,
                width=target.width,
                height=target.height,
                approved=bool(approved),
                scope=target.scope,
                planned_context=target.planned_context,
                readback_spec=target.readback_spec,
            )
        except ActuationDenied as exc:
            return self._finish(
                action, "failed", "executor_unavailable", reason=str(exc),
                approved=approved, approval_id=approval_id,
                wal_state=self._settle(dispatch_key, "failed", "executor_unavailable"),
            )
        except TaskCancelled:
            self._settle_interrupted(dispatch_key, "cancelled")
            raise
        except Exception as exc:  # fail closed: an actuator error is an outcome
            return self._finish(
                action, "failed", "actuator_error",
                reason=f"actuator error: {type(exc).__name__}",
                approved=approved, approval_id=approval_id,
                wal_state=self._settle_interrupted(dispatch_key, "actuator_exception"),
            )

        status, code = self._map_status(outcome)
        reason = outcome.reason
        if code == "actuator_error":
            # A driver exception message may carry paths or secret values;
            # only the stable code crosses the boundary.
            reason = "actuator error"
        return self._finish(
            action, status, code, reason=reason,
            approved=approved, approval_id=approval_id,
            receipt_hash=getattr(outcome, "receipt_hash", ""),
            readback=getattr(outcome, "readback", None),
            identity=getattr(outcome, "identity", None),
            wal_state=self._settle(dispatch_key, status, code),
        )

    def _journals(self, action: Action) -> bool:
        """Journal only a real dispatch: dry-run and guidance send nothing."""
        return bool(
            self.journal is not None
            and self.actuator.mode in _LIVE_MODES
            and action.kind not in _GUIDANCE_KINDS
        )

    def _journal_refusal(self, action: Action,
                         context: "TaskContext") -> DispatchBlocked | None:
        if not self._journals(action):
            return None
        return self.journal.refusal(context.task_id, action)

    def _settle(self, key: str | None, status: str, code: str) -> str:
        """Settle the journal entry; a journal refusal never masks the outcome."""
        if key is None or self.journal is None:
            return ""
        return self.journal.settle(key, status, code).state

    def _settle_interrupted(self, key: str | None, code: str) -> str:
        if key is None or self.journal is None:
            return ""
        return self.journal.settle_interrupted(key, code).state

    def _consume_approval(self, action: Action, approval_id: str) -> str | None:
        """Consume one host token bound to ``action``; return a denial or None."""
        if self.approval_authority is None or self.approvals is None:
            return "no approval authority wired for this adapter"
        try:
            entry = self.approvals(approval_id)
        except Exception:
            return "unknown approval id"
        if entry is None:
            return "unknown approval id"
        _planned, token = entry
        if not isinstance(token, Approval):
            return "malformed approval"
        if action_hash(_planned) != action_hash(action):
            return "action mismatch"
        if not self.approval_authority.consume(action, token):
            return self.approval_authority.last_error or "rejected"
        return None

    def _target(self, action: Action, context: "TaskContext") -> ActuatorTarget | str:
        if self.targets is None:
            return ActuatorTarget()
        try:
            resolved = self.targets(action, context)
        except Exception as exc:
            return f"target resolver failed: {type(exc).__name__}"
        if resolved is None:
            return ActuatorTarget()
        if not isinstance(resolved, ActuatorTarget):
            return "target resolver returned an invalid target"
        return resolved

    @staticmethod
    def _map_status(outcome: Any) -> tuple[str, str]:
        status = str(getattr(outcome, "status", "") or "")
        if status == "executed":
            return "executed", "executed"
        if status == "dry_run":
            return "dry_run", "dry_run"
        if status == "needs_approval":
            return "needs_approval", "approval_required"
        if status == "blocked":
            code = _blocked_code(str(getattr(outcome, "reason", "")))
            # A device/executor error is a failure, not a safety block: the
            # task must fail with an explicit code and never be retried.
            if code in ("actuator_error", "executor_unavailable"):
                return "failed", code
            return "blocked", code
        if status in ("verify_failed", "identity_failed", "readback_failed"):
            return "failed", status
        return "failed", "unknown_actuator_status"

    def _finish(
        self,
        action: Action,
        status: str,
        reason_code: str,
        *,
        reason: str = "",
        approved: bool = False,
        approval_id: str | None = None,
        receipt_hash: str = "",
        readback: Any = None,
        identity: Any = None,
        wal_state: str = "",
    ) -> dict[str, Any]:
        """Receipt one adapter outcome (hashes only, never action text)."""
        digest = action_hash(action)
        result = {
            "status": status,
            "reason": reason,
            "reason_code": reason_code,
            "receipt_hash": receipt_hash,
        }
        if wal_state:
            result["wal_state"] = wal_state
        readback_ok = (bool(readback.ok) if readback is not None else None)
        identity_ok = (bool(identity.ok) if identity is not None else None)
        if readback is not None:
            result["readback_ok"] = readback_ok
            result["readback_reason"] = str(getattr(readback, "reason_code", ""))
            result["readback_attempts"] = int(getattr(readback, "attempts", 0) or 0)
        if identity is not None:
            result["identity_ok"] = identity_ok
            result["identity_reason"] = str(getattr(identity, "reason_code", ""))
        if self.receipts is not None:
            payload: dict[str, Any] = {
                "action_kind": action.kind,
                "action_hash": digest,
                "status": status,
                "reason_code": reason_code,
                "approved": bool(approved),
                "mode": self.actuator.mode.value,
                "actuator_receipt_hash": receipt_hash,
            }
            if approval_id:
                payload["approval_id"] = str(approval_id)
            if wal_state:
                payload["wal_state"] = wal_state
            if readback is not None:
                payload["readback_ok"] = readback_ok
                payload["readback_reason"] = str(getattr(readback, "reason_code", ""))
            if identity is not None:
                payload["identity_ok"] = identity_ok
                payload["identity_reason"] = str(getattr(identity, "reason_code", ""))
            self.receipts.append("task.actuator", payload)
        return result

    def capture(self, context: "TaskContext") -> bytes:
        if not self.live_capture:
            raise ScreenshotUnsupported(
                "screenshot_unsupported: ActuatorTaskAdapter cannot capture the screen; "
                "pass --live or set SAVVY_MODE=live, or inject an adapter with capture()"
            )
        from .mcp_live import LiveCaptureError, capture_live_png_bytes

        try:
            png_bytes, _meta = capture_live_png_bytes()
        except LiveCaptureError as exc:
            raise ScreenshotUnsupported(f"capture_unavailable: {exc}") from None
        return png_bytes


def build_task_adapter(kind: str, receipts: ReceiptLog, *,
                       live_capture: bool = False) -> ActuatorTaskAdapter:
    """Build the named task adapter: ``dry-run`` (default) or live ``actuator``.

    ``actuator`` selects the live ladder. Core injects no ``DeviceExecutor``,
    so approved writes fail closed with ``executor_unavailable`` instead of
    silently planning; an embedding product injects an executor itself.
    ``live_capture=True`` opts into real OS PNG capture via ``savvy.drivers.screen``.
    """
    if kind not in ("dry-run", "actuator"):
        raise ValueError(f"unknown task adapter {kind!r}")
    mode = ActuationMode.DRY_RUN if kind == "dry-run" else ActuationMode.DRIVE
    return ActuatorTaskAdapter(
        Actuator(receipts, mode=mode), receipts=receipts, live_capture=live_capture
    )


@dataclass
class _Task:
    task_id: str
    goal: str = ""
    state: TaskState = TaskState.PENDING
    created_at: float = 0.0
    updated_at: float = 0.0
    event_count: int = 0
    last_event_seq: int = -1
    pending_requests: set[str] = field(default_factory=set)
    answered_requests: set[str] = field(default_factory=set)
    action_count: int = 0
    screenshot_count: int = 0
    pending_inputs: dict[str, dict[str, Any]] = field(default_factory=dict)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    worker: threading.Thread | None = field(default=None, repr=False)


class TaskContext:
    """Handed to an adapter: cancellation plus input-request handshake."""

    def __init__(self, service: "TaskService", task_id: str, goal: str,
                 cancel_event: threading.Event, approved: bool = False) -> None:
        self._service = service
        self.task_id = task_id
        self.goal = goal
        self._cancel_event = cancel_event
        self.approved = bool(approved)

    @property
    def cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def wait_cancel(self, timeout: float | None = None) -> bool:
        return self._cancel_event.wait(timeout)

    def check_cancelled(self) -> None:
        if self.cancelled:
            raise TaskCancelled("task cancelled")

    def request_input(self, prompt: str) -> str:
        """Block until the operator answers a pending input request."""
        return self._service._request_input_wait(
            self.task_id, prompt, self._cancel_event
        )


def _parse_action_payload(payload: Any, *, what: str = "action") -> tuple[Action, str | None]:
    if not isinstance(payload, Mapping):
        raise InvalidAction(f"{what} must be a JSON object")
    if "action" in payload:
        unknown = set(payload) - {"action", "approval_id"}
        if unknown:
            raise InvalidAction(f"{what} has unknown fields: {sorted(unknown)}")
        inner = payload.get("action")
        embedded = payload.get("approval_id")
    else:
        unknown = set(payload) - {"kind", "text", "target", "approval_id"}
        if unknown:
            raise InvalidAction(f"{what} has unknown fields: {sorted(unknown)}")
        inner = {key: payload[key] for key in ("kind", "text", "target")
                 if key in payload}
        embedded = payload.get("approval_id")
    if not isinstance(inner, Mapping):
        raise InvalidAction(f"{what} must be a JSON object")
    unknown_inner = set(inner) - {"kind", "text", "target"}
    if unknown_inner:
        raise InvalidAction(f"{what} has unknown fields: {sorted(unknown_inner)}")
    kind = inner.get("kind")
    text = inner.get("text", "")
    target = inner.get("target", "")
    if not isinstance(kind, str) or not kind.strip():
        raise InvalidAction(f"{what} kind must be a non-empty string")
    if not isinstance(text, str):
        raise InvalidAction(f"{what} text must be a string")
    if not isinstance(target, str):
        raise InvalidAction(f"{what} target must be a string")
    if embedded is not None and not isinstance(embedded, str):
        raise InvalidAction("approval_id must be a string")
    return Action(kind=kind.strip(), text=text, target=target), embedded


def _parse_steps(steps: Any) -> list[tuple[Action, str | None]]:
    if steps is None:
        return []
    if not isinstance(steps, (list, tuple)):
        raise InvalidAction("steps must be a list of action objects")
    if len(steps) > MAX_STEPS:
        raise InvalidAction(f"steps exceeds the limit of {MAX_STEPS}")
    parsed: list[tuple[Action, str | None]] = []
    for index, raw in enumerate(steps):
        try:
            parsed.append(_parse_action_payload(raw, what=f"step {index}"))
        except InvalidAction as exc:
            raise InvalidAction(f"step {index}: {exc}") from None
    return parsed


def _validate_task_id(task_id: Any) -> str:
    if not isinstance(task_id, str) or not TASK_ID_RE.match(task_id):
        raise InvalidAction(
            "task_id must match [A-Za-z0-9_.-]{1,128}"
        )
    return task_id


def _validate_text(value: Any, what: str, max_chars: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidAction(f"{what} must be a non-empty string")
    if len(value) > max_chars:
        raise InvalidAction(f"{what} exceeds {max_chars} characters")
    return value


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _adapter_name(adapter: TaskAdapter) -> str:
    """Stable, secret-free label for the configured adapter."""
    if isinstance(adapter, ActuatorTaskAdapter):
        return "dry-run" if adapter.actuator.mode is ActuationMode.DRY_RUN else "actuator"
    if isinstance(adapter, NullTaskAdapter):
        return "null"
    return type(adapter).__name__


class TaskService:
    """Persistent task state machine + event log + receipts + approvals."""

    def __init__(
        self,
        state_dir: str | Path,
        *,
        adapter: TaskAdapter | None = None,
        adapter_kind: str = "dry-run",
        receipts: ReceiptLog | None = None,
        wal: JournaledDispatch | None = None,
        wal_probe: Callable[[JournalEntry], str] | None = None,
        approval_authority: ApprovalAuthority | None = None,
        approval_ttl_s: int = 120,
        clock: Callable[[], float] | None = None,
        recover_on_start: bool = True,
        max_events_per_task: int = DEFAULT_MAX_EVENTS_PER_TASK,
        max_terminal_tasks: int = DEFAULT_MAX_TERMINAL_TASKS,
        live_capture: bool = False,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.state_dir, 0o700)
        except OSError:
            pass
        self.events_path = self.state_dir / "events.jsonl"
        self.db_path = self.state_dir / "tasks.sqlite3"
        self.receipts_path = self.state_dir / "receipts.jsonl"
        self.wal_path = self.state_dir / "wal.jsonl"
        self.artifacts_dir = self.state_dir / "artifacts"
        self._clock = clock or time.time
        self._recover_on_start = bool(recover_on_start)
        try:
            self.persistence = TaskPersistence(
                self.db_path,
                clock=self._clock,
                max_events_per_task=max_events_per_task,
                max_terminal_tasks=max_terminal_tasks,
            )
        except StoreCorruptError as exc:
            wrapped = TaskStoreCorrupt(str(exc))
            wrapped.quarantine_path = exc.quarantine_path
            raise wrapped from None
        except PersistenceError as exc:
            raise TaskError(f"task store unavailable: {exc}") from None
        self.receipts = receipts if receipts is not None else ReceiptLog(self.receipts_path)
        self.artifacts = ArtifactStore(self.artifacts_dir)
        if adapter is None:
            adapter = build_task_adapter(
                adapter_kind, self.receipts, live_capture=live_capture
            )
        elif isinstance(adapter, ActuatorTaskAdapter) and adapter.receipts is None:
            # The service owns the receipt chain; an injected actuator adapter
            # must write its per-action receipt into the same chain.
            adapter.receipts = self.receipts
        try:
            self.journal = (wal if wal is not None
                            else JournaledDispatch.open(self.wal_path, probe=wal_probe))
        except JournalError as exc:
            self.persistence.close()
            raise TaskStoreCorrupt(f"dispatch journal unavailable: {exc}") from None
        if isinstance(adapter, ActuatorTaskAdapter) and adapter.journal is None:
            # The service owns the journal; an injected adapter must share it.
            adapter.journal = self.journal
        self.adapter = adapter
        self.adapter_name = _adapter_name(adapter)
        if approval_authority is None:
            try:
                secret = self.persistence.get_secret()
            except PersistenceError as exc:
                self.persistence.close()
                raise TaskStoreCorrupt(f"task store secret unavailable: {exc}") from None
            approval_authority = ApprovalAuthority(
                secret,
                ttl_s=approval_ttl_s,
                now=self._clock,
            )
        self.approval_authority = approval_authority
        # approval_id -> approval token (pending host capabilities).
        self._approvals: dict[str, Approval] = {}
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._tasks: dict[str, _Task] = {}
        # Set by close(): worker threads must stop touching the store once the
        # connection is released, or they raise on a closed store.
        self._closed = False
        try:
            self._load_tasks()
            self._load_approvals()
        except PersistenceError as exc:
            self.persistence.close()
            raise TaskStoreCorrupt(f"task store read failed: {exc}") from None
        self.wal_report: dict[str, Any] = {
            "applied": [], "replayable": [], "uncertain": [],
        }
        if self._recover_on_start:
            try:
                self.reconcile_wal()
            except TaskError:
                self.persistence.close()
                raise

    def reconcile_wal(self, probe: Callable[[JournalEntry], str] | None = None
                      ) -> dict[str, Any]:
        """Probe every unresolved dispatch and settle it before any replay.

        Fail closed: an entry the probe cannot resolve stays ``uncertain`` and
        its action key then refuses a second dispatch until a human clears it.
        Runs on start (``recover_on_start``) and on ``resume``.
        """
        with self._condition:
            try:
                report = self.journal.reconcile(probe)
            except JournalError as exc:
                raise TaskStoreCorrupt(
                    f"dispatch journal reconcile failed: {exc}") from None
            self.wal_report = report
            if not (report["applied"] or report["replayable"]
                    or report["uncertain"]):
                return report
            self._receipt("task.wal.reconcile", {
                "applied": len(report["applied"]),
                "replayable": len(report["replayable"]),
                "uncertain": len(report["uncertain"]),
            })
            for outcome, keys in (
                ("verified", report["applied"]),
                ("not_applied", report["replayable"]),
                ("needs_human", report["uncertain"]),
            ):
                for key in keys:
                    task = self._tasks.get(key.split(":", 1)[0])
                    if task is None:
                        continue
                    self._append_event(task, "wal.reconciled", {
                        "action_hash": key.split(":", 1)[-1],
                        "wal_state": outcome,
                        "reason_code": ("needs_human"
                                        if outcome == "needs_human" else "reconciled"),
                    })
            self._condition.notify_all()
            return report

    def close(self) -> None:
        """Stop worker threads, then release the store's SQLite handles.

        Order is the whole point: a worker that is mid-write when the connection
        closes used to leave a half-finished statement behind, and on Windows the
        still-open handle made the caller's directory unremovable
        (``[WinError 32]``). Cancel first, join with a *bounded* wait, then close.
        Idempotent, and safe to call from ``__exit__`` or a test cleanup.
        """
        with self._condition:
            if self._closed:
                return
            self._closed = True
            workers = [
                task.worker for task in self._tasks.values()
                if task.worker is not None
            ]
            for task in self._tasks.values():
                task.cancel_event.set()
            self._condition.notify_all()
        deadline = time.monotonic() + WORKER_JOIN_TIMEOUT_S
        for worker in workers:
            if not worker.is_alive():
                continue
            worker.join(timeout=max(0.0, deadline - time.monotonic()))
        self.persistence.close()

    def __enter__(self) -> "TaskService":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self) -> None:
        # Last-resort release so a caller that forgot close() cannot pin a
        # SQLite handle past its temporary directory's lifetime.
        try:
            if getattr(self, "persistence", None) is not None:
                self.persistence.close()
        except Exception:
            pass

    # -- persistence --------------------------------------------------------

    def _task_snapshot(self, task: _Task) -> dict[str, Any]:
        return {
            "task_id": task.task_id,
            "goal": task.goal,
            "state": task.state.value,
            "created_at": task.created_at,
            "updated_at": task.updated_at,
            "event_count": task.event_count,
            "last_event_seq": task.last_event_seq,
            "pending_requests": sorted(task.pending_requests),
            "answered_requests": sorted(task.answered_requests),
            "pending_inputs": {
                key: dict(value) for key, value in task.pending_inputs.items()
            },
            "action_count": task.action_count,
            "screenshot_count": task.screenshot_count,
        }

    def _load_tasks(self) -> None:
        try:
            rows = self.persistence.load_tasks()
        except PersistenceError as exc:
            raise TaskStoreCorrupt(str(exc)) from None
        for row in rows:
            try:
                state = TaskState(str(row["state"]))
            except ValueError:
                raise TaskStoreCorrupt(
                    f"task {row.get('task_id')!r} has invalid state {row.get('state')!r}"
                ) from None
            task = _Task(
                task_id=str(row["task_id"]),
                goal=str(row.get("goal") or ""),
                state=state,
                created_at=float(row.get("created_at") or 0.0),
                updated_at=float(row.get("updated_at") or 0.0),
                event_count=int(row.get("event_count") or 0),
                last_event_seq=int(row.get("last_event_seq", -1)),
                pending_requests=set(row.get("pending_requests") or ()),
                answered_requests=set(row.get("answered_requests") or ()),
                action_count=int(row.get("action_count") or 0),
                screenshot_count=int(row.get("screenshot_count") or 0),
                pending_inputs={
                    str(key): dict(value) if isinstance(value, Mapping) else {"value": value}
                    for key, value in dict(row.get("pending_inputs") or {}).items()
                },
            )
            self._tasks[task.task_id] = task
            if (self._recover_on_start
                    and task.state not in TERMINAL_STATES
                    and task.state is not TaskState.PAUSED):
                self._recover_paused(task)

    def _recover_paused(self, task: _Task) -> None:
        """Reload a non-terminal task as paused; never resume execution."""
        old_state = task.state
        task.state = TaskState.PAUSED
        timestamp = self._clock()
        event_data = {
            "state": TaskState.PAUSED.value,
            "previous_state": old_state.value,
            "reason_code": "server_restart",
            "recovered": True,
        }
        try:
            record = self.persistence.apply_transition(
                task.task_id,
                old_state.value,
                TaskState.PAUSED.value,
                "recover",
                "task.paused",
                event_data,
                reason_code="server_restart",
                event_id=(
                    f"recover:{task.task_id}:{task.last_event_seq}:{old_state.value}"
                ),
                ts=timestamp,
                task_snapshot=self._task_snapshot(task),
            )
        except PersistenceError as exc:
            task.state = old_state
            raise TaskStoreCorrupt(f"task recovery failed: {exc}") from exc
        except BaseException:
            task.state = old_state
            raise
        seq = int(record["seq"])
        task.event_count = max(task.event_count + 1, seq + 1)
        task.last_event_seq = max(task.last_event_seq, seq)
        task.updated_at = float(record["ts"])
        self._receipt("task.lifecycle", {
            "task_id": task.task_id,
            "event_seq": seq,
            "transition": "recover",
            "state": TaskState.PAUSED.value,
            "reason_code": "server_restart",
        })

    def _load_approvals(self) -> None:
        for row in self.persistence.pending_approvals():
            try:
                token = Approval(
                    action_hash=str(row["action_hash"]),
                    expires_at=float(row["expires_at"]),
                    nonce=str(row["nonce"]),
                    signature=str(row["signature"]),
                    source=str(row["source"] or "human"),
                )
            except ValueError:
                continue
            self._approvals[str(row["approval_id"])] = token

    # -- event + receipt helpers -------------------------------------------

    def _append_event(
        self,
        task: _Task,
        kind: str,
        data: Mapping[str, Any],
        *,
        event_id: str | None = None,
        ts: float | None = None,
    ) -> dict[str, Any]:
        """Append an event; caller holds the lock."""
        timestamp = self._clock() if ts is None else ts
        try:
            record, created = self.persistence.append_event(
                task.task_id,
                kind,
                data,
                event_id=event_id,
                ts=timestamp,
                task_snapshot=self._task_snapshot(task),
                return_created=True,
            )
        except EventConflictError as exc:
            raise EventConflict(str(exc)) from None
        except PersistenceError as exc:
            raise TaskError(f"task store write failed: {exc}") from None
        if created:
            seq = int(record["seq"])
            task.event_count = max(task.event_count + 1, seq + 1)
            task.last_event_seq = max(task.last_event_seq, seq)
            task.updated_at = float(record["ts"])
        return record

    def _receipt(self, kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self.receipts.append(kind, dict(payload))

    def _lifecycle(self, task: _Task, event: str, data: Mapping[str, Any] | None = None) -> None:
        """Append a transition event + receipt; caller validates transition."""
        old_state = task.state
        next_state = transition_state(old_state, event)
        task.state = next_state
        payload = {"state": next_state.value}
        if data:
            payload.update(data)
        event_data: dict[str, Any] = {"state": next_state.value}
        if data:
            event_data.update(data)
        timestamp = self._clock()
        try:
            event_record = self.persistence.apply_transition(
                task.task_id,
                old_state.value,
                next_state.value,
                event,
                _EVENT_FOR_TRANSITION[event],
                event_data,
                reason_code=str((data or {}).get("reason_code") or ""),
                ts=timestamp,
                task_snapshot=self._task_snapshot(task),
            )
        except EventConflictError as exc:
            task.state = old_state
            raise EventConflict(str(exc)) from None
        except PersistenceError as exc:
            task.state = old_state
            raise TaskError(f"task store write failed: {exc}") from None
        except BaseException:
            task.state = old_state
            raise
        seq = int(event_record["seq"])
        task.event_count = max(task.event_count + 1, seq + 1)
        task.last_event_seq = max(task.last_event_seq, seq)
        task.updated_at = float(event_record["ts"])
        receipt_payload = {
            "task_id": task.task_id,
            "event_seq": seq,
            "transition": event,
            "state": task.state.value,
        }
        for key in ("reason_code",):
            if payload.get(key):
                receipt_payload[key] = str(payload[key])
        self._receipt("task.lifecycle", receipt_payload)

    # -- task lookup --------------------------------------------------------

    def _resolve_task(self, task_id: str | None) -> _Task:
        if task_id is None:
            if not self._tasks:
                raise TaskNotFound("no tasks exist")
            return list(self._tasks.values())[-1]
        if not isinstance(task_id, str) or not task_id.strip():
            raise InvalidAction("task_id must be a non-empty string")
        task = self._tasks.get(task_id)
        if task is None:
            raise TaskNotFound(f"no task {task_id!r}")
        return task

    def status(self, task_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            task = self._resolve_task(task_id)
            return self._status_dict(task)

    def _status_dict(self, task: _Task) -> dict[str, Any]:
        return {
            "task_id": task.task_id,
            "state": task.state.value,
            "status": task.state.value,
            "goal": task.goal,
            "created_at": task.created_at,
            "updated_at": task.updated_at,
            "event_count": task.event_count,
            "event_seq": task.last_event_seq,
            "pending_requests": sorted(task.pending_requests),
            "answered_requests": sorted(task.answered_requests),
            "action_count": task.action_count,
            "screenshot_count": task.screenshot_count,
            "adapter": self.adapter_name,
        }

    def list_tasks(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._status_dict(task) for task in self._tasks.values()]

    # -- lifecycle verbs ----------------------------------------------------

    def start_task(
        self,
        goal: str = "",
        *,
        task_id: str | None = None,
        steps: Any = None,
        wait: bool = False,
    ) -> dict[str, Any]:
        """Create and start a task. With ``steps`` and ``wait=True`` run them now."""
        if not isinstance(goal, str):
            raise InvalidAction("goal must be a string")
        safe_goal = redact_for_model(goal)[:MAX_GOAL_CHARS]
        parsed_steps = _parse_steps(steps) if steps is not None else None
        if task_id is not None:
            task_id = _validate_task_id(task_id)
        explicit_id = task_id is not None
        with self._condition:
            if explicit_id and task_id in self._tasks:
                raise TaskExists(f"task {task_id!r} already exists")
            counter = len(self._tasks) + 1
            created_at = self._clock()
            created_payload = {
                "goal": safe_goal,
                "step_count": len(parsed_steps or []),
            }
            while True:
                if explicit_id:
                    candidate = task_id
                else:
                    candidate = f"task-{counter}"
                    while candidate in self._tasks:
                        counter += 1
                        candidate = f"task-{counter}"
                task = _Task(
                    task_id=candidate,
                    goal=safe_goal,
                    created_at=created_at,
                    updated_at=created_at,
                )
                try:
                    created = self.persistence.create_task(
                        self._task_snapshot(task),
                        "task.created",
                        created_payload,
                        ts=created_at,
                    )
                    task_id = candidate
                    break
                except TaskAlreadyExistsError:
                    if explicit_id:
                        raise TaskExists(f"task {candidate!r} already exists") from None
                    counter += 1
                except PersistenceError as exc:
                    raise TaskError(f"task store write failed: {exc}") from None
            self._tasks[task_id] = task
            task.created_at = float(created["ts"])
            task.event_count = max(task.event_count + 1, int(created["seq"]) + 1)
            task.last_event_seq = max(task.last_event_seq, int(created["seq"]))
            task.updated_at = float(created["ts"])
            self._receipt("task.lifecycle", {
                "task_id": task_id,
                "event_seq": int(created["seq"]),
                "transition": "create",
                "state": "pending",
                "step_count": len(parsed_steps or []),
            })
            self._lifecycle(task, "start")
            if parsed_steps is not None and len(parsed_steps) == 0:
                self._lifecycle(task, "complete")
            elif parsed_steps and not wait:
                worker = threading.Thread(
                    target=self._run_steps,
                    args=(task.task_id, parsed_steps),
                    name=f"savvy-task-{task_id}",
                    daemon=True,
                )
                task.worker = worker
                worker.start()
            self._condition.notify_all()
            task_id_created = task.task_id
        if parsed_steps and wait:
            self._run_steps(task_id_created, parsed_steps)
        with self._condition:
            task = self._resolve_task(task_id_created)
            return self._status_dict(task)

    def pause(self, task_id: str | None = None) -> dict[str, Any]:
        with self._condition:
            task = self._resolve_task(task_id)
            self._lifecycle(task, "pause")
            self._condition.notify_all()
            return self._status_dict(task)

    def resume(self, task_id: str | None = None) -> dict[str, Any]:
        with self._condition:
            task = self._resolve_task(task_id)
            # Resume is a replay: unresolved dispatches must be settled first.
            self.reconcile_wal()
            self._lifecycle(task, "resume")
            self._condition.notify_all()
            return self._status_dict(task)

    def stop(self, task_id: str | None = None) -> dict[str, Any]:
        """Cancel a pending/running/paused task; cooperative for in-flight steps."""
        with self._condition:
            task = self._resolve_task(task_id)
            self._lifecycle(task, "stop", {"reason_code": "cancelled"})
            task.cancel_event.set()
            self._condition.notify_all()
            return self._status_dict(task)

    # -- operator controls --------------------------------------------------

    def inject(self, task_id: str | None, message: str) -> dict[str, Any]:
        message = _validate_text(message, "message", MAX_MESSAGE_CHARS)
        with self._condition:
            task = self._resolve_task(task_id)
            if task.state not in LIVE_STATES:
                raise InvalidTransition(
                    f"cannot inject into task {task.task_id!r} in state {task.state.value!r}"
                )
            event = self._append_event(task, "task.injected", {"message": message})
            self._condition.notify_all()
            return {
                "task_id": task.task_id,
                "state": task.state.value,
                "status": task.state.value,
                "event": event,
            }

    def request_input(self, task_id: str | None, prompt: str) -> str:
        """Open a pending input request (adapter or host); returns request_id."""
        prompt = _validate_text(prompt, "prompt", MAX_MESSAGE_CHARS)
        with self._condition:
            task = self._resolve_task(task_id)
            if task.state not in LIVE_STATES:
                raise InvalidTransition(
                    f"cannot request input from task {task.task_id!r} "
                    f"in state {task.state.value!r}"
                )
            request_id = self._next_request_id(task)
            safe_prompt = redact_for_model(prompt)[:MAX_MESSAGE_CHARS]
            task.pending_requests.add(request_id)
            task.pending_inputs[request_id] = {
                "prompt": safe_prompt,
                "response": None,
            }
            self._append_event(task, "task.input_requested", {
                "request_id": request_id,
                "prompt": safe_prompt,
            })
            self._condition.notify_all()
            return request_id

    def _next_request_id(self, task: _Task) -> str:
        used = set(task.pending_requests) | set(task.answered_requests)
        counter = len(used) + 1
        while f"req-{counter}" in used:
            counter += 1
        return f"req-{counter}"

    def respond(self, task_id: str | None, request_id: str | None,
                message: str) -> dict[str, Any]:
        message = _validate_text(message, "message", MAX_MESSAGE_CHARS)
        with self._condition:
            task = self._resolve_task(task_id)
            if task.state not in LIVE_STATES:
                raise InvalidTransition(
                    f"cannot respond for task {task.task_id!r} "
                    f"in state {task.state.value!r}"
                )
            if request_id is None or request_id == "":
                pending = sorted(task.pending_requests)
                if len(pending) != 1:
                    raise UnknownRequest(
                        "request_id is required when there is not exactly one pending request"
                    )
                request_id = pending[0]
            if not isinstance(request_id, str):
                raise InvalidAction("request_id must be a string")
            if request_id in task.answered_requests:
                raise RequestAlreadyAnswered(
                    f"request {request_id!r} was already answered"
                )
            if request_id not in task.pending_requests:
                raise UnknownRequest(f"no pending input request {request_id!r}")
            safe_message = redact_for_model(message)[:MAX_MESSAGE_CHARS]
            task.pending_requests.discard(request_id)
            task.answered_requests.add(request_id)
            entry = task.pending_inputs.get(request_id)
            if entry is not None:
                entry["response"] = safe_message
            event = self._append_event(task, "task.responded", {
                "request_id": request_id,
                "message": safe_message,
            })
            self._condition.notify_all()
            return {
                "task_id": task.task_id,
                "state": task.state.value,
                "status": task.state.value,
                "request_id": request_id,
                "event": event,
            }

    # -- input wait used by adapters ---------------------------------------

    def _request_input_wait(self, task_id: str, prompt: str,
                            cancel_event: threading.Event) -> str:
        request_id = self.request_input(task_id, prompt)
        with self._condition:
            while True:
                if cancel_event.is_set():
                    raise TaskCancelled("task cancelled while awaiting input")
                task = self._tasks.get(task_id)
                if task is None or task.state in TERMINAL_STATES:
                    raise TaskCancelled("task stopped while awaiting input")
                entry = task.pending_inputs.get(request_id)
                if entry is not None and entry.get("response") is not None:
                    return str(entry["response"])
                self._condition.wait(timeout=0.5)

    # -- approval authority -------------------------------------------------

    def issue_approval(
        self,
        action_payload: Any,
        *,
        task_id: str | None = None,
        source: str = "human",
        approval_id: str | None = None,
        actor: str | None = None,
    ) -> dict[str, Any]:
        """Mint a single-use approval id bound to the exact action (host only).

        Passing an explicit ``approval_id`` makes the decision idempotent: a
        replay for the same action returns the stored result unchanged and
        writes no duplicate row or event. A changed action hash is refused.
        """
        action, _embedded = _parse_action_payload(action_payload)
        risk, decision, reason = classify(action)
        if decision is GateDecision.BLOCK:
            raise GateBlocked(f"gate block: {reason}")
        digest = action_hash(action)
        if approval_id is not None:
            if not isinstance(approval_id, str) or not approval_id.strip() \
                    or len(approval_id.strip()) > 128:
                raise InvalidAction("approval_id must be a non-empty string up to 128 chars")
            approval_id = approval_id.strip()
            if not approval_id.startswith("ap-"):
                raise InvalidAction("approval_id must start with 'ap-'")
        if actor is not None:
            if not isinstance(actor, str) or not actor.strip():
                raise InvalidAction("actor must be a non-empty string")
            actor = actor.strip()
        with self._condition:
            if task_id is not None:
                self._resolve_task(task_id)
            if approval_id is not None:
                existing = self.persistence.get_approval(approval_id)
                if existing is not None:
                    if existing["action_hash"] != digest:
                        raise ApprovalDenied("approval rejected: action mismatch")
                    if existing["decision"] != "approved":
                        raise ApprovalDenied("approval rejected: approval already denied")
                    stored = existing.get("result")
                    if stored:
                        return stored
            try:
                token = self.approval_authority.issue(action, source=source)
            except PermissionError as exc:
                raise ApprovalDenied(str(exc)) from None
            except ValueError as exc:
                raise ApprovalDenied(str(exc)) from None
            if approval_id is None:
                while True:
                    candidate = "ap-" + secrets.token_hex(8)
                    if self.persistence.get_approval(candidate) is None:
                        approval_id = candidate
                        break
            timestamp = self._clock()
            effective_actor = actor or token.source
            payload: dict[str, Any] = {
                "approval_id": approval_id,
                "task_id": task_id,
                "action_hash": token.action_hash,
                "decision": "approved",
                "actor": effective_actor,
                "risk": risk.value,
                "gate_decision": decision.value,
                "expires_at": token.expires_at,
                "source": token.source,
                "timestamp": timestamp,
            }
            if task_id is not None:
                task = self._resolve_task(task_id)
                event = self._append_event(task, "approval.issued", {
                    "approval_id": approval_id,
                    "action_hash": token.action_hash,
                    "risk": risk.value,
                    "expires_at": token.expires_at,
                }, event_id=f"approval.issued:{approval_id}", ts=timestamp)
                payload["event"] = event
                self._receipt("task.approval", {
                    "task_id": task.task_id,
                    "decision": "issued",
                    "action_hash": token.action_hash,
                    "risk": risk.value,
                })
            try:
                stored, created = self.persistence.record_decision(
                    approval_id,
                    task_id=task_id,
                    action_hash=token.action_hash,
                    decision="approved",
                    actor=effective_actor,
                    ts=timestamp,
                    risk=risk.value,
                    expires_at=token.expires_at,
                    nonce=token.nonce,
                    signature=token.signature,
                    source=token.source,
                    result=payload,
                )
            except ApprovalActionMismatchError:
                raise ApprovalDenied("approval rejected: action mismatch") from None
            except ApprovalConflictError:
                raise ApprovalDenied("approval rejected: approval already decided") from None
            except PersistenceError as exc:
                raise TaskError(f"task store write failed: {exc}") from None
            if not created:
                return stored
            self._approvals[approval_id] = token
            self._condition.notify_all()
            return payload

    def decide_approval(
        self,
        approval_id: str,
        decision: str,
        *,
        action_payload: Any = None,
        actor: str = "human",
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Record a human approval decision idempotently.

        ``decision`` is ``"approved"`` or ``"denied"``. Replaying the same
        decision returns the stored result; a changed action or conflicting
        decision is refused.
        """
        if decision not in ("approved", "denied"):
            raise InvalidAction("decision must be 'approved' or 'denied'")
        if not isinstance(approval_id, str) or not approval_id.strip() \
                or len(approval_id.strip()) > 128:
            raise InvalidAction("approval_id must be a non-empty string up to 128 chars")
        approval_id = approval_id.strip()
        if not approval_id.startswith("ap-"):
            raise InvalidAction("approval_id must start with 'ap-'")
        if not isinstance(actor, str) or not actor.strip():
            raise InvalidAction("actor must be a non-empty string")
        actor = actor.strip()
        if decision == "approved":
            if action_payload is None:
                existing = self.approval_record(approval_id)
                if existing is not None:
                    if existing["decision"] != "approved":
                        raise ApprovalDenied("approval rejected: approval already denied")
                    return existing.get("result") or {}
                raise InvalidAction("action_payload is required for a new approval")
            return self.issue_approval(
                action_payload,
                task_id=task_id,
                source=actor if actor in ("human", "injected", "default", "timeout") else "human",
                approval_id=approval_id,
                actor=actor,
            )
        if action_payload is None:
            existing = self.approval_record(approval_id)
            if existing is not None:
                if existing["decision"] != "denied":
                    raise ApprovalDenied("approval rejected: approval already approved")
                return existing.get("result") or {}
            raise InvalidAction("action_payload is required for a new approval decision")
        action, _embedded = _parse_action_payload(action_payload)
        risk, gate_decision, reason = classify(action)
        if gate_decision is GateDecision.BLOCK:
            raise GateBlocked(f"gate block: {reason}")
        digest = action_hash(action)
        with self._condition:
            if task_id is not None:
                self._resolve_task(task_id)
            existing = self.persistence.get_approval(approval_id)
            if existing is not None:
                if existing["action_hash"] != digest:
                    raise ApprovalDenied("approval rejected: action mismatch")
                if existing["decision"] != "denied":
                    raise ApprovalDenied("approval rejected: approval already approved")
                return existing.get("result") or {}
            timestamp = self._clock()
            payload: dict[str, Any] = {
                "approval_id": approval_id,
                "task_id": task_id,
                "action_hash": digest,
                "decision": "denied",
                "actor": actor,
                "risk": risk.value,
                "timestamp": timestamp,
            }
            if task_id is not None:
                task = self._resolve_task(task_id)
                event = self._append_event(task, "approval.denied", {
                    "approval_id": approval_id,
                    "action_kind": action.kind,
                    "action_hash": digest,
                    "risk": risk.value,
                    "reason_code": "approval_denied",
                    "reason": "approval denied",
                }, event_id=f"approval.denied:{approval_id}", ts=timestamp)
                payload["event"] = event
                self._receipt("task.approval", {
                    "task_id": task.task_id,
                    "decision": "denied",
                    "action_hash": digest,
                    "risk": risk.value,
                    "reason_code": "approval_denied",
                })
            try:
                stored, created = self.persistence.record_decision(
                    approval_id,
                    task_id=task_id,
                    action_hash=digest,
                    decision="denied",
                    actor=actor,
                    ts=timestamp,
                    risk=risk.value,
                    expires_at=timestamp,
                    source=actor,
                    result=payload,
                )
            except ApprovalActionMismatchError:
                raise ApprovalDenied("approval rejected: action mismatch") from None
            except ApprovalConflictError:
                raise ApprovalDenied("approval rejected: approval already decided") from None
            except PersistenceError as exc:
                raise TaskError(f"task store write failed: {exc}") from None
            if not created:
                return stored
            self._condition.notify_all()
            return payload

    def consume_approval(self, action: Action, approval_id: str, *,
                         actor: str = "operator") -> str | None:
        """Consume one single-use approval token bound to ``action``.

        For dispatches that do not belong to a task (the operator takeover
        inject path). Returns ``None`` when the token was valid and burned,
        otherwise a short fail-closed denial reason.
        """
        if not isinstance(action, Action):
            return "action must be an Action"
        if not isinstance(approval_id, str) or not approval_id.strip():
            return "approval id required"
        approval_id = approval_id.strip()
        digest = action_hash(action)
        with self._condition:
            token = self._approvals.get(approval_id)
            if token is None:
                try:
                    row = self.persistence.get_approval(approval_id)
                except PersistenceError:
                    return "approval store unavailable"
                if row is None:
                    return "unknown approval id"
                if row["consumed_at"] is not None:
                    return "already used"
                if row["decision"] != "approved":
                    return "approval denied"
                if row["action_hash"] != digest:
                    return "action mismatch"
                try:
                    token = Approval(
                        action_hash=str(row["action_hash"]),
                        expires_at=float(row["expires_at"]),
                        nonce=str(row["nonce"]),
                        signature=str(row["signature"]),
                        source=str(row["source"] or "human"),
                    )
                except ValueError:
                    return "malformed approval"
                self._approvals[approval_id] = token
            if not self.approval_authority.consume(action, token):
                detail = self.approval_authority.last_error or "rejected"
                if detail == "already used":
                    self._approvals.pop(approval_id, None)
                return detail
            try:
                consumed = self.persistence.consume_approval(
                    approval_id, digest, actor=actor
                )
            except PersistenceError:
                self._approvals.pop(approval_id, None)
                return "approval store unavailable"
            self._approvals.pop(approval_id, None)
            if consumed.get("status") != "ok":
                return str(consumed.get("reason") or "rejected")
            self._receipt("task.approval", {
                "decision": "granted",
                "action_hash": digest,
                "actor": actor,
                "surface": "operator",
            })
            return None

    def approval_record(self, approval_id: str) -> dict[str, Any] | None:
        with self._condition:
            return self.persistence.get_approval(approval_id)

    def list_approvals(self, task_id: str | None = None) -> list[dict[str, Any]]:
        with self._condition:
            return self.persistence.approvals(task_id)

    def approval_decisions(self, approval_id: str | None = None) -> list[dict[str, Any]]:
        with self._condition:
            return self.persistence.decision_log(approval_id)

    def transitions(self, task_id: str | None = None) -> list[dict[str, Any]]:
        with self._condition:
            return self.persistence.transitions(task_id)

    def prune(
        self,
        *,
        max_events_per_task: int | None = None,
        max_terminal_tasks: int | None = None,
    ) -> dict[str, int]:
        with self._condition:
            try:
                result = self.persistence.prune(
                    max_events_per_task=max_events_per_task,
                    max_terminal_tasks=max_terminal_tasks,
                )
                remaining = {
                    row["task_id"] for row in self.persistence.load_tasks()
                }
            except PersistenceError as exc:
                raise TaskError(f"task store write failed: {exc}") from None
            for task_id in list(self._tasks):
                if task_id not in remaining:
                    task = self._tasks[task_id]
                    if task.worker is not None and task.worker.is_alive():
                        continue
                    self._tasks.pop(task_id, None)
            return result

    def append_event(
        self,
        task_id: str | None,
        kind: str,
        data: Mapping[str, Any],
        *,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        """Append one task event idempotently; caller may supply ``event_id``."""
        if not isinstance(kind, str) or not kind.strip():
            raise InvalidAction("kind must be a non-empty string")
        if not isinstance(data, Mapping):
            raise InvalidAction("event data must be a JSON object")
        with self._condition:
            task = self._resolve_task(task_id)
            try:
                record = self._append_event(task, kind, data, event_id=event_id)
            except ValueError as exc:
                raise InvalidAction(str(exc)) from None
            self._condition.notify_all()
            return record

    # -- actions ------------------------------------------------------------

    def submit_action(
        self,
        task_id: str | None,
        action_payload: Any,
        *,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Gate, approval-check and adapt one action for a running task."""
        action, embedded_approval = _parse_action_payload(action_payload)
        if approval_id is not None and embedded_approval is not None \
                and approval_id != embedded_approval:
            raise InvalidAction("approval_id conflicts with the action payload")
        if approval_id is None:
            approval_id = embedded_approval
        if approval_id is not None and (not isinstance(approval_id, str)
                                        or not approval_id.strip()):
            raise InvalidAction("approval_id must be a non-empty string")
        with self._condition:
            task = self._resolve_task(task_id)
            if task.state is not TaskState.RUNNING:
                raise InvalidTransition(
                    f"cannot submit an action to task {task.task_id!r} "
                    f"in state {task.state.value!r}"
                )
            task_id = task.task_id
        return self._execute_action(task_id, action, approval_id=approval_id)

    def _execute_action(
        self,
        task_id: str,
        action: Action,
        *,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        digest = action_hash(action)
        with self._condition:
            task = self._resolve_task(task_id)
            if task.state is not TaskState.RUNNING:
                raise InvalidTransition(
                    f"cannot execute an action for task {task_id!r} "
                    f"in state {task.state.value!r}"
                )
            risk, decision, gate_reason = classify(action)
            task.action_count += 1
            if decision is GateDecision.BLOCK:
                event = self._append_event(task, "action.blocked", {
                    "action_kind": action.kind,
                    "action_hash": digest,
                    "risk": risk.value,
                    "reason_code": "gate_block",
                    "reason": redact_for_model(gate_reason)[:512],
                })
                self._receipt("task.action", {
                    "task_id": task.task_id,
                    "action_kind": action.kind,
                    "action_hash": digest,
                    "status": "blocked",
                    "reason_code": "gate_block",
                })
                self._fail_if_running(task, "gate_block")
                self._condition.notify_all()
                return {
                    "task_id": task.task_id,
                    "state": task.state.value,
                    "status": "blocked",
                    "code": "gate_block",
                    "reason_code": "gate_block",
                    "reason": redact_for_model(gate_reason),
                    "action_hash": digest,
                    "action_kind": action.kind,
                    "event": event,
                }

            # Mutating (write/spend/destructive) actions need a host approval id.
            mutating = risk is not Risk.READ or decision is GateDecision.CONFIRM
            approved = False
            if mutating:
                if not approval_id:
                    reason = (
                        "approval id required for destructive/send/spend action"
                        if decision is GateDecision.CONFIRM
                        else "approval id required for mutating action"
                    )
                    event = self._append_event(task, "approval.required", {
                        "action_kind": action.kind,
                        "action_hash": digest,
                        "risk": risk.value,
                        "reason_code": "approval_required",
                    })
                    self._receipt("task.approval", {
                        "task_id": task.task_id,
                        "decision": "required",
                        "action_hash": digest,
                        "risk": risk.value,
                        "reason_code": "approval_required",
                    })
                    self._condition.notify_all()
                    return {
                        "task_id": task.task_id,
                        "state": task.state.value,
                        "status": "needs_approval",
                        "code": "approval_required",
                        "reason_code": "approval_required",
                        "reason": reason,
                        "action_hash": digest,
                        "action_kind": action.kind,
                        "risk": risk.value,
                        "event": event,
                    }
                token = self._approvals.get(approval_id)
                if token is None:
                    try:
                        row = self.persistence.get_approval(approval_id)
                    except PersistenceError as exc:
                        raise TaskError(f"task store read failed: {exc}") from None
                    if row is None:
                        return self._deny_approval(
                            task, action, digest, risk, approval_id,
                            "unknown approval id",
                        )
                    if row["consumed_at"] is not None:
                        return self._deny_approval(
                            task, action, digest, risk, approval_id,
                            "already used",
                        )
                    if row["decision"] != "approved":
                        return self._deny_approval(
                            task, action, digest, risk, approval_id,
                            "approval denied",
                        )
                    if row["action_hash"] != digest:
                        return self._deny_approval(
                            task, action, digest, risk, approval_id,
                            "action mismatch",
                        )
                    try:
                        token = Approval(
                            action_hash=str(row["action_hash"]),
                            expires_at=float(row["expires_at"]),
                            nonce=str(row["nonce"]),
                            signature=str(row["signature"]),
                            source=str(row["source"] or "human"),
                        )
                    except ValueError:
                        return self._deny_approval(
                            task, action, digest, risk, approval_id,
                            "malformed approval",
                        )
                    self._approvals[approval_id] = token
                if not self.approval_authority.consume(action, token):
                    detail = self.approval_authority.last_error or "rejected"
                    if detail == "already used":
                        self._approvals.pop(approval_id, None)
                    return self._deny_approval(
                        task, action, digest, risk, approval_id, detail,
                    )
                try:
                    consumed = self.persistence.consume_approval(
                        approval_id, digest, actor="system"
                    )
                except PersistenceError as exc:
                    self._approvals.pop(approval_id, None)
                    raise TaskError(f"task store write failed: {exc}") from None
                if consumed.get("status") != "ok":
                    self._approvals.pop(approval_id, None)
                    return self._deny_approval(
                        task, action, digest, risk, approval_id,
                        str(consumed.get("reason") or "rejected"),
                    )
                self._approvals.pop(approval_id, None)
                approved = True
                self._append_event(task, "approval.granted", {
                    "approval_id": approval_id,
                    "action_hash": digest,
                    "risk": risk.value,
                })
                self._receipt("task.approval", {
                    "task_id": task.task_id,
                    "decision": "granted",
                    "action_hash": digest,
                    "risk": risk.value,
                })

            self._append_event(task, "action.started", {
                "action_kind": action.kind,
                "action_hash": digest,
                "risk": risk.value,
                "approved": bool(approved),
                "adapter": self.adapter_name,
            })
            goal = task.goal
            cancel_event = task.cancel_event
            context = TaskContext(
                self, task.task_id, goal, cancel_event, approved=approved
            )

        # Adapter executes outside the lock so pause/stop/inject can proceed.
        adapter_error: BaseException | None = None
        raw_result: Any = None
        try:
            execute = getattr(self.adapter, "execute", None)
            if not callable(execute):
                raise UnsupportedAction(
                    "unsupported_action: configured adapter has no execute()"
                )
            raw_result = execute(action, context, approved=approved)
        except TaskCancelled:
            adapter_error = TaskCancelled("task cancelled")
        except TaskError as exc:
            adapter_error = exc
        except Exception as exc:  # fail closed: an adapter error is an outcome
            adapter_error = TaskError(f"adapter error: {type(exc).__name__}")

        with self._condition:
            task = self._resolve_task(task_id)
            if adapter_error is not None:
                if isinstance(adapter_error, TaskCancelled):
                    status = "cancelled"
                    reason_code = "cancelled"
                    reason = "task cancelled"
                elif isinstance(adapter_error, UnsupportedAction):
                    status = "unsupported"
                    reason_code = adapter_error.code
                    reason = str(adapter_error)
                else:
                    status = "failed"
                    reason_code = getattr(adapter_error, "code", "adapter_error")
                    reason = str(adapter_error)
                event = self._append_event(task, "action.result", {
                    "action_kind": action.kind,
                    "action_hash": digest,
                    "status": status,
                    "outcome": _outcome_label(status),
                    "reason_code": reason_code,
                    "reason": redact_for_model(reason)[:512],
                })
                self._receipt("task.action", {
                    "task_id": task.task_id,
                    "action_kind": action.kind,
                    "action_hash": digest,
                    "status": status,
                    "outcome": _outcome_label(status),
                    "reason_code": reason_code,
                })
                if status in ("failed", "unsupported"):
                    self._fail_if_running(task, reason_code)
                self._condition.notify_all()
                return {
                    "task_id": task.task_id,
                    "state": task.state.value,
                    "status": status,
                    "code": reason_code,
                    "reason_code": reason_code,
                    "reason": redact_for_model(reason),
                    "action_hash": digest,
                    "action_kind": action.kind,
                    "event": event,
                }

            try:
                result = _normalize_result(raw_result)
            except TaskError as exc:
                result = AdapterResult(
                    status="failed", reason=str(exc), reason_code="adapter_invalid_reply"
                )

            stored_artifacts: list[dict[str, Any]] = []
            for raw_artifact in result.artifacts:
                data = raw_artifact.get("data")
                if isinstance(data, (bytes, bytearray)):
                    media_type = str(raw_artifact.get("media_type") or "application/octet-stream")
                    kind = ("screenshot"
                            if media_type.startswith("image/") else "artifact")
                    name = str(raw_artifact.get("name") or kind)
                    try:
                        stored_artifacts.append(
                            self._store_artifact_locked(
                                task, bytes(data), media_type=media_type,
                                kind=kind, name=name,
                            )
                        )
                    except TaskError as exc:
                        result = AdapterResult(
                            status="failed", reason=str(exc),
                            reason_code=exc.code,
                        )
                        break

            reason_code = result.reason_code or result.status
            if result.status == "needs_approval" and not result.reason_code:
                reason_code = "approval_required"
            event_data: dict[str, Any] = {
                "action_kind": action.kind,
                "action_hash": digest,
                "status": result.status,
                "outcome": _outcome_label(result.status),
                "reason_code": reason_code,
            }
            if result.reason:
                event_data["reason"] = redact_for_model(result.reason)[:512]
            if result.readback_ok is not None:
                event_data["readback_ok"] = result.readback_ok
                event_data["readback_reason"] = result.readback_reason
            if result.identity_ok is not None:
                event_data["identity_ok"] = result.identity_ok
                event_data["identity_reason"] = result.identity_reason
            if result.wal_state:
                event_data["wal_state"] = result.wal_state
            if stored_artifacts:
                event_data["artifacts"] = [
                    {
                        "artifact_sha256": item["artifact_sha256"],
                        "receipt_hash": item["receipt_hash"],
                        "media_type": item["media_type"],
                    }
                    for item in stored_artifacts
                ]
            event = self._append_event(task, "action.result", event_data)
            receipt_payload: dict[str, Any] = {
                "task_id": task.task_id,
                "action_kind": action.kind,
                "action_hash": digest,
                "status": result.status,
                "outcome": _outcome_label(result.status),
                "reason_code": reason_code,
                "adapter_receipt_hash": result.receipt_hash,
                "artifact_count": len(stored_artifacts),
            }
            if result.readback_ok is not None:
                receipt_payload["readback_ok"] = result.readback_ok
                receipt_payload["readback_reason"] = result.readback_reason
            if result.identity_ok is not None:
                receipt_payload["identity_ok"] = result.identity_ok
                receipt_payload["identity_reason"] = result.identity_reason
            if result.wal_state:
                receipt_payload["wal_state"] = result.wal_state
            self._receipt("task.action", receipt_payload)
            if result.status in ("failed", "blocked", "unsupported",
                                 "approval_denied"):
                self._fail_if_running(task, reason_code)
            elif result.status == "needs_approval":
                self._append_event(task, "approval.required", {
                    "action_kind": action.kind,
                    "action_hash": digest,
                    "reason_code": "approval_required",
                })
            self._condition.notify_all()
            outcome: dict[str, Any] = {
                "task_id": task.task_id,
                "state": task.state.value,
                "status": result.status,
                "code": reason_code if result.status not in ("executed", "dry_run") else "",
                "outcome": _outcome_label(result.status),
                "reason_code": reason_code,
                "reason": redact_for_model(result.reason),
                "action_hash": digest,
                "action_kind": action.kind,
                "receipt_hash": result.receipt_hash,
                "event": event,
            }
            if result.readback_ok is not None:
                outcome["readback_ok"] = result.readback_ok
                outcome["readback_reason"] = result.readback_reason
            if result.identity_ok is not None:
                outcome["identity_ok"] = result.identity_ok
                outcome["identity_reason"] = result.identity_reason
            if result.wal_state:
                outcome["wal_state"] = result.wal_state
            if stored_artifacts:
                outcome["artifacts"] = stored_artifacts
            return outcome

    def _deny_approval(self, task: _Task, action: Action, digest: str,
                       risk: Risk, approval_id: str, detail: str) -> dict[str, Any]:
        """Caller holds the lock."""
        safe_detail = redact_for_model(str(detail))[:256]
        event = self._append_event(task, "approval.denied", {
            "action_kind": action.kind,
            "action_hash": digest,
            "risk": risk.value,
            "reason_code": "approval_denied",
            "reason": safe_detail,
        })
        try:
            self.persistence.record_decision_log(
                f"{task.task_id}:{int(event['seq'])}:denied",
                approval_id,
                task_id=task.task_id,
                action_hash=digest,
                decision="denied",
                actor="host",
                ts=float(event["ts"]),
                reason=safe_detail,
            )
        except (PersistenceError, ApprovalConflictError) as exc:
            raise TaskError(f"task store write failed: {exc}") from None
        self._receipt("task.approval", {
            "task_id": task.task_id,
            "decision": "denied",
            "action_hash": digest,
            "risk": risk.value,
            "reason_code": "approval_denied",
        })
        self._condition.notify_all()
        return {
            "task_id": task.task_id,
            "state": task.state.value,
            "status": "approval_denied",
            "code": "approval_denied",
            "reason_code": "approval_denied",
            "reason": f"approval rejected: {safe_detail}",
            "action_hash": digest,
            "action_kind": action.kind,
            "risk": risk.value,
            "event": event,
        }

    # -- adapter worker -----------------------------------------------------

    def _run_steps(self, task_id: str,
                   steps: list[tuple[Action, str | None]]) -> None:
        try:
            for action, approval_id in steps:
                if self._closed or not self._wait_runnable(task_id):
                    return
                outcome = self._execute_action(task_id, action, approval_id=approval_id)
                if outcome["status"] not in ("executed", "dry_run"):
                    with self._condition:
                        task = self._tasks.get(task_id)
                        if task is not None and task.state not in TERMINAL_STATES:
                            self._fail_if_running(task, outcome.get("reason_code", "action_failed"))
                            self._condition.notify_all()
                    return
                with self._condition:
                    task = self._tasks.get(task_id)
                    if task is None or task.state in TERMINAL_STATES \
                            or task.cancel_event.is_set():
                        return
            with self._condition:
                task = self._tasks.get(task_id)
                if task is not None and task.state is TaskState.RUNNING:
                    self._lifecycle(task, "complete")
                    self._condition.notify_all()
        except TaskCancelled:
            return
        except Exception:
            if self._closed:
                return
            with self._condition:
                task = self._tasks.get(task_id)
                if task is not None and task.state is TaskState.RUNNING:
                    self._fail_if_running(task, "worker_error")
                    self._condition.notify_all()

    def _wait_runnable(self, task_id: str) -> bool:
        with self._condition:
            while True:
                task = self._tasks.get(task_id)
                if task is None:
                    return False
                if task.cancel_event.is_set() or task.state in TERMINAL_STATES:
                    return False
                if task.state is TaskState.RUNNING:
                    return True
                # pending/paused: wait for start/resume/stop
                self._condition.wait(timeout=0.5)

    def _is_running(self, task_id: str) -> bool:
        with self._condition:
            task = self._tasks.get(task_id)
            return bool(task is not None
                        and task.state is TaskState.RUNNING
                        and not task.cancel_event.is_set())

    def _fail_if_running(self, task: _Task, reason_code: str) -> None:
        """Caller holds the lock."""
        if task.state in (TaskState.RUNNING, TaskState.PAUSED):
            self._lifecycle(task, "fail", {
                "reason_code": str(reason_code or "failed")[:64],
            })

    # -- artifacts / screenshots -------------------------------------------

    def _store_artifact_locked(self, task: _Task, data: bytes, *,
                               media_type: str, kind: str, name: str) -> dict[str, Any]:
        if len(data) > MAX_ARTIFACT_BYTES:
            raise TaskError("artifact exceeds the size limit")
        if not data:
            raise TaskError("artifact is empty")
        ext = "png" if media_type == "image/png" else (
            "jpg" if media_type in ("image/jpeg", "image/jpg") else "bin"
        )
        artifact = self.artifacts.save_bytes("screenshots", name, data, ext=ext)
        receipt = self._receipt("task.artifact", {
            "task_id": task.task_id,
            "artifact_kind": kind,
            "artifact_sha256": artifact.sha256,
            "artifact_size": artifact.size,
            "artifact_path": artifact.path,
            "relative_path": artifact.relative_path,
            "media_type": media_type,
        })
        if kind == "screenshot":
            task.screenshot_count += 1
        event = self._append_event(task, "artifact.stored", {
            "artifact_kind": kind,
            "artifact_name": artifact.name,
            "media_type": media_type,
            "artifact_sha256": artifact.sha256,
            "artifact_size": artifact.size,
            "artifact_path": artifact.path,
            "relative_path": artifact.relative_path,
            "receipt_hash": receipt["hash"],
        })
        return {
            "task_id": task.task_id,
            "seq": int(event["seq"]),
            "ts": event["ts"],
            "artifact_kind": kind,
            "artifact_name": artifact.name,
            "media_type": media_type,
            "artifact_sha256": artifact.sha256,
            "sha256": artifact.sha256,
            "artifact_size": artifact.size,
            "artifact_path": artifact.path,
            "path": artifact.path,
            "relative_path": artifact.relative_path,
            "receipt_hash": receipt["hash"],
        }

    def capture_screenshot(self, task_id: str | None = None, *,
                           name: str = "screenshot") -> dict[str, Any]:
        """Capture one screenshot through the adapter; fail closed if unsupported."""
        if not isinstance(name, str) or not name.strip():
            raise InvalidAction("name must be a non-empty string")
        with self._condition:
            task = self._resolve_task(task_id)
            task_id = task.task_id
            if task.state not in LIVE_STATES:
                raise InvalidTransition(
                    f"cannot capture for task {task_id!r} in state {task.state.value!r}"
                )
            goal = task.goal
            cancel_event = task.cancel_event
        context = TaskContext(self, task_id, goal, cancel_event)
        capture = getattr(self.adapter, "capture", None)
        if not callable(capture):
            raise ScreenshotUnsupported(
                "screenshot_unsupported: configured adapter has no capture()"
            )
        try:
            raw = capture(context)
        except UnsupportedAction:
            raise
        except Exception as exc:
            raise TaskError(
                f"screenshot capture failed: {type(exc).__name__}"
            ) from None
        data: bytes
        media_type = "image/png"
        if isinstance(raw, (bytes, bytearray)):
            data = bytes(raw)
        elif isinstance(raw, Mapping) and isinstance(raw.get("data"), (bytes, bytearray)):
            data = bytes(raw["data"])
            media_type = str(raw.get("media_type") or media_type)
        else:
            raise ScreenshotUnsupported(
                "screenshot_unsupported: adapter capture() returned no image bytes"
            )
        with self._condition:
            task = self._resolve_task(task_id)
            if task.state in TERMINAL_STATES:
                raise TaskCancelled("task ended during capture")
            record = self._store_artifact_locked(
                task, data, media_type=media_type, kind="screenshot", name=name
            )
            self._condition.notify_all()
            return record

    def screenshots(self, task_id: str | None = None) -> dict[str, Any]:
        with self._condition:
            task = self._resolve_task(task_id)
            items: list[dict[str, Any]] = []
            for event in self.persistence.events(task.task_id):
                if event.get("kind") != "artifact.stored":
                    continue
                data = dict(event.get("data") or {})
                if data.get("artifact_kind") != "screenshot":
                    continue
                items.append({
                    "seq": event["seq"],
                    "ts": event["ts"],
                    "artifact_kind": "screenshot",
                    "artifact_name": data.get("artifact_name", "screenshot"),
                    "media_type": data.get("media_type", "image/png"),
                    "artifact_sha256": data.get("artifact_sha256", ""),
                    "sha256": data.get("artifact_sha256", ""),
                    "artifact_size": data.get("artifact_size", 0),
                    "size": data.get("artifact_size", 0),
                    "artifact_path": data.get("artifact_path", ""),
                    "path": data.get("artifact_path", ""),
                    "relative_path": data.get("relative_path", ""),
                    "receipt_hash": data.get("receipt_hash", ""),
                })
            return {"task_id": task.task_id, "screenshots": items}

    # -- event queries / SSE ------------------------------------------------

    def events(self, task_id: str | None = None, *, after: int | None = None,
               limit: int | None = None) -> dict[str, Any]:
        with self._condition:
            task = self._resolve_task(task_id)
            return {
                "task_id": task.task_id,
                "events": self._events_locked(task.task_id, after=after, limit=limit),
            }

    def _events_locked(self, task_id: str, *, after: int | None = None,
                       limit: int | None = None) -> list[dict[str, Any]]:
        events = self.persistence.events(task_id)
        if after is not None:
            if not isinstance(after, int) or isinstance(after, bool) or after < -1:
                raise InvalidAction("after must be an integer >= -1")
            events = [event for event in events if int(event["seq"]) > after]
        if limit is not None:
            if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
                raise InvalidAction("limit must be an integer >= 0")
            events = events[:limit]
        return events

    def wait_for_events(self, task_id: str, after: int, timeout: float) -> list[dict[str, Any]]:
        """Wait for events with seq > ``after`` (partial SSE primitive)."""
        with self._condition:
            task = self._resolve_task(task_id)
            events = self._events_locked(task.task_id, after=after)
            if events:
                return events
            self._condition.wait(timeout=max(0.0, float(timeout)))
            return self._events_locked(task.task_id, after=after)

    def notify_waiters(self) -> None:
        with self._condition:
            self._condition.notify_all()

    def wait_task(self, task_id: str | None = None, timeout: float = 10.0) -> dict[str, Any]:
        """Test/CLI helper: block until a task reaches a terminal state or timeout."""
        with self._condition:
            task = self._resolve_task(task_id)
            deadline = time.monotonic() + max(0.0, float(timeout))
            while task.state not in TERMINAL_STATES:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._condition.wait(timeout=min(0.2, remaining))
            return self._status_dict(task)
