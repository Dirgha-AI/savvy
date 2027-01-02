# Quickstart

Savvy has two cores: a Python package (import `savvy`, CLI `savvy`) and a
zero-dependency Rust crate with its own `savvy` CLI. Both default to dry-run: nothing clicks,
types or dispatches.

Everything below runs on CPU with no GPU and no network. Output shown is representative;
paths, timings and optional-tool warnings vary by machine.

## 1. Prerequisites

| Need | Notes |
|---|---|
| Python 3.11 or newer | The core is stdlib-only. Required for the Python package and examples. |
| Rust and Cargo | Only for the Rust core and its CLI. No external crates. |
| Node | Optional, only for checking the editor syntax of the browser extension. |
| Chrome, ffmpeg, PowerShell | Optional. Used by the browser transport, demo capture and Windows desktop drivers. |

## 2. Install

Once published on PyPI:

```bash
pip install dirgha-savvy
```

Until then, install from a source checkout:

```bash
git clone https://github.com/Dirgha-AI/savvy.git
cd savvy
pip install -e .
```

The distribution is named `dirgha-savvy`; the import package and console script are both
`savvy`. Optional extras: `dirgha-savvy[voice-local]`, `dirgha-savvy[voice-sherpa]`,
`dirgha-savvy[voice-mic]`, `dirgha-savvy[voice-phonon]`, `dirgha-savvy[realtime]`,
`dirgha-savvy[ui]`, `dirgha-savvy[receipts-ed25519]`.

To build the Rust CLI:

```bash
cargo build --release --manifest-path rust/Cargo.toml
```

The binary lands at `rust/target/release/savvy` (`rust\target\release\savvy.exe` on Windows).
The commands below write `savvy` for the Rust binary; on Windows use
`.\rust\target\release\savvy.exe`.

## 3. Python CLI

```bash
savvy doctor
```

```text
Savvy doctor
[PASS] python      3.12.6 (>= 3.11)
[PASS] config      SavvyConfig(mode='dry-run', stt='faster-whisper', tts='phonon-31m-en', decider='rules', max_sessions=8, api_key=unset)
[WARN] home        /home/user/.savvy does not exist yet
       hint: run `savvy doctor --fix` to create it (optional)
[PASS] gate        rm -rf -> block, pay -> confirm, echo -> allow
[PASS] receipts    chain ok (2 records)
...
Summary: 7 passed, 2 warning(s), 0 failed - environment ready
```

`--fix` creates the Savvy home (`~/.savvy`, or `SAVVY_HOME`) with a default dry-run
`config.json`; `--json` prints the result as JSON. Exit code is non-zero only when a check
fails. `savvy doctor` never captures the screen or opens a microphone.

```bash
savvy demo
```

Runs a deterministic offline proof: three actions are classified (allow, confirm, block), two
verified steps compile into a workflow, the workflow replays with zero model calls, and the
hash-chained receipt log is verified. `--out DIR` keeps the receipts file; `--quiet` prints
only the final line.

Without installing the console script:

```bash
python -m savvy.cli doctor
python -m savvy.cli demo
```

Running `python -m savvy.cli` with no subcommand prints the short environment summary
(configuration, registered voice backends, a sample gate decision).

The Python CLI also serves MCP over stdio:

```bash
savvy mcp        # or the bare `savvy-mcp` console script
```

It exposes all twelve tools — read/capture (`savvy_observe`, `savvy_read_screen`,
`savvy_screenshot`, `savvy_plan`, `savvy_decide`, `savvy_replay`), policy/approval
(`savvy_policy_check`, `savvy_approval`, `savvy_stop`), and gated execution
(`savvy_click`, `savvy_type`, `savvy_act`) — with the same JSON-RPC replies as the
Rust server.

`SAVVY_MODE` defaults to `dry-run`: no tool captures a screen or injects input. With
`SAVVY_MODE=live`, `savvy_screenshot` captures a real PNG (returned as an MCP `image`
block) and `savvy_read_screen` / `savvy_observe` read live AT-SPI/AX/UIA accessibility
plus OS screen capture; both append Ed25519-signed `ReceiptLogV1` receipts and fail
closed with `capture_unavailable` when no capture backend works. See
[mcp-tools.md](mcp-tools.md) and the host adapters under `integrations/opencode/` and
`integrations/hermes/`.

