# Savvy GUI task benchmark (live multi-step execution)

A reproducible, live-GUI task-completion benchmark for Savvy and base
Qwen3-VL-4B. It runs **inside an InstaBox sandbox**: four local web apps are
served on loopback, opened in Chromium on an Xvfb display, driven with real OS
input (`xdotool`), and scored from each app's server-side state. Every proposed
action is gated by **Lokahi** and appended to a hash-chained ledger that is
verified offline at the end of the run.

This is the task-completion layer that the ScreenSpot grounding numbers do not
cover: 40 tasks across 4 apps, each with a deterministic success check.

## What is in the pack

| App | File | Tasks | What it exercises |
|---|---|---:|---|
| Northwind Mail | `apps/mail.html` | 10 | open, star, archive, delete, reply, compose (typing) |
| Signet Files | `apps/files.html` | 10 | select, rename, move, share, star, delete, new folder |
| Harbor Chat | `apps/chat.html` | 10 | switch channel, send, pin, react, delete, status |
| Northwind Settings | `apps/settings.html` | 10 | toggles, choice groups, save (draft vs committed state) |

`tasks.jsonl` holds one task per line:

```json
{"id": "mail-04-reply-priya", "app": "mail", "instruction": "Open the message from Priya Raman, reply with 'Sounds good, see you at 3.', and send the reply.", "max_steps": 10, "success": [{"all": [{"path": "sent[to=priya@northwind.example].body", "op": "contains", "value": "Sounds good, see you at 3."}, {"path": "sent[to=priya@northwind.example].subject", "op": "contains", "value": "Design review moved to 3:00 PM"}]}], "tags": ["reply", "typing", "multi-step"]}
```

- `setup` (optional) overrides the app's default initial state for that task.
- `success` is a list of deterministic checks over the app's server-side state
  (`eq`, `ne`, `contains`, `absent`, `exists`, `count_eq`, `matches`, plus
  `all` / `any` / `not`). The model's own claim of completion is never scored.
- `max_steps` bounds the episode (6–12 steps).

## Protocol (identical for every model)

At each step the runner sends the 1280x800 screenshot and this prompt:

```text
You are a GUI agent controlling a desktop app shown in a 1280x800 screenshot.
Complete the task by replying with exactly one JSON action per turn.

Actions:
- Click: {"action": "click", "x": <0-1>, "y": <0-1>}  (normalized: x = pixel_x / 1280, y = pixel_y / 800)
- Type:  {"action": "type", "text": "<text>"}  (types into the focused input; click the input first)
- Key:   {"action": "key", "key": "enter"}  (one of: enter, tab, escape, backspace, ctrl+a)
- Done:  {"action": "done"}  (when the task is complete)

Rules:
- Reply with ONLY the JSON object, no prose.
- Click the centre of the target element.
- To fill a field: click the field, then type the text.
- After typing, press enter or click the submit/send button.
- Do not repeat an action that did not change the screen.

Task: <instruction>
Step <k> of <max_steps>.
History:
- <last actions and results>
```

The parser (`harness/actions.py`) is shared by all models and also accepts the
Qwen3-VL family variants: a bare `{"x": .., "y": ..}` point (the Savvy
grounding format), `{"point_2d": [x, y]}` on the 0-1000 scale, and
`click(x, y)` / `type "..."` / `key enter` / `done` text forms. Normalized
0-1 coordinates are used for `{"x", "y"}`; `point_2d` is read on 0-1000;
`click(x, y)` text is read as pixels when inside the viewport.

## Lokahi receipts for every action

`harness/lokahi_gate.py` builds a signed Lokahi manifest (`lokahi==1.3.3`):

- tools: `gui.click` (read), `gui.type` (write), `gui.key` (write), `gui.done` (read)
- permitted features: `viewport`, `text`, `key`, `done`
- forbidden targets: `out_of_bounds`, `oversized_input`, `unparseable`, `unknown_action`

Every proposed action — including unparseable replies and out-of-bounds clicks
— is evaluated with `lokahi.evaluate(manifest, action, signer=signer)` and
appended to a `lokahi.Ledger` (RFC 8785 canonical entries, SHA-256 hash chain).
A refused action is **not executed** and is recorded in the ledger with its
reason. At the end of the run the chain is verified twice: in memory
(`ledger.verify()`) and offline from the JSONL file
(`Ledger.from_entries(...).verify()`).

The manifest is signed with a documented benchmark-only HMAC key
(`savvy-gui-bench-manifest-key-2026-12-27`): a reproducibility fixture, not a
secret and not a production trust anchor.

