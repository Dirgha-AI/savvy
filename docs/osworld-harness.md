# OSWorld-class task harness

`savvy.osworld` is Savvy's side of an OSWorld-shaped evaluation: it loads an
OSWorld task (`task.json`), resets the desktop through an injected provider,
runs an agent step loop through the safety gate, evaluates the result, and
writes the OSWorld result layout so `savvy.failure_classifier` can classify
every failure.

It is the **driver and adapter**, not a VM: the provider that resets a desktop
and runs the evaluator is injected, so the same runner works against an OSWorld
VM adapter, a container desktop, or a deterministic test fixture. Nothing in
this module launches a VM, opens a socket, or touches a real desktop.

## Tasks

A task is an OSWorld `task.json`:

```json
{"id": "chrome-1", "instruction": "Open the settings page",
 "snapshot": "clean", "evaluator": {"func": "check_settings", "result": {}},
 "config": [], "related_apps": ["chrome"]}
```

`load_task(path)` reads one task directory or JSON file; `load_tasks(path)`
reads a JSON/JSONL list, a single task directory, or a tree of
`domain/task_id/task.json` directories. Invalid ids, a missing instruction, a
malformed evaluator or config fail closed with `OsworldError`.

## Driver

```python
from savvy.osworld import OsworldProvider, load_tasks, run_suite, check_baseline

class MyVM(OsworldProvider):
    def reset(self, task): ...        # restore task.snapshot
    def execute(self, action, task): ...  # run pyautogui-style action
    def evaluate(self, task): ...     # return 0.0..1.0

summary = run_suite(load_tasks("tasks/"), provider=MyVM(),
                    agent=lambda task, step, obs: "pyautogui.click(10, 10)",
                    out_dir="out/", receipts_path="receipts.jsonl")
ok, message = check_baseline(summary, json.load(open("baseline.json")))
```

Each task writes the OSWorld directory layout under `out_dir/<task id>/`:

| File | Contents |
|---|---|
| `traj.jsonl` | one JSON line per step: `step`, `action`, `response` (`ok`, `blocked`, `needs_approval`, `done`, `error`, `parse_failed`) |
| `result.txt` | the evaluator score in `[0, 1]` |
| `savvy_summary.json` | `blocked`, `confirm_blocked`, `parse_failed`, `done`, `steps`, `result`, `max_steps` |

`result.txt` and `savvy_summary.json` feed `classify_osworld_task`; a task with
no result (reset failure) classifies as `setup_error`, gate refusals as
`gate_refusal`, repeated clicks or focus-less typing as `ui_state_precondition`,
and so on. `summary.json` holds the score, per-domain totals, failure classes
and a per-task pass map for the baseline gate.

## Gate routing

Every agent action is classified with `savvy.gate.classify` before dispatch
(`pyautogui.click`/`write`/`press` map to click/type/key, anything else to
script):

- `BLOCK` — skipped, counted in `blocked`, never sent to the provider;
- `CONFIRM` — skipped unless an `approve(action)` callable returns true,
  counted in `confirm_blocked`;
- `ALLOW` — sent to `provider.execute`.

`"DONE"` ends the episode without consuming an action step. A provider reset or
evaluator exception fails closed (score `0.0`), never raises through the suite.

## CLI

```bash
savvy osworld list --tasks tasks/          # ids, domains, evaluator names
savvy osworld classify --results out/      # gate-on / gate-off failure classes
```

## Receipts

Each task appends one hash-only `osworld.task` receipt: SHA-256 of the task id,
passed flag, failure class, step count and blocked count. No instruction text,
screenshot or raw action is recorded.
