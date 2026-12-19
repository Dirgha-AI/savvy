"""Deterministic workflow replay: gate -> execute -> verify -> receipt.

A workflow compiled by ``receipts.compile_workflow`` is a plain JSON plan of
already-verified steps. Replaying it must be boring and auditable: every step
is classified by the same safety gate as live actuation, executed through an
injected ``DeviceExecutor``, re-verified, and receipted on the hash chain --
and the first failure stops the run. No model is involved at any point, so
``model_calls`` is zero by construction.

Fail closed: an executor exception (or a broken verifier) becomes a receipted
failure, never a raised one. Raw command text never enters a receipt; only its
sha256 does, next to timing phases and the step index.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from .gate import Action, GateDecision, classify
from .receipts import ReceiptLog, timing_payload

if TYPE_CHECKING:  # typing only: replay stays decoupled from the device stack
    from .actuator import DeviceExecutor

#: A verifier judges one step against the executor's output text.
Verifier = Callable[[dict, str], bool]


@dataclass
class ReplayResult:
    """One replay's outcome.

    ``steps`` counts the workflow steps accepted for replay (after the
    ``max_steps`` cap), ``succeeded`` those that executed and verified,
    ``failed_at`` is the index of the first failed step (``None`` when ok).
    ``model_calls`` is always zero: replay consults no model.
    """

    ok: bool
    steps: int
    succeeded: int
    failed_at: int | None
    receipt_hash: str | None
    detail: str
    model_calls: int = field(default=0, init=False)


def _non_empty(step: dict, result_text: str) -> bool:
    """Default verifier: any non-empty executor output counts as success."""
    return bool(result_text)


def _validated_steps(workflow: dict) -> list[dict]:
    """Validate the workflow shape and return its steps (fail closed)."""
    if not isinstance(workflow, dict):
        raise ValueError("workflow must be a JSON object")
    if workflow.get("version") != 1:
        raise ValueError(f"unsupported workflow version: {workflow.get('version')!r}")
    steps = workflow.get("steps")
    if not isinstance(steps, list):
        raise ValueError("workflow steps must be a list")
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            raise ValueError(f"step {index} must be an object")
        kind = step.get("kind")
        if not isinstance(kind, str) or not kind:
            raise ValueError(f"step {index} needs a non-empty string kind")
        for name in ("text", "target"):
            if name in step and not isinstance(step[name], str):
                raise ValueError(f"step {index} {name} must be a string")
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
                 verifier: Verifier | None = None, max_steps: int = 100) -> None:
        self.executor = executor
        self.receipts = receipts
        self.verifier = verifier if verifier is not None else _non_empty
        self.max_steps = int(max_steps)

    def replay(self, workflow: dict) -> ReplayResult:
        steps = _validated_steps(workflow)[: max(0, self.max_steps)]
        succeeded = 0
        failed_at: int | None = None
        receipt_hash: str | None = None
        detail = f"replayed 0/{len(steps)} steps"

        for index, step in enumerate(steps):
            kind = step["kind"]
            target = step.get("target", "")
            command = step.get("text", "") or f"{kind} {target}"
            _, decision, gate_reason = classify(
                Action(kind=kind, text=command, target=target))
            started = time.perf_counter()
            verified = False
            if decision is GateDecision.BLOCK:
                status, reason = "blocked", gate_reason
                detail = f"blocked at step {index}: {gate_reason}"
            else:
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
            record = self.receipts.append("replay", {
                **timing_payload(observe=0.0, inference=0.0,
                                 dispatch=time.perf_counter() - started),
                "step": index,
                "status": status,
                "kind": kind,
                "command_sha256": (hashlib.sha256(command.encode("utf-8")).hexdigest()
                                   if command else ""),
                "verified": verified,
                "reason": reason,
            })
            receipt_hash = record["hash"]
            if status != "executed":
                failed_at = index
                break

        return ReplayResult(ok=failed_at is None, steps=len(steps),
                            succeeded=succeeded, failed_at=failed_at,
                            receipt_hash=receipt_hash, detail=detail)

    def replay_file(self, path: str | Path) -> ReplayResult:
        return self.replay(load_workflow(path))

    def _verify(self, step: dict, result_text: str) -> bool:
        try:
            return bool(self.verifier(step, result_text))
        except Exception:  # fail closed: a broken verifier rejects the step
            return False
