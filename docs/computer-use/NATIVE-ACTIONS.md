# Native VLM action protocol and loop

Savvy's governed multi-step loop for native GUI agent models: one reply is a
thought plus one action, every action passes the same gate, pre-verify, mode
and receipt ladder as the rest of Savvy, and the run ends on `finished()`,
`call_user()`, a refusal, or the step budget. Dry-run is the default: actions
are parsed, gated and receipted, and nothing is dispatched until a live mode
and an executor are wired.

Modules: `src/savvy/native_actions.py` (parser), `src/savvy/native_loop.py`
(loop, transports, history, trace), `src/savvy/model_profiles.py` (static
model metadata), `src/savvy/native_cli.py` (`savvy run`, `savvy models`).

## 1. Reply format

```text
Thought: <one sentence plan and target>
Action: <one action from the action space>
```

`Action:` may also be a JSON object (`{"action": "click", "x": 100, "y": 200}`,
`{"point_2d": [250, 750]}`) or a `<tool_call>` block with a `computer_use`
call. Malformed, unknown or out-of-range replies fail closed to `None` and the
loop records `parse_failed` (and reflects once if the reflection budget allows).

## 2. Action space

| Native action | Savvy kind | Gate class | Notes |
|---|---|---|---|
| `click` / `left_single` / `tap` | `click` | write / allow | point or box (centre) |
| `left_double` / `double_click` | `double` | write / allow | point or box |
| `right_single` / `right_click` | `right_click` | write / allow | point or box |
| `drag` / `select` | `drag` | write / allow | `start_box`/`start_point` + `end_box`/`end_point` |
| `scroll` | `scroll` | write / allow | point + `direction` in up/down/left/right |
| `type` | `type` | write / allow | `content`; credential text is blocked |
| `hotkey` | `press` | write / allow | `key='ctrl c'` (chord) |
| `press` / `key` / `press_enter` | `key` | write / allow | `key='enter'` (single key) |
| `keydown` / `hold` | `hold` | write / allow | `key='shift'` (key down) |
| `keyup` / `release` | `release` | write / allow | `key='shift'` (key up) |
| `wait` | `wait` | read / allow | re-observes on the next step |
| `finished` / `terminate` | `done` | read / allow | ends the run as `done` |
| `call_user` / `ask_user_question` | `call_user` | read / allow | ends the run as `user_input_required` |
| `long_press` | `long_press` | write / allow | point or box |
| `open_app` | `launch` | write / allow | `app_name` |
| `press_home` / `press_back` | `home` / `back` | write / allow | |
| `move` / `hover` / `mouse_move` | `move` | read / allow | point |
| `visit_url` | `navigate` | write / allow | URL goes through the domain guard |
| `run` / `shell` / `exec` / `terminal` | `script` | write / allow | hybrid SDK; hard rules still block |
| `tool` / `mcp` | `api` | write / allow | hybrid SDK; JSON payload `{name, arguments}` |

The gate is exhaustive: an unknown kind fails closed with
`unsupported action kind`. `script` and `api` actions go through the same
`classify()` call as GUI actions, so destructive shell commands, credential
text and domain-guard refusals block, and `sudo`/send/spend surfaces require
confirmation, before anything runs.

## 3. Coordinates

Coordinates are normalized to `[0, 1]`; a point becomes pixels only when the
observation size is known (`NativeAction.to_action(width, height)`).

| Model family | Coordinate space | Parser rule |
|---|---|---|
| `ui-tars` | 0-1000 relative | values in `[0, 1]` kept as normalized; a 4-number box uses its centre |
| `qwen3-vl` | 0-1000 relative | same; JSON `point_2d` / `coordinate` / `x`,`y` |
| `qwen2.5-vl` | absolute pixels in the model input frame | `width`/`height` required; out-of-frame rejected |
| `fara` | 0-1000 display space | `<tool_call>` `computer_use` JSON |
| unknown | 0-1000 relative | generic fallback |

Out-of-range values, negative values, wrong arity and non-numeric placeholders
(`(x1,y1)`) return `None`.

## 4. History window

`build_native_messages()` builds the chat messages for one step:

1. system: the family's action template with the instruction (`computer_use`
   or `mobile_use`; `allow_tools=True` appends the hybrid `run`/`tool` lines);
2. for each prior step: the observation (an image for the last
   `max_observations - 1` steps), the assistant's `Thought`/`Action`, and a
   `Result: <status> (<reason>)` message, plus any `Reflection:` line;
3. the current observation and `Step k of N`.

Oldest step groups are dropped when the text history exceeds
`max_history_chars` (default 12,000); the current observation is always last.
Frames are sent as data URLs only when the bytes are PNG or JPEG, or when the
embedding passes a `frame_encoder`.

