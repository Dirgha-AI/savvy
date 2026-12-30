# OSWorld-class task harness

`savvy.osworld` is Savvy's side of an OSWorld-shaped evaluation: load a task
(`task.json`), reset the desktop through an injected provider, run an agent
loop through the safety gate, evaluate, and write the OSWorld result layout so
`savvy.failure_classifier` classifies each failure.

It is the **driver and adapter**, not a VM: the reset/evaluate provider is
injected and nothing here launches a VM or opens a socket.

## Tasks
A task is an OSWorld `task.json` (`id`, `instruction`, `snapshot`, `evaluator`,
`config`, `related_apps`). `load_task(path)` reads one task; `load_tasks(path)`
reads a JSON/JSONL list, a task directory, or a `domain/task_id/task.json`
tree. Invalid ids, a missing instruction, or malformed fields fail closed with
`OsworldError`.

## Driver

`run_suite(tasks, provider=MyVM(), agent=..., out_dir="out/",
receipts_path="receipts.jsonl")` runs every task; `check_baseline(summary,
baseline)` gates on score and regressions. A provider implements
`reset(task)`, `execute(action, task)`, `evaluate(task) -> 0.0..1.0` and
optionally `observe(task)`.

Each task writes `out_dir/<task id>/`:

| File | Contents |
|---|---|
| `traj.jsonl` | per step: `step`, `action`, `response` (`ok`, `blocked`, `needs_approval`, `done`, `error`, `parse_failed`) |
| `result.txt` | evaluator score in `[0, 1]`, full precision |
| `savvy_summary.json` | `blocked`, `confirm_blocked`, `parse_failed`, `done`, `steps`, `result`, `max_steps` |

A reset failure writes only `savvy_summary.json` (classified `setup_error`);
`summary.json` holds the score, domains, failure classes and baseline pass map.

## Gate routing

Actions route through `savvy.gate.classify`: `BLOCK` is skipped and counted,
`CONFIRM` needs `approve(action)`, `ALLOW` goes to `provider.execute`. `"DONE"`
ends the episode; reset/evaluate/observe errors fail closed (NaN/inf -> 0.0).

## CLI and receipts

`savvy osworld list --tasks DIR` and `savvy osworld classify --results DIR`
(gate-on / gate-off failure classes). Each task appends one hash-only
`osworld.task` receipt (task id SHA-256, passed, failure class, steps, blocked).
