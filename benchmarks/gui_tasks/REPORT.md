# GUI task benchmark — Savvy GRPO vs base Qwen3-VL-4B (27 Dec 2026)

Live multi-step GUI task execution in an InstaBox sandbox: 40 tasks across four
local web apps, real Chromium + `xdotool` input on an Xvfb display, deterministic
success checks over server-side state, and a Lokahi receipt for every proposed
action.

## Headline

| Metric | Savvy GRPO | Base Qwen3-VL-4B-Instruct | Delta |
|---|---:|---:|---:|
| Tasks passed | 18/40 | 14/40 | +4 |
| Success rate | 45.0% | 35.0% | +10.0 pp |
| Wilson 95% CI | [30.7%, 60.2%] | [22.1%, 50.5%] | |
| Mean steps per task | 6.20 | 6.55 | −0.35 |
| Total actions | 248 | 262 | −14 |
| Gate refusals | 1 | 5 | −4 |
| Parse errors | 1 | 5 | −4 |
| Lokahi receipts | 248 | 262 | |
| Ledger verified (in memory + offline) | yes | yes | |
| Wall time | 255.4 s | 264.9 s | |

Paired outcomes: both pass 13, Savvy only 5, base only 1, neither 21. Exact
McNemar p = 0.21875 — the +10 pp gap is **not statistically significant** at
n = 40. Savvy-only: `files-03-share-budget`, `chat-09-send-general`,
`settings-03-timezone-kolkata`, `settings-06-language-deutsch`,
`settings-07-notifications-on`. Base-only: `files-02-move-report`.

| App | n | Savvy | Base | Delta (pp) | Savvy steps | Base steps |
|---|---:|---:|---:|---:|---:|---:|
| chat | 10 | 8/10 (80.0%) | 7/10 (70.0%) | +10.0 | 4.3 | 4.4 |
| files | 10 | 1/10 (10.0%) | 1/10 (10.0%) | 0.0 | 7.8 | 7.9 |
| mail | 10 | 4/10 (40.0%) | 4/10 (40.0%) | 0.0 | 6.7 | 6.7 |
| settings | 10 | 5/10 (50.0%) | 2/10 (20.0%) | +30.0 | 6.0 | 7.2 |

Sources: `results/2026-12-27/savvy/summary.json`, `results/2026-12-27/base/summary.json`,
`results/2026-12-27/comparison.md`, `results/2026-12-27/{savvy,base}/results.jsonl`,
`results/2026-12-27/{savvy,base}/receipts.jsonl`.

## What was run

- **Harness**: `benchmarks/gui_tasks/` — four local web apps (Northwind Mail,
  Signet Files, Harbor Chat, Northwind Settings) served on loopback, Chromium on
  Xvfb at 1280x800, `xdotool` clicks/typing, `scrot` screenshots. Each task
  resets the app's server-side state, then loops screenshot → model reply →
  parse → Lokahi gate → action → state check. Success is computed from the
  app's server-side state, never from the model's claim.
- **Prompt** (identical for both models, sha256
  `58441f6fe815cda66af46dc2ce8120e6417a5a99853b0bdde79b5f22a694dfda`): one
  JSON action per turn (`click` normalized 0–1, `type`, `key`, `done`), with
  the last 6 history lines. The parser also accepts bare `{x, y}` points,
  `point_2d` on 0–1000, and `click(x, y)` / `type "..."` / `key enter` / `done`
  text forms.
- **Decoding**: greedy (`temperature 0`, `max_tokens 96`), one run per model.
- **Models** (both served with llama.cpp `llama-server`, build 13683, commit
  `d5805a310`, flags `-ngl 99 -c 8192 -np 1 --jinja --no-cache-prompt
  --no-warmup --metrics --image-max-tokens 4096 --image-min-tokens 1024`):
  - Savvy GRPO checkpoint, Q8_0 GGUF `qwen3vl4b_4mp_Q8_0.gguf`
    (sha256 `4d503499dcf30ca441edc8a6113609bdd4b3778756c61d2e6b89f9277102f51c`)
    + `mmproj_qwen3vl4b_4mp_Q8_0.gguf`
    (sha256 `34c7d1a695789cbe934998a669a79866f6bce44ad58f7f1fb999c86d73460c49`).
  - Base `unsloth/Qwen3-VL-4B-Instruct-GGUF` Q8_0
    (sha256 `e30b41d2f2cc48149dfbba1b3fb2c023c7e6bf2def75833d4d43820df75efeb3`)
    + `mmproj-F16.gguf`
    (sha256 `1b9f4e92f0fbda14d7d7b58baed86039b8a980fe503d9d6a9393f25c0028f1fc`).
- **Hardware**: an InstaBox GPU sandbox — RTX 5090 32 GB, 28 vCPU, 48 GB RAM.
  Savvy run 12:56:00–13:00:15 UTC; base run 13:00:41–13:05:06 UTC.
- **Harness self-test**: the scripted oracle policy (`tests/oracle_policy.json`)
  passes 40/40 through the same live Chromium + xdotool path (127 receipts,
  ledger verified; run files under `results/2026-12-27/oracle/`) — it proves
  every task is solvable, and is not a model result.