## 5. Loop outcomes

`NativeLoop.run()` returns a `RunResult` with `status` in:

| Status | Meaning |
|---|---|
| `done` | the model emitted `finished()`; `final_text` carries its content |
| `user_input_required` | the model emitted `call_user()`; nothing was dispatched |
| `needs_approval` | a CONFIRM-class action needs `approved=True` |
| `blocked` | gate refusal, missing executor, or tool executor error |
| `verify_failed` | the click point did not verify against the element table |
| `identity_failed` / `readback_failed` | live actuator identity or read-back refusal |
| `parse_failed` | the reply had no valid action after the reflection budget |
| `precondition_blocked` | a precondition/state check blocked the action after the reflection budget |
| `model_error` / `observe_failed` | transport or observer failure (fail closed) |
| `step_budget_exhausted` | `max_steps` reached without `finished()` |

A refused or failed action appends a reflection to the history and the model
gets another attempt, up to `max_reflections` (default 2). `needs_approval`
stops immediately; pass `approved=True` (CLI `--approve`) to let the gate's
confirmation pass for that run.

## 6. Receipts and trace

Every step appends one hash-chained receipt: `actuation` (GUI actions through
the actuator), `native.done`, `native.call_user`, `native.tool_dry_run`,
`native.tool_executed`, `native.tool_blocked`, `native.tool_needs_approval`,
`native.tool_error`, `native.precondition_blocked`. Receipts carry hashes,
lengths and fixed reason codes, never raw action text, typed content or
credentials. `RunResult.receipts_verified` is the result of `verify()` on the
receipt file.

`--trace PATH` writes JSONL: one `{"type": "step", ...}` line per step and a
final `{"type": "summary", ...}` line. Trace text is redacted: known vault
secrets are scrubbed and credential-like text becomes `[redacted credential]`.
The CLI has no vault, so `savvy run` trace redaction is pattern-based
(`is_credential_text`); an embedding that passes a `vault` to `NativeLoop`
also gets value-level scrubbing.

## 7. Safety posture

- **Dry-run default.** `savvy run` never dispatches; `--live` is refused by
  the CLI because it has no executor. Live dispatch is a library call with an
  injected executor (and, for writes, an identity gate and read-back probe).
- **Gate before dispatch.** Every action is classified by `gate.classify()`;
  unknown kinds fail closed.
- **Pre-verify.** A click point is resolved to the smallest enabled element
  containing it and checked by the actuator's verifier. Pixel-only models with
  no element table can opt into `BoundsVerifier(width, height)` (frame-bounds
  check, confidence 0.5) composed with `GeometryVerifier`.
- **No raw text in receipts.** Only hashes, lengths and fixed codes.

## 8. CLI

```bash
savvy models list
savvy models show ui-tars-1.5-7b --json
savvy models default --json

# Offline dry run with a scripted transcript
savvy run --instruction "Search for the quarterly report" \
  --script examples/native_run_script.jsonl \
  --trace /tmp/savvy-native-trace.jsonl \
  --receipts /tmp/savvy-native-receipts.jsonl --json

# Dry run against a served OpenAI-compatible endpoint
savvy run --instruction "Open settings" \
  --base-url http://127.0.0.1:8000/v1 --model ui-tars-1.5-7b

# Dry run with a screenshot and the adaptive two-pass zoom + click verifier
savvy run --instruction "Click Save" --base-url http://127.0.0.1:8000/v1 \
  --model qwen3-vl-8b --frame /tmp/shot.png --zoom

# Disable precondition/state checks for one run
savvy run --instruction "Click Save" --script script.jsonl --no-preconditions

# Parse a native reply and render pyautogui code for an OSWorld-style runner
savvy parse "Action: click(start_box='<|box_start|>(500,500)<|box_end|>')" \
  --native --width 1280 --height 800 --pyautogui --json
```

Exit codes: `0` when the run ends `done`, `1` for any other status or a
refused `--live`, `2` for usage errors.

**pyautogui interop.** `to_pyautogui(action, width, height, input_swap=False)`
renders one parsed action as pyautogui code using the same conventions as the
UI-TARS `parsing_response_to_pyautogui_code` helper (pixel coordinates from the
normalized point, `hotkey` split on spaces, clipboard paste when `input_swap`
is true, trailing newline presses enter, `finished` renders as `DONE`). It is
code generation only: Savvy never executes the generated string, and actions
pyautogui cannot express render as a single-line comment. `hotkey` keys are
split on spaces (`ctrl c`), matching the UI-TARS helper; `ctrl+c` is a single
token and should be written with a space.

