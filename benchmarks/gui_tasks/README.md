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

## State-aware agent loop (`--loop state`, default)

The 27 Dec 2026 single-action path (`--loop single`) sent one screenshot and a
flat text history; a 4B grounder repeated no-op clicks on disabled toolbar
buttons and typed into unfocused fields. `--loop state` adds a 3-step
state-aware agent loop (`harness/agent_loop.py`, `harness/ui_probe.py`,
`harness/overlay_hud.py`, `apps/probe.js`):

- **3-step screenshot/action history** — the last three screens (oldest first,
  current last) are sent as separate images in one chat turn, and the prompt
  carries the last three actions with their target and outcome (screen
  changed / NO-OP / blocked / repaired).
- **Precondition checks** — `apps/probe.js` (injected by `apps/server.py
  --probe` before `</body>`; the runner passes `--probe` for `--loop state`
  only) pushes a DOM snapshot to `POST /api/<app>/probe` on every change:
  focused element, visible text fields, buttons with enabled/disabled state,
  rows with selected state. Before a `type` the loop checks for a focused
  editable and clicks the right field if none is focused. Typing policy: a
  `type` action fills the focused empty field; if the focused field is
  already filled, the loop advances to the next empty field in DOM order (no
  wrap-around); if none follows, it selects all (`ctrl+a`) and replaces the
  focused field's text. The model chooses the text and the order; the loop
  routes each `type` to the field. Before a `click` it hit-tests the
  snapshot: a disabled button is not clicked, the step is recorded as
  `blocked: disabled_target`, and the next prompt names the button and the
  reason ("no row is selected"). If the probe has not reported yet
  (`seq == 0`), probe-dependent checks are skipped and the prompt says so.
- **No-op recovery** — after every executed action the screen is compared
  before/after (sha256 + 64x40 grayscale mean abs diff; unchanged when the
  diff is ≤ 0.02, which separates byte-identical no-ops from small real
  changes such as a "Saved" label or a focus ring). An unchanged screen marks
  a click as NO-OP, blocks repeats of the same coordinates (14 px radius)
  until the screen changes, and feeds a recovery hint into the next prompt.
- **On-screen target overlay HUD** — before a write/spend/destructive step
  (typing, keys, any button click; destructive verbs such as Delete, Send,
  Save, Move, Rename, Share, Create, Reset are matched as whole words and
  labelled DESTRUCTIVE) the page draws an amber circle around the planned
  target (banner-only for `key` actions, which have no target point) plus a
  crisp amber `CONFIRM / STOP (Esc×2)` banner for a 0.4 s dwell. The runner
  captures one overlay screenshot as evidence, polls the stop flag (two
  Escape presses in the page or `POST /api/<app>/overlay/stop`) before,
  during and after the dwell, and hides the overlay before the action
  executes; a stop aborts the action before it touches the desktop.

Every proposed action and every precondition repair click still goes through
the Lokahi gate and the hash-chained ledger (repair clicks carry the purpose
suffix `:repair` and the loop fields in the receipt `extra`). `--loop single`
reproduces the 27 Dec 2026 baseline prompt path unchanged (prompt sha256
`58441f6f…`).

Flags: `--loop {state,single}`, `--history-steps 3`, `--no-history-images`,
`--no-preconditions`, `--no-noop-recovery`, `--no-overlay`,
`--overlay-dwell 0.4`, `--noop-radius 14`, `--screen-diff-threshold 0.02`.

Dry run (CPU, no model): `tests/naive_policy.json` is a scripted policy that
reproduces the SANC-290 failure modes (typing without focusing the field,
clicking a disabled toolbar button, repeating the no-op until a Recovery hint
arrives). With `--loop single` it fails the 8 tasks; with `--loop state` it
passes 8/8 through the same live Chromium + xdotool path (8 precondition
blocks, 6 precondition repairs, 20 overlay HUDs, ledger verified). The oracle
policy passes 40/40 with `--loop state` (83 overlay HUDs shown, ledger
verified).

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

# state-aware loop dry run: naive policy fails with --loop single, passes with --loop state
PYTHONPATH=. ./venv/bin/python -m benchmarks.gui_tasks.harness.runner \
    --tasks benchmarks/gui_tasks/tasks.jsonl \
    --only chat-04-switch-send,files-04-new-folder,mail-04-reply-priya,mail-05-compose-ops,files-01-rename-notes,files-08-star-report,files-05-delete-logo,files-02-move-report \
    --out /tmp/naive-state \
    --policy scripted:benchmarks/gui_tasks/tests/naive_policy.json --loop state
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
PYTHONPATH=src python -m unittest tests.test_gui_task_bench tests.test_gui_agent_loop -v
```

The unit tests cover the task pack (40 tasks, 4 apps, every task starts
unsolved and is solvable through the state actions), predicates, the action
parser, scoring, the Lokahi gate/ledger (skipped when `lokahi` is not
installed), and the state-aware loop: UI-state hit testing and summaries,
risk classification, the 3-step history window, focus/advance/duplicate-type
preconditions, disabled-target and repeat-no-op blocking, no-op recovery,
overlay show/stop/screenshot, multi-image client payloads, and the
probe/overlay server endpoints. They need no display, Chromium or GPU.
