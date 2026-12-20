"""Deterministic workflow replay: gate -> execute -> verify -> receipt.

A workflow compiled by ``receipts.compile_workflow`` is a plain JSON plan of
already-verified steps. Replaying it must be boring and auditable: every step
is classified by the same safety gate as live actuation, executed through an
injected ``DeviceExecutor``, re-verified, and receipted on the hash chain --
and the first failure stops the run. No model is involved at any point, so
``model_calls`` is zero by construction.

Determinism: replay never reads ambient wall-clock time or ``os.urandom``.
Timing comes from an injected :class:`~savvy.clock.Clock` (default
``FakeClock(0)``). The trace id is explicit when supplied; otherwise
deterministic replay with no injected RNG uses ``sha256(JCS(workflow))[:16]``
and an injected :class:`~savvy.clock.Rng` supplies ``randbytes(8).hex()``.
Payloads record integer ``dispatch_ms`` and ``clock_ms`` plus a stable
``trace_id`` and ``workflow_sha256``; the legacy
zeroed ``timing_payload`` fields stay for v0 schema compatibility. Raw
command text never enters a receipt, only its SHA-256.

Fail closed: an executor exception (or a broken verifier) becomes a receipted
failure, never a raised one. A ``CONFIRM`` step is blocked unless the step
carries ``"approved": true``.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from .clock import Clock, ClockError, FakeClock, Rng, SeededRng, SystemClock, SystemRng
from .gate import Action, GateDecision, classify
from .jcs import canonical_jcs
from .receipts import ReceiptLog, timing_payload

if TYPE_CHECKING:  # typing only: replay stays decoupled from the device stack
    from .actuator import DeviceExecutor

#: A verifier judges one step against the executor's output text.
Verifier = Callable[[dict, str], bool]

MAX_WORKFLOW_DEPTH = 16
MAX_WORKFLOW_STEPS = 10_000
MAX_WORKFLOW_BYTES = 1_048_576
MAX_TRACE_ID_CHARS = 256


@dataclass
class ReplayResult:
    """One replay's outcome.

    ``steps`` counts the workflow steps accepted for replay (after the
    ``max_steps`` cap), ``succeeded`` those that executed and verified,
    ``failed_at`` is the index of the first failed step (``None`` when ok).
    ``model_calls`` is always zero: replay consults no model. ``trace_id``
    identifies the run, ``receipt_hashes`` lists hashes appended by this run
    and ``receipt_sha256`` is the SHA-256 of the receipt file bytes at the end
    of the run (empty bytes when no log exists).
    """

    ok: bool
    steps: int
    succeeded: int
    failed_at: int | None
    receipt_hash: str | None
    detail: str
    model_calls: int = field(default=0, init=False)
    trace_id: str = ""
    receipt_sha256: str | None = None
    receipt_hashes: list[str] = field(default_factory=list)
    clock_ms: int = 0
    rng_draws: int = 0

    def to_dict(self) -> dict:
        """Stable JSON-ready view (hash with JCS for a canonical digest)."""
        return {
            "ok": self.ok,
            "steps": self.steps,
            "succeeded": self.succeeded,
            "failed_at": self.failed_at,
            "receipt_hash": self.receipt_hash,
            "detail": self.detail,
            "model_calls": self.model_calls,
            "trace_id": self.trace_id,
            "receipt_sha256": self.receipt_sha256,
            "receipt_hashes": list(self.receipt_hashes),
            "clock_ms": self.clock_ms,
            "rng_draws": self.rng_draws,
        }

    def canonical_json(self) -> str:
        return canonical_jcs(self.to_dict()).decode("utf-8")


def _non_empty(step: dict, result_text: str) -> bool:
    """Default verifier: any non-empty executor output counts as success."""
    return bool(result_text)


def _check_depth(node: object, depth: int = 0) -> None:
    if depth > MAX_WORKFLOW_DEPTH:
        raise ValueError(f"workflow nesting exceeds {MAX_WORKFLOW_DEPTH}")
    if isinstance(node, dict):
        for key, value in node.items():
            if not isinstance(key, str):
                raise ValueError("workflow object keys must be strings")
            _check_depth(value, depth + 1)
    elif isinstance(node, (list, tuple)):
        for item in node:
            _check_depth(item, depth + 1)


def _validated_steps(workflow: dict) -> list[dict]:
    """Validate the workflow shape and return its steps (fail closed)."""
    if not isinstance(workflow, dict):
        raise ValueError("workflow must be a JSON object")
    if workflow.get("version") != 1:
        raise ValueError(f"unsupported workflow version: {workflow.get('version')!r}")
    steps = workflow.get("steps")
    if not isinstance(steps, list):
        raise ValueError("workflow steps must be a list")
    if len(steps) > MAX_WORKFLOW_STEPS:
        raise ValueError(f"workflow exceeds {MAX_WORKFLOW_STEPS} steps")
    _check_depth(workflow)
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            raise ValueError(f"step {index} must be an object")
        kind = step.get("kind")
        if not isinstance(kind, str) or not kind:
            raise ValueError(f"step {index} needs a non-empty string kind")
        for name in ("text", "target"):
            if name in step and not isinstance(step[name], str):
                raise ValueError(f"step {index} {name} must be a string")
        if "approved" in step and not isinstance(step["approved"], bool):
            raise ValueError(f"step {index} approved must be a boolean")
    try:
        encoded = canonical_jcs(workflow)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"workflow is not canonical JSON: {exc}") from exc
    if len(encoded) > MAX_WORKFLOW_BYTES:
        raise ValueError(f"workflow exceeds {MAX_WORKFLOW_BYTES} bytes")
    return steps


def load_workflow(path: str | Path) -> dict:
    """Load a replay workflow from JSON, raising ``ValueError`` on bad shape."""
    workflow = json.loads(Path(path).read_text(encoding="utf-8"))
    _validated_steps(workflow)
    return workflow


class ReplayEngine:
    """Replays a compiled workflow through an injected executor.

    Each step: build the command text (``text`` or ``"<kind> <target>"``),
    classify it with the safety gate, run it, verify the output, receipt it.
    The first blocked, rejected or errored step ends the run.
    """

    def __init__(self, executor: DeviceExecutor, receipts: ReceiptLog,
                 verifier: Verifier | None = None, max_steps: int = 100, *,
                 clock: Clock | None = None, rng: Rng | None = None,
                 identity_gate=None, context_provider=None, readback=None,
                 trace_id: str | None = None, deterministic: bool = True) -> None:
        if any(item is not None for item in (identity_gate, context_provider, readback)):
            raise ValueError(
                "identity_gate/context_provider/readback require the S4 slice; "
                "pass None in this replay core"
            )
        self.executor = executor
        self.receipts = receipts
        self.verifier = verifier if verifier is not None else _non_empty
        self.max_steps = int(max_steps)
        self.identity_gate = identity_gate
        self.context_provider = context_provider
        self.readback = readback
        self.deterministic = bool(deterministic)
        if trace_id is not None:
            if not isinstance(trace_id, str) or not trace_id:
                raise ValueError("trace_id must be a non-empty string")
            if len(trace_id) > MAX_TRACE_ID_CHARS:
                raise ValueError(f"trace_id exceeds {MAX_TRACE_ID_CHARS} characters")
        self._explicit_trace_id = trace_id
        self._rng_explicit = rng is not None
        if clock is None:
            clock = FakeClock(0) if self.deterministic else SystemClock()
        if rng is None:
            rng = SeededRng(0) if self.deterministic else SystemRng()
        self.clock = clock
        self.rng = rng

    def replay(self, workflow: dict) -> ReplayResult:
        all_steps = _validated_steps(workflow)
        workflow_sha256 = hashlib.sha256(canonical_jcs(workflow)).hexdigest()
        draws_before = getattr(self.rng, "draws", None)
        trace_id, used_rng = self._resolve_trace_id(workflow, workflow_sha256)
        steps = all_steps[: max(0, self.max_steps)]
        succeeded = 0
        failed_at: int | None = None
        receipt_hash: str | None = None
        receipt_hashes: list[str] = []
        detail = f"replayed 0/{len(steps)} steps"
        clock_ms = 0

        for index, step in enumerate(steps):
            kind = step["kind"]
            target = step.get("target", "")
            command = step.get("text", "") or f"{kind} {target}"
            start_ms = self._now_ms()
            _, decision, gate_reason = classify(
                Action(kind=kind, text=command, target=target))
            verified = False
            dispatched = False
            if decision is GateDecision.BLOCK:
                status, reason = "blocked", gate_reason
                detail = f"blocked at step {index}: {gate_reason}"
            elif decision is GateDecision.CONFIRM and step.get("approved") is not True:
                status, reason = "blocked", "confirmation required"
                detail = f"blocked at step {index}: confirmation required"
            else:
                dispatched = True
                try:
                    result_text = self.executor.run(command)
                except Exception as exc:  # fail closed: receipt the error, never raise
                    status, reason = "blocked", "executor error"
                    detail = f"executor error at step {index}: {exc}"
                else:
                    verified = self._verify(step, result_text)
                    if verified:
                        status, reason = "executed", ""
                        succeeded += 1
                        detail = f"replayed {succeeded}/{len(steps)} steps"
                    else:
                        status, reason = "verify_failed", "verifier rejected"
                        detail = f"verification failed at step {index}"
            end_ms = self._now_ms()
            if end_ms < start_ms:
                raise ClockError(
                    f"clock moved backwards during replay: {start_ms} -> {end_ms}"
                )
            dispatch_ms = (end_ms - start_ms) if dispatched else 0
            clock_ms = end_ms
            record = self.receipts.append("replay", {
                **timing_payload(observe=0.0, inference=0.0, dispatch=0.0),
                "dispatch_ms": dispatch_ms,
                "clock_ms": end_ms,
                "trace_id": trace_id,
                "workflow_sha256": workflow_sha256,
                "step": index,
                "status": status,
                "kind": kind,
                "command_sha256": (hashlib.sha256(command.encode("utf-8")).hexdigest()
                                   if command else ""),
                "verified": verified,
                "identity_ok": None,
                "readback_ok": None,
                "reason": reason,
            })
            receipt_hash = record["hash"]
            receipt_hashes.append(receipt_hash)
            if status != "executed":
                failed_at = index
                break

        if draws_before is not None:
            rng_draws = int(getattr(self.rng, "draws", 0)) - int(draws_before)
        else:
            rng_draws = 1 if used_rng else 0
        return ReplayResult(
            ok=failed_at is None,
            steps=len(steps),
            succeeded=succeeded,
            failed_at=failed_at,
            receipt_hash=receipt_hash,
            detail=detail,
            trace_id=trace_id,
            receipt_sha256=self._receipt_file_sha256(),
            receipt_hashes=receipt_hashes,
            clock_ms=clock_ms,
            rng_draws=rng_draws,
        )

    def replay_file(self, path: str | Path) -> ReplayResult:
        return self.replay(load_workflow(path))

    def _resolve_trace_id(self, workflow: dict, workflow_sha256: str) -> tuple[str, bool]:
        if self._explicit_trace_id is not None:
            return self._explicit_trace_id, False
        if self.deterministic and not self._rng_explicit:
            return workflow_sha256[:16], False
        return self.rng.randbytes(8).hex(), True

    def _now_ms(self) -> int:
        value = self.clock.now_ms()
        if isinstance(value, bool) or not isinstance(value, int):
            raise ClockError("clock.now_ms() must return an integer")
        return value

    def _receipt_file_sha256(self) -> str:
        path = getattr(self.receipts, "path", None)
        data = b""
        if isinstance(path, Path):
            try:
                if path.exists():
                    data = path.read_bytes()
            except OSError:
                data = b""
        return hashlib.sha256(data).hexdigest()

    def _verify(self, step: dict, result_text: str) -> bool:
        try:
            return bool(self.verifier(step, result_text))
        except Exception:  # fail closed: a broken verifier rejects the step
            return False