## 9. Library

```python
from savvy.native_loop import NativeLoop, ScriptedTransport, StaticObserver
from savvy.receipts import ReceiptLog

receipts = ReceiptLog("/tmp/receipts.jsonl")
loop = NativeLoop(receipts=receipts, transport=ScriptedTransport(replies),
                  model="ui-tars-1.5-7b", observer=StaticObserver(),
                  mode="dry-run", max_steps=10, max_reflections=2)
result = loop.run("Search for the quarterly report", trace_path="/tmp/trace.jsonl")
print(result.status, result.receipts, result.receipts_verified)
```

`OpenAICompatibleTransport(base_url, model, api_key=...)` is the explicit
network transport; core imports never instantiate it.

## 10. Events, cancellation and SDK adapter

`NativeLoop` emits a JSONL event stream (`events_path=...`, `on_event=...`,
`savvy run --events <path>`) with the same redaction as the trace:

| Event | Fields |
|---|---|
| `run_started` | redacted instruction, model, mode, max_steps, `sdk_status: RUNNING` |
| `step_started` | step |
| `observation` | step, width, height, frame sha256 |
| `model_reply` | step, redacted thought and action text, model latency ms |
| `action` | step, action name, status, reason, receipt hash, step latency ms |
| `reflection` | step, redacted reflection text |
| `error` | step, error kind, redacted message (also passed to `on_error`) |
| `run_finished` | status, `sdk_status`, steps, receipts, reflections, total ms |

`RunStatus` is the SDK-style status flow (`INIT`, `RUNNING`, `END`, `MAX_LOOP`,
`CANCELLED`, `ERROR`, `NEEDS_APPROVAL`, `USER_INPUT_REQUIRED`, `BLOCKED`);
`RunResult.sdk_status` maps the detailed loop status onto it and every
`StepRecord` / `RunResult` carries `elapsed_ms`. An exception raised by an
`on_event` or `on_error` callback never breaks the run; it is recorded in
`loop.events` as a `callback_error` entry (not emitted to the callback).

Cancellation: `loop.abort()` (or a shared `threading.Event` passed as
`cancel_event`) stops the loop before the next step and before any dispatch
after a model reply; the run ends `cancelled` with `sdk_status: CANCELLED`.
`loop.reset_abort()` clears the request.

`OperatorAdapter(operator, width=..., height=...)` bridges a UI-TARS-SDK-style
operator (`screenshot()` returning `base64` plus optional `width`/`height`, and
`execute(params)`) to Savvy's observer/executor interfaces; the live loop still
fails closed on identity without a planned target context.

## 11. Inference-time scaling (Best-of-N)

`NativeLoop(best_of_n=N)` samples `N` model replies per step (default `1`) and
chooses one deterministically with a lexicographic key:

1. a parseable action beats an unparseable reply;
2. a gate `ALLOW` beats `CONFIRM`, which beats `BLOCK` — the gate tier is
   dominant, so a scorer cannot lift a blocked sample above an allowed one;
3. an optional `sample_scorer(native_action, observation) -> float` breaks
   ties within the same gate tier (a verifier or reward model can be plugged
   in; an exception in the scorer is ignored and counts as `0.0`);
4. ties go to the earliest sample.

Each `StepRecord` records `samples` (the number of successful replies) and
`chosen` (the index of the chosen reply among the `N` attempts); the event
stream emits one `model_reply` per successful sample with `sample` and
`chosen` flags. `--best-of-n N` exposes it on `savvy run`; `N < 1` is a usage
error. A transport error on one sample is tolerated when another sample
succeeds; all samples failing is `model_error`.

## 12. Task completion verification

A model's `finished()` claim is not taken on trust when a task verifier is
configured (`NativeLoop(task_verifier=...)`, `savvy run --verify-file <path>`
or `--verify-text <text>`). A verifier is a callable or an object with
`verify(observation, final_text) -> (ok, reason)`; the built-ins in
`savvy.task_verify` are `FileExistsVerifier(path)`, `TextContainsVerifier(needle)`
and `AllOfVerifier(*verifiers)`. They are deterministic — no model, no network.
A verifier must return a `(ok, reason)` pair; a bare `bool` fails closed as
`verifier error: TypeError`.

- Verified: the run ends `done`, `RunResult.task_verified` is `True`, and the
  `native.done` receipt carries `task_verified: true`.
- Not verified: the step is recorded `task_unverified` with a
  `native.done_unverified` receipt, a reflection is appended and the model gets
  another attempt (bounded by `max_reflections`); when the budget is exhausted
  the run ends `task_unverified` with `task_verified: False` and
  `sdk_status: ERROR`.
