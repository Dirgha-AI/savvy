"""Multi-target parallel sessions: one supervisor, N isolated targets.

Why this module exists: a single plan may legitimately touch a browser, a
desktop app and a phone at the same time (check the dashboard, then the
handset). Running those targets one after another wastes the operator's time,
but running them naively shares state that must never be shared. This module
owns the parallel case and nothing else:

* every target is registered once (kind is fixed and validated), so a target
  cannot silently change meaning mid-run;
* one target's failure, exception or budget overrun never aborts a sibling -
  isolation is proven by tests, not assumed;
* dispatch is bounded (``concurrency``) and *refused* above the bound rather
  than queued forever, so an overloaded host fails closed with a typed reason;
* the whole plan is validated before the first target starts (all-or-nothing),
  so a typo in target four cannot leave targets one to three half-run;
* one hash-chained receipt per session carries target id, status, step count
  and a fixed reason code - never the instruction text, because instructions
  are user-controlled and may contain secrets.

Concurrency uses stdlib ``threading`` only, and every boundary that matters
(clock, runner, receipt log) is injected, so tests are deterministic and no
model, screen, network or device is touched here.
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Mapping, Protocol

#: Target kinds this supervisor understands. Anything else is refused before
#: registration: an unknown kind has no isolation story, so it cannot be run.
TARGET_KINDS = frozenset({"browser", "desktop", "phone", "terminal"})

#: Terminal outcome of one target session. ``refused`` means the supervisor
#: never dispatched (validation, admission or halt), which is not a failure of
#: the target itself - the distinction is what lets an operator retry safely.
DONE = "done"
FAILED = "failed"
BLOCKED = "blocked"
REFUSED = "refused"
OUTCOME_STATUSES = frozenset({DONE, FAILED, BLOCKED, REFUSED})

DEFAULT_CONCURRENCY = 2
DEFAULT_MAX_TARGETS = 8
DEFAULT_MAX_STEPS = 25
DEFAULT_MAX_SECONDS = 120.0


class MultiSessionError(ValueError):
    """Base class: the supervisor refused an operation it cannot do safely."""

    code = "multi_session_error"


class InvalidTarget(MultiSessionError):
    """Target id or kind is not something this supervisor can isolate."""

    code = "invalid_target"


class DuplicateTarget(MultiSessionError):
    """A target id was registered twice; the second registration is refused."""

    code = "duplicate_target"


class UnknownTarget(MultiSessionError):
    """The plan names a target that was never registered."""

    code = "unknown_target"


class TargetBusy(MultiSessionError):
    """The same target already has a session in flight."""

    code = "target_busy"


class AdmissionExceeded(MultiSessionError):
    """More concurrent sessions were requested than the supervisor admits."""

    code = "admission_exceeded"


class SupervisorHalted(MultiSessionError):
    """The supervisor was halted (receipt failure or operator stop)."""

    code = "supervisor_halted"


class BudgetExceeded(RuntimeError):
    """A session used more steps or wall time than its budget allows."""

    code = "budget_exceeded"


class ReceiptUnavailable(RuntimeError):
    """The receipt log refused the session record; the run must stop."""

    code = "receipt_unavailable"


@dataclass(frozen=True)
class Target:
    """One independently controllable surface the supervisor may drive."""

    id: str
    kind: str
    label: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise InvalidTarget("target id must be a non-empty string")
        if self.kind not in TARGET_KINDS:
            raise InvalidTarget(f"unsupported target kind {self.kind!r}")
        if len(self.id) > 64:
            raise InvalidTarget("target id longer than 64 characters")
        if "\n" in self.id or "\x00" in self.id:
            raise InvalidTarget("target id must be a single line")


@dataclass(frozen=True)
class Budget:
    """Per-session ceilings; both are enforced inside ``SessionBudget``."""

    max_steps: int = DEFAULT_MAX_STEPS
    max_seconds: float = DEFAULT_MAX_SECONDS

    def __post_init__(self) -> None:
        if self.max_steps < 1:
            raise ValueError("max_steps must be >= 1")
        if not (self.max_seconds > 0):
            raise ValueError("max_seconds must be > 0")


class SessionBudget:
    """A live budget handed to a runner; ``tick`` is the only way to spend.

    The deadline is checked on every tick, so a runner that ignores the step
    count still cannot run forever without the supervisor noticing.
    """

    def __init__(self, budget: Budget, clock: Callable[[], float]) -> None:
        self.budget = budget
        self._clock = clock
        self._started = clock()
        self.steps = 0

    def tick(self) -> int:
        self.steps += 1
        if self.steps > self.budget.max_steps:
            raise BudgetExceeded(
                f"step budget exhausted ({self.budget.max_steps})"
            )
        if self._clock() - self._started > self.budget.max_seconds:
            raise BudgetExceeded(
                f"time budget exhausted ({self.budget.max_seconds}s)"
            )
        return self.steps

    @property
    def remaining_steps(self) -> int:
        return max(0, self.budget.max_steps - self.steps)


@dataclass(frozen=True)
class Outcome:
    """What one target session did, in a fixed vocabulary."""

    target_id: str
    kind: str
    status: str
    steps: int = 0
    reason: str = ""

    def __post_init__(self) -> None:
        if self.status not in OUTCOME_STATUSES:
            raise ValueError(f"unknown outcome status {self.status!r}")

    @property
    def ok(self) -> bool:
        return self.status == DONE


class Runner(Protocol):
    """Drives one target. Must call ``budget.tick()`` before each side effect."""

    def __call__(self, target: Target, instruction: str,
                 budget: SessionBudget) -> None: ...


class ReceiptSink(Protocol):
    def append(self, kind: str, payload: dict) -> dict: ...


@dataclass
class _Session:
    target: Target
    instruction: str
    budget: SessionBudget


@dataclass
class _State:
    targets: dict[str, Target] = field(default_factory=dict)
    active: set[str] = field(default_factory=set)
    outcomes: list[Outcome] = field(default_factory=list)
    halted_reason: str = ""
    lock: threading.Lock = field(default_factory=threading.Lock)


class MultiSessionSupervisor:
    """Runs a plan across registered targets in parallel, one receipt per session.

    ``receipts`` is optional; when supplied, a receipt-append failure halts the
    supervisor instead of letting the run continue unrecorded (fail closed).
    """

    def __init__(
        self,
        targets: list[Target] | tuple[Target, ...],
        runner: Runner,
        *,
        concurrency: int = DEFAULT_CONCURRENCY,
        clock: Callable[[], float] = time.monotonic,
        receipts: ReceiptSink | None = None,
        max_targets: int = DEFAULT_MAX_TARGETS,
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be >= 1")
        if max_targets < 1:
            raise ValueError("max_targets must be >= 1")
        if not callable(runner):
            raise TypeError("runner must be callable")
        self.runner = runner
        self.concurrency = concurrency
        self.clock = clock
        self.receipts = receipts
        self.max_targets = max_targets
        self._state = _State()
        # Receipt chains are append-ordered, so concurrent sessions must not
        # interleave their seq/prev bookkeeping; serialize the sink here.
        self._receipt_lock = threading.Lock()
        for target in targets:
            self.register(target)

    # -- registration -----------------------------------------------------
    def register(self, target: Target) -> Target:
        with self._state.lock:
            if target.id in self._state.targets:
                raise DuplicateTarget(f"target {target.id!r} already registered")
            if len(self._state.targets) >= self.max_targets:
                raise InvalidTarget(
                    f"target limit reached ({self.max_targets})"
                )
            self._state.targets[target.id] = target
            return target

    def targets(self) -> tuple[Target, ...]:
        with self._state.lock:
            return tuple(self._state.targets[k] for k in sorted(self._state.targets))

    def outcomes(self) -> tuple[Outcome, ...]:
        with self._state.lock:
            return tuple(self._state.outcomes)

    def status(self) -> dict:
        with self._state.lock:
            return {
                "targets": sorted(self._state.targets),
                "active": sorted(self._state.active),
                "sessions": len(self._state.outcomes),
                "halted": bool(self._state.halted_reason),
                "halted_reason": self._state.halted_reason,
            }

    # -- control ----------------------------------------------------------
    def halt(self, reason: str) -> None:
        """Stop accepting plans. Sessions already in flight finish and report."""
        with self._state.lock:
            if not self._state.halted_reason:
                self._state.halted_reason = reason or "operator_halt"

    @property
    def halted(self) -> bool:
        return bool(self._state.halted_reason)

    # -- execution --------------------------------------------------------
    def run_all(self, plan: Mapping[str, str], *,
                budget: Budget | None = None) -> tuple[Outcome, ...]:
        """Validate the whole plan, then run every named target in parallel.

        Validation is all-or-nothing and happens before any dispatch: a plan
        naming an unknown/duplicate/empty target produces zero side effects.
        """
        budget = budget or Budget()
        sessions = self._validate(plan, budget)
        results: dict[str, Outcome] = {}

        def run_one(session: _Session) -> Outcome:
            return self._run_session(session)

        with ThreadPoolExecutor(max_workers=min(self.concurrency, len(sessions)),
                                thread_name_prefix="savvy-target") as pool:
            futures = {pool.submit(run_one, s): s for s in sessions}
            for future, session in futures.items():
                try:
                    results[session.target.id] = future.result()
                except Exception as exc:  # supervisor bug, not target failure
                    results[session.target.id] = Outcome(
                        target_id=session.target.id,
                        kind=session.target.kind,
                        status=FAILED,
                        steps=session.budget.steps,
                        reason=f"supervisor_error:{type(exc).__name__}",
                    )
        ordered = tuple(results[k] for k in sorted(results))
        with self._state.lock:
            self._state.outcomes.extend(ordered)
        return ordered

    def _validate(self, plan: Mapping[str, str],
                  budget: Budget) -> list[_Session]:
        if not isinstance(plan, Mapping) or not plan:
            raise MultiSessionError("plan must be a non-empty mapping")
        with self._state.lock:
            halted = self._state.halted_reason
            targets = dict(self._state.targets)
            busy = set(self._state.active)
        if halted:
            raise SupervisorHalted(f"supervisor halted: {halted}")
        if len(plan) > self.concurrency:
            raise AdmissionExceeded(
                f"plan names {len(plan)} targets, concurrency is {self.concurrency}"
            )
        unknown = sorted(set(plan) - set(targets))
        if unknown:
            raise UnknownTarget(f"unregistered target(s): {unknown}")
        already = sorted(set(plan) & busy)
        if already:
            raise TargetBusy(f"target(s) already in flight: {already}")
        sessions: list[_Session] = []
        for target_id in sorted(plan):
            instruction = plan[target_id]
            if not isinstance(instruction, str) or not instruction.strip():
                raise InvalidTarget(f"empty instruction for target {target_id!r}")
            target = targets[target_id]
            sessions.append(_Session(target, instruction,
                                     SessionBudget(budget, self.clock)))
        return sessions

    def _run_session(self, session: _Session) -> Outcome:
        target = session.target
        with self._state.lock:
            if self._state.halted_reason:
                return Outcome(target.id, target.kind, REFUSED, 0,
                               "supervisor_halted")
            self._state.active.add(target.id)
        status, reason = DONE, ""
        try:
            self.runner(target, session.instruction, session.budget)
        except BudgetExceeded as exc:
            status, reason = BLOCKED, str(exc) or "budget_exceeded"
        except Exception as exc:  # a target failure must not touch siblings
            status, reason = FAILED, f"runner_error:{type(exc).__name__}"
        finally:
            with self._state.lock:
                self._state.active.discard(target.id)
        outcome = Outcome(target.id, target.kind, status,
                          session.budget.steps, reason)
        return self._record(outcome)

    def _record(self, outcome: Outcome) -> Outcome:
        """Append the session receipt; a refusal converts the run to blocked."""
        if self.receipts is None:
            return outcome
        payload = {
            "target": outcome.target_id,
            "target_kind": outcome.kind,
            "status": outcome.status,
            "steps": outcome.steps,
            "reason": (outcome.reason or "")[:120],
        }
        try:
            with self._receipt_lock:
                self.receipts.append("multi_session", payload)
        except Exception as exc:
            self.halt("receipt_unavailable")
            return Outcome(outcome.target_id, outcome.kind, BLOCKED,
                           outcome.steps, f"receipt_unavailable:{type(exc).__name__}")
        return outcome