Parse a command line or a native VLM reply without acting:

```bash
savvy parse "click 10, 20"
savvy parse "Thought: click search.\nAction: click(start_box='<|box_start|>(500,500)<|box_end|>')" --native --width 1280 --height 800
```

List the model profiles and run a governed native-VLM task loop in dry-run
(see `docs/computer-use/NATIVE-ACTIONS.md` and `docs/models.md`):

```bash
savvy models list
savvy run --instruction "Search for the quarterly report" \
  --script examples/native_run_script.jsonl \
  --trace /tmp/savvy-native-trace.jsonl \
  --receipts /tmp/savvy-native-receipts.jsonl
```

`savvy run` parses each `Thought:`/`Action:` reply, gates it, verifies pointer
targets, appends a hash-chained receipt and keeps a bounded history; it never
dispatches (pass `--base-url` to point it at a served OpenAI-compatible model).
Exit code is 0 only when the run ends `done`.

Voice readiness, an offline selftest and batch transcription:

```bash
savvy voice doctor [--json]
savvy voice selftest [--json]
savvy voice transcribe path/to/16k-mono.wav --stt auto
```

Local voice runtimes (TinyASR, whisper.cpp, sherpa-onnx, faster-whisper) are optional
plugs; `selftest` needs no microphone, model or network. The interactive
mic-to-speaker session is not wired yet. See [voice.md](voice.md).

## 4. Rust CLI

All commands use the built binary.

```bash
savvy doctor
```

Prints the mode, the voice backend registry with licence and on-device flags, a sample gate
decision and a sample provider parse.

```bash
savvy parse "click 10, 20"
```

```text
ParsedCommand { verb: "click", args: [], element_id: None, coords: [10, 20] }
```

> The four demo verbs below belong to the Rust binary. The pip-installed Python CLI
> (`pip install dirgha-savvy`) exposes `savvy demo`, which runs the offline gate, receipts and
> replay proof in one command.

The four deterministic offline demos (`savvy demo parse|gate|receipt|replay`) run fixed scripts
through the real core with no model and no network:

```bash
savvy demo parse
savvy demo gate
savvy demo receipt
savvy demo replay
```

`savvy demo receipt` writes a throwaway receipt chain, verifies it and prints
`chain ok (3 records)`. `savvy bench` prints local parse and frame-diff timings; the numbers
vary per machine.

Verify an existing receipt file:

```bash
savvy replay path/to/receipts.jsonl
```

MCP roundtrip over stdio (one JSON-RPC line in, one line out):

```bash
echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' | savvy mcp
```

```json
{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2024-11-05","capabilities":{"tools":{}},"serverInfo":{"name":"savvy","version":"..."}}}
```

Both cores' `savvy mcp` is a dry-run server: `tools/list` returns twelve tools and
every `tools/call` executes nothing. (Live PNG capture and screen reads are wired in
the Python `savvy mcp` / `savvy-mcp` server behind `SAVVY_MODE=live`.) See
[mcp-tools.md](mcp-tools.md) for the tool list.

## 5. Library snippets

Each snippet is independent and needs only `savvy` installed (or `PYTHONPATH=src python` from a
checkout).

### Config and redacted repr

```python
from savvy import SavvyConfig, redacted_repr

cfg = SavvyConfig.from_env({"SAVVY_MODE": "dry-run", "SAVVY_API_KEY": "sk-not-a-real-key"})
print(redacted_repr(cfg))
```

```text
SavvyConfig(mode='dry-run', stt='faster-whisper', tts='phonon-31m-en', decider='rules', max_sessions=8, api_key=***)
```

### Streaming line parser

```python
from savvy import LineParser

parser = LineParser(element_ids={1, 2})
for chunk in ["click #1\n", "type quar", "terly receipts\n", "press #9\n"]:
    for cmd in parser.feed(chunk):
        print(cmd.verb, cmd.args, cmd.element_id, cmd.coords)
```

