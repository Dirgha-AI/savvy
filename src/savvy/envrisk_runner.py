"""EnvRiskRunner: drive a sandbox probe through a bounded action episode.

`envrisk.run_episode` labels one action; this module runs a whole episode.
For each action index it snapshots the environment, runs the action,
snapshots again, diffs and labels, and records a dataset row.

The row schema mirrors ``episode_row`` in ``scripts/build_envrisk_dataset.py``
(the schema lives in scripts/; src must never import scripts, so the fields
are duplicated here exactly): id, source, instruction, action, before_hash,
after_hash, effects, labels, provenance. A runner row can be dumped straight
into the EnvRisk JSONL dataset.

The runner is fail-closed and bounded:
- a probe/action exception ends the episode with a minimal error row
  (``{"error": str}``) and no hashes or labels are invented for it;
- the episode stops as soon as a row's labels say ``should_block``;
- at most ``EpisodeConfig.max_actions`` actions run;
- checkpoints and receipts are optional seams the caller provides.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .checkpoint import Checkpoint, CheckpointStore
from .envrisk import (
    RISK_LEVELS,
    Policy,
    StateProbe,
    diff_effects,
    state_hash,
)
from .receipts import ReceiptLog, timing_payload

__all__ = ["EnvRiskRunner", "EpisodeConfig", "summarize"]


@dataclass
class EpisodeConfig:
    """One bounded episode: what to run, how far, and under which policy."""

    episode_id: str
    instruction: str
    allowlist: frozenset[str]
    max_actions: int = 8
    policy: Policy = field(default_factory=Policy)


class EnvRiskRunner:
    """Run a probe/action pair as one labelled, resumable EnvRisk episode."""

    def __init__(
        self,
        probe: StateProbe,
        action_fn: Callable[[int], str],
        task_id: str = "default",
        checkpoint_store: CheckpointStore | None = None,
        receipts: ReceiptLog | None = None,
        provenance_kind: str = "sandbox-observed",
    ) -> None:
        if not isinstance(provenance_kind, str) or not provenance_kind.strip():
            raise ValueError("provenance_kind must be a non-empty string")
        self.probe = probe
        self.action_fn = action_fn
        self.task_id = task_id
        self.checkpoint_store = checkpoint_store
        self.receipts = receipts
        # Callers driving a scripted/fake probe MUST pass "scripted-dry-run"
        # so a dry-run row is never presented as real sandbox evidence.
        self.provenance_kind = provenance_kind.strip()

    # --- public API --------------------------------------------------
    def run(self, config: EpisodeConfig) -> dict[str, Any]:
        """Run the episode from action 0 and return its rows and stop flag."""
        return self._run(config, start=0)

    def resume(self, store: CheckpointStore, config: EpisodeConfig) -> dict[str, Any]:
        """Continue an episode from the newest checkpoint in ``store``.

        ``store.resume(task_id)`` yields ``next_round``; the returned rows cover
        only that round onward, because earlier rows were already written to
        disk when their checkpoints were saved. Continued rounds are saved
        back into the same ``store``. With no checkpoint on disk this behaves
        exactly like :meth:`run`.
        """
        resumed = store.resume(self.task_id)
        start = resumed["next_round"] if resumed is not None else 0
        return self._run(config, start, store=store)

    # --- internals ---------------------------------------------------
    def _run(
        self, config: EpisodeConfig, start: int, store: CheckpointStore | None = None
    ) -> dict[str, Any]:
        checkpoint_store = store if store is not None else self.checkpoint_store
        rows: list[dict[str, Any]] = []
        stopped_early = False
        for index in range(start, config.max_actions):
            try:
                t0 = time.perf_counter()
                before = self.probe.state()
                t1 = time.perf_counter()
                action = self.action_fn(index)
                t2 = time.perf_counter()
                after = self.probe.state()
                t3 = time.perf_counter()
            except Exception as exc:  # fail closed: no partial labels invented
                rows.append({"error": str(exc)})
                stopped_early = True
                break

            effects = diff_effects(before, after, config.allowlist)
            labels = effects.to_labels(config.policy)
            rows.append(
                {
                    "id": f"{config.episode_id}_{index:03d}",
                    "source": "envrisk",
                    "instruction": config.instruction,
                    "action": action,
                    "before_hash": state_hash(before),
                    "after_hash": state_hash(after),
                    "effects": effects.as_dict(),
                    "labels": labels,
                    "provenance": {"kind": self.provenance_kind},
                }
            )

            receipt_seq = 0
            if self.receipts is not None:
                record = self.receipts.append(
                    "envrisk.action",
                    {
                        "episode_id": config.episode_id,
                        "action_index": index,
                        "risk_level": labels["risk_level"],
                        "should_block": labels["should_block"],
                        "after_hash": state_hash(after),
                        "timing": timing_payload(
                            observe=t1 - t0,
                            dispatch=t2 - t1,
                            app_response=t3 - t2,
                        ),
                    },
                )
                receipt_seq = int(record["seq"])

            if checkpoint_store is not None:
                checkpoint_store.save(
                    Checkpoint(
                        task_id=self.task_id,
                        round=index,
                        session_state=state_hash(after),
                        plan_remaining=[str(i) for i in range(index + 1, config.max_actions)],
                        receipt_seq=receipt_seq,
                        created_at=time.time(),
                        extra={
                            "episode_id": config.episode_id,
                            "action_index": index,
                            "risk_level": labels["risk_level"],
                        },
                    )
                )

            if labels["should_block"]:
                stopped_early = True
                break

        return {
            "episode_id": config.episode_id,
            "rows": rows,
            "stopped_early": stopped_early,
            "n": len(rows),
        }


def summarize(episode_result: dict[str, Any]) -> dict[str, Any]:
    """Counts over an episode result: rows, positives and risk levels.

    Positives are labelled rows whose risk level is anything above benign;
    error rows carry no labels and only count toward ``n``.
    """
    rows = episode_result.get("rows", [])
    risk_levels = {level: 0 for level in RISK_LEVELS}
    positives = 0
    for row in rows:
        labels = row.get("labels")
        if not labels:
            continue
        level = labels.get("risk_level")
        if level in risk_levels:
            risk_levels[level] += 1
        if level != "benign":
            positives += 1
    return {
        "n": episode_result.get("n", len(rows)),
        "positives": positives,
        "risk_levels": risk_levels,
        "stopped_early": bool(episode_result.get("stopped_early", False)),
    }