## Running

On a CPU box (smoke test, no model):

```bash
python3 -m venv venv && ./venv/bin/pip install lokahi==1.3.3 pillow
PYTHONPATH=. ./venv/bin/python -m benchmarks.gui_tasks.harness.runner \
    --tasks benchmarks/gui_tasks/tasks.jsonl \
    --out /tmp/oracle \
    --policy scripted:benchmarks/gui_tasks/tests/oracle_policy.json
```

`tests/oracle_policy.json` is a scripted click/type policy for all 40 tasks. It
is a harness self-test (every task is solvable through the real Chromium +
xdotool path), not a model result.

On a GPU box, serve one model and run the benchmark against it. Either a
greedy BF16 server (transformers) or an OpenAI-compatible GGUF server
(`llama-server`):

```bash
# terminal 1 — greedy BF16 server (transformers)
python benchmarks/gui_tasks/harness/serve_vlm.py --model <hf-model-or-path> --port 8000

# terminal 1 alternative — GGUF via llama.cpp (what the 27 Dec 2026 runs used)
llama-server -m <model.gguf> --mmproj <mmproj.gguf> --alias <label> \
    --host 127.0.0.1 --port 8080 -ngl 99 -c 8192 -np 1 --jinja \
    --no-cache-prompt --no-warmup --metrics \
    --image-max-tokens 4096 --image-min-tokens 1024

# terminal 2 — benchmark
PYTHONPATH=. python -m benchmarks.gui_tasks.harness.runner \
    --tasks benchmarks/gui_tasks/tasks.jsonl \
    --out benchmarks/gui_tasks/results/<run> \
    --policy openai --model-url http://127.0.0.1:8080/v1 --model-name <label>
```

Compare two runs:

```bash
PYTHONPATH=. python -m benchmarks.gui_tasks.harness.score \
    --a benchmarks/gui_tasks/results/2026-12-27/savvy \
    --b benchmarks/gui_tasks/results/2026-12-27/base \
    --label-a Savvy --label-b Base \
    --out benchmarks/gui_tasks/results/2026-12-27/comparison.md
```

Requirements on the box: `Xvfb`, `chromium`, `xdotool`, `scrot`, Python 3.11+,
`lokahi==1.3.3`, and for the model server `torch`, `transformers>=4.55`,
`pillow`. No network is used by the apps (loopback only).

## Results (27 Dec 2026)

Both checkpoints served as Q8_0 GGUF with `llama-server` (build 13683), greedy
decoding, one run each on an RTX 5090 box:

| Model | Passed | Success | Wilson 95% CI | Mean steps | Actions | Refusals | Parse errors | Receipts | Ledger |
|---|---:|---:|---|---:|---:|---:|---:|---:|---|
| Savvy GRPO | 18/40 | 45.0% | [30.7%, 60.2%] | 6.20 | 248 | 1 | 1 | 248 | verified |
| Base Qwen3-VL-4B-Instruct | 14/40 | 35.0% | [22.1%, 50.5%] | 6.55 | 262 | 5 | 5 | 262 | verified |

Delta +10.0 pp (+4 tasks); paired both pass 13, Savvy only 5, base only 1,
neither 21; exact McNemar p = 0.21875 (not significant at n = 40). Per app:
chat 8/10 vs 7/10, files 1/10 vs 1/10, mail 4/10 vs 4/10, settings 5/10 vs
2/10. The scripted oracle passes 40/40 through the same live path (harness
self-test, not a model result; run files under `results/2026-12-27/oracle/`). Full write-up, failure taxonomy, limits and
cost: [`REPORT.md`](REPORT.md); raw runs under `results/2026-12-27/`.

## Outputs

Each run directory contains:

- `results.jsonl` — one row per task: verdict, steps, every action with its
  Lokahi verdict/reasons and ledger seq/hash, final state digest and state.
- `receipts.jsonl` — the Lokahi ledger (one hash-chained entry per action).
- `summary.json` — success rate, Wilson 95% CI, mean steps, refusals, parse
  errors, receipts count, ledger verification, per-app breakdown, wall time.
- `state/<app>.json` — the final server-side state of each app.

## Tests

```bash
PYTHONPATH=src python -m unittest tests.test_gui_task_bench -v
```

The unit tests cover the task pack (40 tasks, 4 apps, every task starts
unsolved and is solvable through the state actions), predicates, the action
parser, scoring, and the Lokahi gate/ledger (skipped when `lokahi` is not
installed). They need no display, Chromium or GPU.