```text
click () 1 ()
type ('quarterly', 'receipts') None ()
```

`press #9` is dropped: element 9 was never in the element table.

### Safety gate

```python
from savvy import Action, classify

for action in [Action(kind="script", text="sudo rm -rf /"),
               Action(kind="type", text="password: hunter2"),
               Action(kind="click", target="10, 20")]:
    print(action.kind, repr(action.text), "->", classify(action))
```

```text
script 'sudo rm -rf /' -> (<Risk.DESTRUCTIVE: 'destructive'>, <GateDecision.BLOCK: 'block'>, 'hard rule: destructive shell command (rm)')
type 'password: hunter2' -> (<Risk.DESTRUCTIVE: 'destructive'>, <GateDecision.BLOCK: 'block'>, 'credential text is never typed by an agent')
click '' -> (<Risk.WRITE: 'write'>, <GateDecision.ALLOW: 'allow'>, 'click may change state; verifier must re-observe')
```

### Session machine and worker (dry-run)

```python
from savvy import SessionMachine, Worker

machine = SessionMachine()
for event in ["session.start", "notice.ack", "consent.granted"]:
    print(event, "->", machine.transition(event).value)
worker = Worker("dry-run")
print("dry-run execute ->", worker.execute("click", machine.state, "action.done", lambda: "clicked"))
```

```text
session.start -> notice_pending
notice.ack -> consent_pending
consent.granted -> listening
dry-run execute -> None
```

### Receipts and verification

```python
import tempfile
from pathlib import Path
from savvy import ReceiptLog, verify

with tempfile.TemporaryDirectory() as tmp:
    log = ReceiptLog(Path(tmp) / "receipts.jsonl")
    log.append("session.start", {"mode": "dry-run"})
    log.append("action", {"kind": "click", "verified": True})
    print(verify(log.path))
```

```text
(True, 'chain ok (2 records)')
```

### Privacy redaction

```python
from savvy.privacy import redact

r = redact("mail me at ada@example.com or +91 98765 43210, card 4111 1111 1111 1111")
print(r.text)
print("counts:", r.counts)
```

```text
mail me at [EMAIL] or [PHONE], card [CARD]
counts: {'EMAIL': 1, 'CARD': 1, 'PHONE': 1}
```

### Skills discovery and matching

```python
import tempfile
from pathlib import Path
from savvy.skills import discover, match

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    (root / "browser").mkdir()
    (root / "browser" / "SKILL.md").write_text(
        "---\nname: browser-use\ndescription: Drive the browser by voice.\nkeywords: browser, click\n---\n# Browser\n",
        encoding="utf-8")
    (root / "files").mkdir()
    (root / "files" / "SKILL.md").write_text(
        "---\nname: file-ops\ndescription: Read and write local files.\n---\n# Files\n",
        encoding="utf-8")
    skills = discover(root)
    print("discovered:", [s.name for s in skills])
    print("match 'click in the browser':", [s.name for s in match(skills, "click in the browser")])
```

```text
discovered: ['browser-use', 'file-ops']
match 'click in the browser': ['browser-use']
```

### Memory notes and search

```python
from savvy.memory import SessionMemory

memory = SessionMemory()
memory.add("Login button lives at the top right of the portal.", tags=("ui",), task_id="t1")
memory.add("Quarterly receipts are under Finance > Reports.", tags=("data",), task_id="t1")
print("search 'receipts reports':", [n.text for n in memory.search("receipts reports")])
print("t1 notes:", len(memory.notes(task_id="t1")))
```

```text
search 'receipts reports': ['Quarterly receipts are under Finance > Reports.']
t1 notes: 2
```

### Macros

```python
from savvy import MacroStep
from savvy.macros import Macro, MacroLibrary, plan_replay

library = MacroLibrary()
library.add(Macro(name="open-settings", app="settings", keywords=("settings", "preferences"),
                  steps=(MacroStep(action="tap", x=10, y=20), MacroStep(action="wait", wait_ms=300))))
hit = library.route("open my preferences")
print("routed:", hit.name if hit else None)
print("replay plan:", plan_replay(hit))
```