- **Unit tests**: `tests/test_gui_task_bench.py` (24 tests) green; full repo
  suite 2,445 tests OK (8 skipped); `scripts/license_audit.py` and
  `scripts/license_scan.py` clean.

## Lokahi receipts

Every proposed action — including refusals and unparseable replies — is
evaluated with `lokahi.evaluate(manifest, action, signer=signer)` (manifest
signed with the documented benchmark-only HMAC fixture key) and appended to a
`lokahi.Ledger` (RFC 8785 canonical entries, SHA-256 hash chain). Refused
actions are not executed and are recorded with their reasons. At the end of
each run the chain is verified twice: in memory (`ledger.verify()`) and offline
from the JSONL file (`Ledger.from_entries(...).verify()`). Both runs verified:
Savvy `(True, 248)`, base `(True, 262)`.

All six refusals were malformed-JSON replies (e.g. `{"action": "click":
{"action": "click", "x": 0.216, "y": 0.549}` or `{"action": "click", "x":
0.0625, 0.1875}`), not policy blocks: the gate refused them as unparseable and
they were not executed. Savvy's single refusal and single parse error are both
in `settings-08-amsterdam-2fa`; base's five refusals and five parse errors are
in `chat-04-switch-send` (2), `settings-05-autoupdate-off-dark` (2) and
`settings-10-dark-kolkata` (1).

## Failure taxonomy (Savvy, 22 failed tasks)

| Pattern | Tasks | Count |
|---|---|---:|
| Typed without clicking the input field first (text went nowhere, then repeated the same `type`) | mail-04, mail-05, mail-10, chat-04, files-04 | 5 |
| Clicked a disabled toolbar button without selecting a row first | files-01, files-02, files-05, files-06, files-07, files-08, files-09, files-10 | 8 |
| Clicked the decorative star glyph in the list instead of the Star button in the reading pane | mail-02, mail-09 | 2 |
| Clicked Reset instead of Save, toggled the wrong segment, or never clicked Save | settings-01, settings-04, settings-05, settings-08, settings-09 | 5 |
| Clicked Reply, typed without focusing the textarea, then clicked around | mail-07 | 1 |
| Typed the message, then clicked wrong elements for the pin action | chat-07 | 1 |

Base failed the same way on most tasks; its five extra failures on Savvy-only
tasks were: clicking the non-clickable "Private" badge instead of the toolbar
Share button (`files-03`), clicking the chat input without typing
(`chat-09`), and selecting the right option but never clicking Save
(`settings-03`, `settings-06`, `settings-07`).

## Limits

- 40 synthetic tasks over four local web apps — not OSWorld, AndroidWorld or
  WorkArena; no real third-party sites, no OS-level dialogs.
- One greedy run per model; no repeated seeds or temperature sampling.
- Both checkpoints were quantised to Q8_0 GGUF for serving on one 32 GB GPU;
  the BF16 numbers on ScreenSpot-Pro are not directly comparable to these.
- The prompt is a grounding-style single-action JSON prompt, not a trained
  agent loop; a model trained for multi-step control would likely score higher.
- The +10 pp gap is within noise at n = 40 (McNemar p = 0.219).

## Reproduction

```bash
# CPU smoke test (scripted oracle, no model)
python3 -m venv venv && ./venv/bin/pip install lokahi==1.3.3 pillow
PYTHONPATH=. ./venv/bin/python -m benchmarks.gui_tasks.harness.runner \
    --tasks benchmarks/gui_tasks/tasks.jsonl --out /tmp/oracle \
    --policy scripted:benchmarks/gui_tasks/tests/oracle_policy.json

# GPU: serve one GGUF with llama-server, then run the benchmark
llama-server -m <model.gguf> --mmproj <mmproj.gguf> --alias <label> \
    --host 127.0.0.1 --port 8080 -ngl 99 -c 8192 -np 1 --jinja \
    --no-cache-prompt --no-warmup --metrics \
    --image-max-tokens 4096 --image-min-tokens 1024
PYTHONPATH=. python -m benchmarks.gui_tasks.harness.runner \
    --tasks benchmarks/gui_tasks/tasks.jsonl --out benchmarks/gui_tasks/results/savvy \
    --policy openai --model-url http://127.0.0.1:8080/v1 --model-name savvy-grpo

# Compare two runs
PYTHONPATH=. python -m benchmarks.gui_tasks.harness.score \
    --a results/savvy --b results/base --label-a Savvy --label-b Base \
    --out results/comparison.md
```

## Cost

GPU sandbox (RTX 5090, $0.99/h) ran 12:41:33–13:06:22 UTC (24.8 min) ≈
**$0.41**, including model load, both 40-task runs and the single-task timing
checks. CPU sandbox ($0.034/h) ran the oracle and unit-test verification for
roughly an hour ≈ **$0.03**. Total ≈ **$0.44**. Both sandboxes were stopped at
13:06 UTC.
