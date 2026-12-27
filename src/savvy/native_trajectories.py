"""Trajectory export and import for the native loop (state-action pairs).

One trajectory is a JSONL file: a header line (``type: "trajectory"``) with the
instruction, model, outcome and counts, followed by one ``type: "step"`` line
per loop step carrying the observation hash, thought, parsed action, raw
action text, status, reason, reflection and receipt hash. Text fields pass
through the same redaction as the trace (credential patterns and known vault
secrets); receipts are never copied, only their hashes.

The format is a plain state-action-pair record for offline review, evaluation
or training-data curation; nothing here calls a model or the network.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from .gate import is_credential_text
from .native_loop import RunResult, StepRecord
from .privacy import redact_for_model

TRAJECTORY_TYPE = "trajectory"
STEP_TYPE = "step"


def _safe(text: object, secrets: tuple[str, ...] = (), limit: int = 4000) -> str:
    if not isinstance(text, str):
        return ""
    if is_credential_text(text):
        return "[redacted credential]"
    out = redact_for_model(text, secrets=secrets)
    return out if len(out) <= limit else out[:limit] + "…"


def trajectory_id(instruction: str, model: str) -> str:
    """Deterministic id for one (model, instruction) trajectory."""
    digest = hashlib.sha256(f"{model}\n{instruction}".encode("utf-8")).hexdigest()
    return digest[:16]


def trajectory_rows(result: RunResult, *, secrets: tuple[str, ...]) -> list[dict]:
    """Build the JSONL rows (header + one row per step) for a run result.

    ``secrets`` is required (keyword-only) so a caller cannot forget it: pass
    ``known_secret_values(vault)`` when the run used a vault, or ``()`` when it
    did not. Credential patterns are always redacted regardless.
    """
    tid = trajectory_id(result.instruction, result.model)
    header = {
        "type": TRAJECTORY_TYPE,
        "trajectory_id": tid,
        "instruction": _safe(result.instruction, secrets),
        "model": result.model,
        "status": result.status,
        "sdk_status": result.sdk_status.value,
        "task_verified": result.task_verified,
        "steps": len(result.steps),
        "receipts": result.receipts,
        "reflections": result.reflections,
        "elapsed_ms": result.elapsed_ms,
    }
    rows = [header]
    for step in result.steps:
        rows.append(_step_row(tid, step, secrets))
    return rows


def _step_row(tid: str, step: StepRecord, secrets: tuple[str, ...]) -> dict:
    action = None
    if step.action is not None:
        action = step.action.to_dict()
        action["thought"] = _safe(action.get("thought", ""), secrets)
        action["text"] = _safe(action.get("text", ""), secrets)
    return {
        "type": STEP_TYPE,
        "trajectory_id": tid,
        "step": step.index,
        "observation_sha256": step.observation_sha256,
        "thought": _safe(step.thought, secrets),
        "action": action,
        "action_raw": _safe(step.action_raw, secrets),
        "status": step.status,
        "reason": _safe(step.reason, secrets),
        "reflection": _safe(step.reflection, secrets),
        "receipt_hash": step.receipt_hash,
        "samples": step.samples,
        "chosen": step.chosen,
        "elapsed_ms": step.elapsed_ms,
    }


def export_trajectory(result: RunResult, path: str | Path, *,
                      secrets: tuple[str, ...]) -> str:
    """Write one trajectory JSONL file and return its path.

    ``secrets`` is required (see :func:`trajectory_rows`).
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = trajectory_rows(result, secrets=secrets)
    target.write_text(
        "\n".join(json.dumps(row, sort_keys=True) for row in rows) + "\n",
        encoding="utf-8")
    return str(target)


@dataclass
class Trajectory:
    """A loaded trajectory: header fields plus step rows."""

    trajectory_id: str
    instruction: str
    model: str
    status: str
    task_verified: bool | None
    steps: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "trajectory_id": self.trajectory_id,
            "instruction": self.instruction,
            "model": self.model,
            "status": self.status,
            "task_verified": self.task_verified,
            "steps": list(self.steps),
        }


def load_trajectory(path: str | Path) -> Trajectory:
    """Read and validate one trajectory JSONL file (fail closed on bad rows)."""
    rows: list[dict] = []
    for lineno, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError as exc:
            raise ValueError(f"{path}:{lineno}: invalid JSON: {exc}") from exc
        if not isinstance(obj, dict) or obj.get("type") not in (TRAJECTORY_TYPE, STEP_TYPE):
            raise ValueError(f"{path}:{lineno}: expected a trajectory or step row")
        rows.append(obj)
    if not rows or rows[0].get("type") != TRAJECTORY_TYPE:
        raise ValueError(f"{path}: first row must be a trajectory header")
    header = rows[0]
    steps = rows[1:]
    for index, step in enumerate(steps, 1):
        if step.get("type") != STEP_TYPE:
            raise ValueError(f"{path}: row {index + 1} is not a step row")
        if step.get("trajectory_id") != header.get("trajectory_id"):
            raise ValueError(f"{path}: row {index + 1} belongs to another trajectory")
        if step.get("step") != index:
            raise ValueError(f"{path}: row {index + 1} has step {step.get('step')!r}, expected {index}")
    if header.get("steps") != len(steps):
        raise ValueError(
            f"{path}: header says {header.get('steps')!r} steps, found {len(steps)}")
    return Trajectory(
        trajectory_id=str(header.get("trajectory_id", "")),
        instruction=str(header.get("instruction", "")),
        model=str(header.get("model", "")),
        status=str(header.get("status", "")),
        task_verified=header.get("task_verified"),
        steps=steps,
    )
