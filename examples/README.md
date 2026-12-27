# Embedding Savvy

`embed_savvy.py` is the smallest complete integration: one `Savvy` facade with every
plug injected, the whole loop (`start -> observe -> decide -> plan -> act -> status -> stop`)
run in dry-run, and the hash-chained receipts verified at the end.

## What the example shows

- **One facade, no hidden wiring.** `Savvy(config, receipts, decider=..., observer=...,
  planner=..., actuator_executor=..., verifier=...)` owns nothing it was not given.
- **Dry-run by default.** `SavvyConfig(mode="dry-run")` plans and verifies actions but
  dispatches nothing -- the executor is wired in and still never called.
- **A scripted planner.** `ScriptedTransport` implements the planner `Transport`
  protocol (`stream(messages, model)`), and `LinePlanner` parses its lines
  (`click 10 20`, `press #1`, `done "summary"`) through the real grammar.
- **A fake screen.** `Observer(capture=lambda w, h: bytes(w * h))` produces a small
  gray frame without touching the display.
- **Grounded actuation.** `GeometryVerifier` accepts the click point only because it
  falls inside the grounded element's bounds, and the outcome records the rendered
  command.
- **Receipts you can audit.** Every step appends to a JSONL hash chain, and
  `verify(path)` re-walks it.

## Run it

From the repository root:

```powershell
python examples\embed_savvy.py
```

No install and no dependencies beyond the standard library: the script prepends
`../src` to `sys.path` itself. Expected output (the receipt path varies):

```text
== Savvy embed example (dry-run) ==
config   Savvy(SavvyConfig(mode='dry-run', ..., api_key=unset), state='idle', components=['actuator_executor', 'decider', 'observer', 'planner', 'verifier'])
start    {'state': 'listening', 'mode': 'dry-run'}
observe  32x24 | 0 changed | no elements
decide   speech_for_me -> False (no wake/address marker; keep listening)
plan     ['click 10 20', 'press #1', 'done summary']
act      dry_run command='input tap 20 14' verified=True confidence=1.0
status   {'state': 'listening', 'mode': 'dry-run', 'receipt_seq': 5, ...}
stop     {'state': 'stopped'}
receipts ...\savvy-receipts-...\session.jsonl
verify   (True, 'chain ok (6 records)')
```

## Variations (copy-paste)

### 1. Swap `RulesDecider` for `RemoteDecider`

`Savvy.decide` prefers a decider's `decide()` method, then `judge()`; `RemoteDecider`
exposes `judge()`, so it answers the same facade call.

```python
from savvy.api import Savvy
from savvy.config import SavvyConfig
from savvy.decider_remote import RemoteDecider, UrllibDeciderTransport
from savvy.receipts import ReceiptLog


class ScriptedDeciderTransport:  # implements DeciderTransport
    def complete(self, messages, model, max_tokens=64):
        return '{"choice": "yes", "probability": 0.9, "reason": "cleanup deletes files"}'


decider = RemoteDecider(ScriptedDeciderTransport(), model="fake:decisions")
# Real endpoint (stdlib transport; read the key from the environment, never print it):
# decider = RemoteDecider(UrllibDeciderTransport("https://api.example.com/v1", api_key=key), model="vendor:model")

savvy = Savvy(SavvyConfig(mode="dry-run"), ReceiptLog("receipts.jsonl"), decider=decider)
```

> In the calibration abstain band `RemoteDecider` returns `False` with a
> "fall back to rules/human" reason, so products usually keep `RulesDecider` behind it
> in their own small wrapper rather than treating every `False` as a real "no".

### 2. Use the real `Observer` on Windows

The default `Observer` imports the Windows capture lazily; wiring the drivers explicitly
makes the dependency visible. `capture(width, height)` matches `capture_raw`'s signature,
and `uia()` takes no arguments, so wrap `dump_tree`.

```python
from savvy.observe import Observer
from savvy.drivers.screen_win import capture_raw
from savvy.drivers.uia import dump_tree

observer = Observer(capture=capture_raw, uia=lambda: dump_tree())
observation = savvy.observe()          # pass the observer to Savvy(observer=...)
print(observation.summary())           # e.g. "960x540 | 12 changed | #1 button Save (uia)"
```

### 3. Write a phone macro session

`PhoneSession` routes a task to a known macro first (round 0), replays its steps through
an injected runner, and only falls back to a planner when routing misses. `dry_runner`
records commands instead of spawning ADB.

```python
from savvy.devices import MacroStep
from savvy.macros import Macro, MacroLibrary
from savvy.phone_session import PhoneSession, dry_runner

library = MacroLibrary()
library.add(Macro(
    name="check-orders",
    app="com.example.shop",
    keywords=("orders",),
    steps=(
        MacroStep(action="launch", package="com.example.shop"),
        MacroStep(action="tap", x=540, y=1200),
        MacroStep(action="finish"),
    ),
))

seen: list[str] = []
session = PhoneSession(runner=dry_runner(seen), library=library)
result = session.run("check orders", fallback=lambda task, rounds: None)
print(result["status"], result["commands"])
# done ['launch com.example.shop', 'tap 540 1200', 'finish']
```

Swap `dry_runner(seen)` for a real runner, e.g.
`runner=lambda command: subprocess.run(["adb", "shell", command], check=True)`.

### 4. Run a native VLM task loop (dry-run)

`native_run_script.jsonl` is a scripted model transcript for `savvy run`: a click, a
typed query, a blocked credential attempt (the gate refuses it and the loop reflects),
a corrected click, and `finished()`. No model, no screen and no network are touched.

```bash
PYTHONPATH=src python -m savvy.cli run \
  --instruction "Search for the quarterly report" \
  --script examples/native_run_script.jsonl \
  --trace /tmp/savvy-native-trace.jsonl \
  --receipts /tmp/savvy-native-receipts.jsonl \
  --json
```

Expected: `status=done`, five steps (`dry_run`, `dry_run`, `blocked`, `dry_run`,
`done`), one reflection, five receipts with `receipts_verified=true`, and a trace
whose blocked step is redacted (`[redacted credential]`). To point the same loop at a
served model, replace `--script` with `--base-url http://127.0.0.1:8000/v1` (see
`docs/models.md`).