```text
routed: open-settings
replay plan: ['tap 10 20', 'wait 300ms']
```

### Planner with a fake transport

```python
from savvy.planner import LinePlanner

class FakeTransport:
    def stream(self, messages, model):
        yield "click 10 20\n"
        yield "type hello wor"
        yield "ld\n"

planner = LinePlanner(FakeTransport(), "openrouter:fake/model", "You are a planner.")
for cmd in planner.plan("do the thing"):
    print(cmd.verb, cmd.args, cmd.coords)
```

```text
click () (10, 20)
type ('hello', 'world') ()
```

### Actuator (dry-run)

```python
import tempfile
from pathlib import Path
from savvy import Action, ActuationMode, ReceiptLog
from savvy.actuator import Actuator

with tempfile.TemporaryDirectory() as tmp:
    log = ReceiptLog(Path(tmp) / "act.jsonl")
    actuator = Actuator(log, mode=ActuationMode.DRY_RUN)
    out = actuator.act(Action(kind="script", text="run tests"), element=None, point=None)
    print(out.status, "|", out.command, "|", out.reason)
```

```text
dry_run | script run tests | dry-run: nothing dispatched
```

## 6. Examples

From the repository root, no install required (the scripts add `src` to `sys.path`):

```bash
python examples/embed_savvy.py     # one Savvy facade, whole loop in dry-run, receipts verified
python examples/custom_plug.py     # register and create a custom STT and decider plug by name
```

See [examples/README.md](../examples/README.md) for variations: swapping the decider, wiring
the real Windows observer, and a phone macro session.

## 7. Research and evaluation pointers

GPU jobs live under `modal/` and require a machine with Modal configured and credits:

```bash
modal run modal/screenspot_eval.py --model Qwen/Qwen3-VL-4B-Instruct --limit 20
modal run modal/screenspot_eval.py --pro --per-app 10
modal run modal/train_grounder.py --prepare-only
modal run modal/train_grounder.py --train          # gated GPU job; see the script first
```

The decider dataset is `datasets/risk-v0/` with training script `scripts/train_decider.py`
and a Kaggle notebook under `notebooks/`. Measured grounding and decider results, with
receipts and caveats, are in [benchmarks.md](benchmarks.md).

## 8. What works today and what is a plug

| Area | Today | Plug or pending |
|---|---|---|
| Python core | Config, gate, grammar, session, receipts, privacy, memory, macros, skills, planner loop, actuator, verifier, MCP server/client, live PNG capture and screen read (`SAVVY_MODE=live`) | - |
| Rust core | `doctor`, `parse`, `bench`, `replay`, `mcp`, `demo parse\|gate\|receipt\|replay` | - |
| Drivers | UIA (Windows), AX (macOS), AT-SPI (Linux), browser DOM/CDP/extension, WDA (iOS), Android ADB, Windows screen capture | Real device executors are injected |
| Voice | Registry, lazy local backends, TinyASR streaming STT, sherpa-onnx STT, voice loop with barge-in, duplex shell with spoken confirmation and WebSocket Realtime transport, realtime provider records, Windows mic capture, dictation sinks, code-dictation formatting/editing with a first-partial latency budget; `savvy voice doctor|selftest|transcribe` CLI | Interactive `savvy voice` mic-to-speaker session and wake-word wiring are pending; local runtimes and microphone are optional |
| UI / overlay | Render-only `shell/overlay.html`; stdlib loopback HUD `savvy.overlay` with approval prompt, highlight and receipted decisions (`docs/overlay.md`) | Native always-on-top window and OS-level capture exclusion pending |
| Decider | `RulesDecider` offline; calibration and remote plug in-tree | Trained decider runtime, ONNX export pending |
| Planner / grounder | Line planner loop and stdlib SSE transport; prompt and SFT helpers | Any `Transport`; model weights are external |
| Devices | `PhoneAction` rendering, macro routing, phone session loop, checkpoints | Phone executor pending |