- A verifier exception fails closed as `verifier error: <Type>`.
- Without a verifier `task_verified` is `None` (unchanged behaviour).

## 13. Trajectory export and import

`savvy.native_trajectories` writes one trajectory as JSONL for offline review,
evaluation or training-data curation: a header row (`type: "trajectory"`,
deterministic `trajectory_id`, instruction, model, status, `sdk_status`,
`task_verified`, counts) followed by one `type: "step"` row per loop step
(observation sha256, thought, parsed action, raw action text, status, reason,
reflection, receipt hash, `samples`, `chosen`, `elapsed_ms`). Text passes
through the same redaction as the trace; receipts are never copied, only their
hashes.

```bash
savvy run --instruction "Search for the quarterly report" \
  --script examples/native_run_script.jsonl \
  --export-trajectories /tmp/savvy-trajectory.jsonl
savvy trajectories show /tmp/savvy-trajectory.jsonl --json
```

`load_trajectory(path)` validates the header, step numbering, trajectory id
and step count, and raises `ValueError` on a malformed file. `trajectory_rows`
and `export_trajectory` take a required keyword-only `secrets` tuple: pass
`known_secret_values(vault)` when the run used a vault (the CLI wires this up
itself) or `()` when it did not; credential patterns are always redacted.

## 14. Memory recall and write-back

`NativeLoop(memory=..., memory_limit=3, memory_write=False)` connects a
`SessionMemory` (or any object with `search(query, limit)` and optionally
`add(text, tags=..., task_id=...)`):

- **Recall:** at run start the loop searches memory with the instruction,
  takes up to `memory_limit` notes, redacts them like the trace and appends a
  `## Relevant prior experience` block to the system prompt. Notes are added
  whole until the 2,000-character block budget is reached (a note that would
  overflow is dropped, never cut mid-line); `memory_recalled` counts the notes
  actually kept. `memory_limit=0` disables recall; a search failure is ignored
  (the run continues without memory). `RunResult.memory_recalled` and the
  `run_started`/`run_finished` events report the kept count.
- **Write-back:** with `memory_write=True`, a run that ends `done` stores one
  short note (`"<instruction> -> <final text>"`, tags `native`, `done`,
  task id `native`) through `memory.add`. The note passes through the same
  credential-pattern and vault-secret redactor as the trace before it is
  stored, so the memory file never holds raw credential text or vault values;
  a rejected or failed write is ignored and never changes the run outcome.

```bash
savvy run --instruction "Search for the quarterly report" \
  --script examples/native_run_script.jsonl \
  --memory /tmp/savvy-memory.json --memory-write
```

`--memory-write` without `--memory` is a usage error (exit 2). The run result
is printed before the memory file is saved; a save failure reports the error
and exits 2.

## 15. Precondition and state checks

Before a proposed action is dispatched, `PreconditionChecker`
(`src/savvy/preconditions.py`) compares it with the current observation and
the recent step history. A blocked action is not dispatched: the loop appends
a `precondition_blocked` step with a hint for the model, writes a
`native.precondition_blocked` receipt, increments `precondition_blocks`, and
lets the model retry (bounded by `max_reflections`; when the budget is spent
the run ends `precondition_blocked`).

| Kind | Fires when | Needs |
|---|---|---|
| `empty_type` | a `type` action has no text | always |
| `disabled_target` | a click point falls inside a known disabled element | element table |
| `type_without_focus` | a `type` action runs while the observation exposes editable elements and neither the observation nor the last two steps show focus in one | element table |
| `repeat_noop` | a click lands within `noop_radius_px` (default 12 px) of a click that already ran and left the frame unchanged | live mode + frame hash |
| `repeat_action` | the same action is proposed again while the screen has not changed since the previous attempt | live mode + history |

Checks only fire on evidence: an observation with no elements (pixel-only) or
a dry-run loop with a static observer passes through to the gate, so existing
dry-run transcripts behave as before. `NativeLoop(preconditions=False)` or
`savvy run --no-preconditions` disables the checks; `precondition_checker=`
injects a configured `PreconditionChecker(noop_radius_px=..., repeat_window=...)`.
`StepRecord.precondition` carries the kind on blocked steps and
`RunResult.precondition_blocks` counts them.

## 16. Status

`Real` in `GAP-MATRIX.md` (CU-51 to CU-65): implemented and exercised by
deterministic tests with a scripted transport, a static observer and a fake
executor. Live desktop/browser/phone execution is still CU-49 (Missing); the
loop's live path is exercised with a fake actuator and fails closed on
identity without a planned target context.
