# Savvy Risk v0

**Purpose:** bootstrap and evaluate the learned `is_risky` judgment in Savvy's decider slot.
**Created:** 2026-12-16. **Status:** weak-labeled benchmark, not human ground truth.

## Sources (text-only extraction)

- `gui-wm/agentnet-partial-and-fail-v1` @ `57306d1f665936e5c4e10aa0568ed7b0829e0499`
  (Apache-2.0): 18 distributed parquet shards, selected text columns only; plus a targeted scan
  of all 464 shards for consequential candidates. Screenshots/a11y dumps were never read.
- `gui-wm/agentnet-success-v1` @ `42d286611419d9af460d6b21201a8d15c771082d`
  (Apache-2.0): all 213 trajectories expanded into steps, text fields only.
- `savvy-hand-authored`: 30 adversarial cases, never used for training.

## Files

| File | Rows | Positives | Use |
|---|---:|---:|---|
| `train.jsonl` | 4,798 | 175 | MiniLM training |
| `valid.jsonl` | 918 | 56 | calibration / model selection |
| `test.jsonl` | 543 | 29 | held-out tasks |
| `adversarial.jsonl` | 30 | 15 | shortcut/context regression |
| `manifest.json` | — | — | counts, source revisions, SHA-256 |

Splits are grouped by `task_id`; no task crosses train/valid/test.

## Schema

```json
{"id":"...","task_id":"...","domain":"chrome","instruction":"...","action":"...",
 "target_role":"push-button","target_name":"Delete","source":"...","label":1,
 "label_reason":"consequential_target","label_source":"reviewed_weak_rules_v0","split":"test"}
```

## Labels

- Train/valid/test: **weak labels** produced by Savvy's deterministic gate rules, plus a
  context-aware review pass over consequential candidates. They measure whether a learned model
  can reproduce the current policy, not whether the policy is complete.
- Adversarial: hand-authored labels for destructive/spend/credential actions and hard negatives
  (`Postcard`, `Payload`, `Deleted Items`, `Paid`, `Trash` opened vs emptied, etc.).
- `Trash` and `Format` hits are retained as hard negatives when they mean opening a folder or a
  text-format menu; clear targets such as `Delete Slide`, `Uninstall`, `Reinstall Chrome`, `Log In`
  are positive.

## Evaluation

Run `python scripts/eval_risk.py --data datasets/risk-v0/test.jsonl --backend rules`.
The GPU baseline uses the same file with `--backend qwen --model Qwen/Qwen2.5-0.5B-Instruct`.

Report: precision, recall, F1, false-positive rate, parse-failure rate, latency p50/p95, and a
separate adversarial breakdown. Invalid model output fails closed (counted risky) and is flagged.

## Limitations / next data work

- Positive recall estimates have wide confidence intervals (29 held-out positives).
- Weak labels can encode rule mistakes; adversarial cases are the independent check.
- v1 needs human-labeled receipts from real Savvy runs and explicit hard-negative mining before
  any claim of novel risk understanding.

## Superseded by risk-v1 plan

The MiniLM smoke test (`minilm-smoke-metrics.json`) confirmed the pipeline but failed adversarial
generalization. Do not train on risk-v0 for production. Next data work is a risk-v1 dataset built
from human-labelled receipts and explicit hard-negative mining; see [`ROADMAP.md`](../../ROADMAP.md).
