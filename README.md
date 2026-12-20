<div align="center">
  <img src="https://raw.githubusercontent.com/Dirgha-AI/savvy/main/docs/assets/savvy-banner.png" alt="Savvy — Voice-first Computer Use by Dirgha AI — Salik Shah" width="100%" />
  <h1 align="center">Savvy</h1>
  <p align="center"><strong>Savvy: an embeddable, voice-first computer-use layer for agents.</strong></p>
</div>

A user speaks or types an
intent; Savvy perceives the current state, plans in small steps, checks every step with a
fail-closed policy gate, verifies pointer targets, acts through the most precise available
channel, and records a hash-chained receipt. Verified runs compile into deterministic replays.

Savvy is a library and an MCP server, not an app. Two cores implement the same contracts: a
zero-dependency Rust crate and a stdlib-only Python package.

**Flow:** `intent → perceive → plan → gate → verify → act → receipt → replay`

## Status

**Developer alpha.** Dry-run is the default. Nothing clicks, types or dispatches until you
choose a live mode and wire an executor.

- **Cores work today.** The Rust core provides the grammar, gate, decider, session state
  machine, perception diffing, device mapping, receipts, and a `doctor`, `parse`, `bench`,
  `replay` and `mcp` CLI with offline demos. The Python core provides the same core contracts
  plus the embeddable `Savvy` facade, planner loop, verifier, actuator, memory, skills,
  macros, app map, privacy redaction, conformance, MCP client, drivers and optional local
  voice backends.
- **MCP server.** Six tools over stdio (`savvy_observe`, `savvy_plan`, `savvy_act`,
  `savvy_decide`, `savvy_stop`, `savvy_replay`). Both the Python package (`savvy mcp`) and the
  Rust CLI (`savvy mcp`) expose the same dry-run server. Every call returns a dry-run answer;
  the server executes nothing.
- **Plugs, not shipped runtime.** Device executors (desktop, browser, phone), voice models
  and UI runtime are injected or installed as optional extras. Phone control ships as action
  mapping and an ADB/WDA client; the real device executor is not built. The overlay is an HTML
  canvas plus a stdlib loopback HUD (`savvy.overlay`, see `docs/overlay.md`) with an approval
  prompt and capture exclusion; a native always-on-top window is not built yet. Signed installers
  and native mobile apps are pending.

See [`ROADMAP.md`](https://github.com/Dirgha-AI/savvy/blob/main/ROADMAP.md) for what is still open.

## Install

Requires Python 3.11 or newer.

```bash
pip install dirgha-savvy
```

The import package and the command are both `savvy`; the PyPI distribution name is
`dirgha-savvy`. The plain `savvy` name on PyPI belongs to an unrelated package.

For development, install from source:

```bash
git clone https://github.com/Dirgha-AI/savvy.git
cd savvy
pip install -e .
```

The Rust core has no external dependencies. Build its CLI with a Rust toolchain:

```bash
cargo build --release --manifest-path rust/Cargo.toml
./rust/target/release/savvy doctor
```

On Windows the binary is `rust\target\release\savvy.exe`.

Optional extras: `dirgha-savvy[voice-local]` (faster-whisper STT, openWakeWord),
`dirgha-savvy[voice-sherpa]` (sherpa-onnx STT), `dirgha-savvy[voice-mic]` (microphone
capture), `dirgha-savvy[voice-phonon]` (Phonon TTS weights you manage), `dirgha-savvy[realtime]`
(duplex adapters) and `dirgha-savvy[ui]` (browser/UI runtime).

## Quick start

Python CLI:

```bash
savvy doctor                 # environment checks; --fix creates ~/.savvy with a dry-run config
savvy demo                   # offline gate -> receipts -> replay demo
savvy mcp                    # stdio MCP server (six dry-run tools)
python -m savvy.cli doctor   # same as `savvy doctor` when the console script is not on PATH
```

Rust CLI:

```bash
./rust/target/release/savvy doctor
./rust/target/release/savvy demo receipt
echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' | ./rust/target/release/savvy mcp
```

The MCP command returns one JSON-RPC line with the protocol version, a `tools` capability and
`serverInfo.name` set to `savvy`.

Library examples and pasted output are in
[`docs/quickstart.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/quickstart.md).

## How it works

1. **Perceive.** Capture changed screen regions, an accessibility tree (Windows UIA, macOS AX,
   Linux AT-SPI), a browser DOM snapshot or a phone UI dump, and fuse them into one numbered
   element table.
2. **Plan.** A planner streams one-line commands (`click #3`, `type "hello"`, `press Enter`,
   `done "..."`) over an injected transport. The grammar accepts only element references that
   were actually shown.
3. **Gate.** Every action is classified as `read`, `write`, `spend` or `destructive` and
   allowed, confirmed or blocked. Hard rules and credential text block outright; the actuation
   mode narrows what may run.
4. **Verify.** Pointer actions are checked against the grounded element before dispatch, and
   verification fails closed.
5. **Act.** The device layer renders a normalized command; only an injected executor can
   dispatch it, and only in a live mode. Dry-run stops at a planned command.
6. **Receipt and replay.** Every outcome is appended to a hash-chained JSONL receipt holding
   decisions and hashes, never media or secrets. Only executed and verified steps compile into
   a deterministic replay that re-gates every step.

## Core and plugs

The core is stdlib-only Python and zero-dependency Rust. Plugs sit at the edges: anything that
touches a real device, a model, a microphone, the network or a UI is a class implementing a
protocol, created by name through the plug registry or injected directly. Importing the core
opens no sockets, starts no audio and loads no model; a missing optional runtime raises an
error naming the extra. See
[`docs/plugs.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/plugs.md).

## Prior art

Savvy composes existing ideas rather than inventing them: GUI grounding benchmarks and
models, operating-system accessibility APIs, browser automation protocols, fail-safe policy
gates and human approval, hash-chained logs, record-and-replay, on-device speech models and
MCP all predate it. Savvy's contribution is the combination: embeddable stdlib-only and
zero-dependency cores, a fail-closed gate before action, media- and secret-free receipts
with replay, pluggable devices and models, and dry-run by default. See
[`docs/prior-art.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/prior-art.md) for
references and what Savvy does not claim.

## Research

The grounding paper, evidence and interactive HTML review copy are in
[`paper/README.md`](https://github.com/Dirgha-AI/savvy/blob/main/paper/README.md) and
[`paper/savvy-paper.html`](https://github.com/Dirgha-AI/savvy/blob/main/paper/savvy-paper.html).

The preprint is archived on Zenodo: **DOI
[10.5281/zenodo.25416440](https://doi.org/10.5281/zenodo.25416440)** (concept DOI
[10.5281/zenodo.25415659](https://doi.org/10.5281/zenodo.25415659); PDF and LaTeX source).

## Built with SubQ Savant 1.4

Savvy is an open-source, voice-first computer-use safety layer (Apache-2.0,
[`dirgha-savvy` on PyPI](https://pypi.org/project/dirgha-savvy/), source at
[Dirgha-AI/savvy](https://github.com/Dirgha-AI/savvy)). Built primarily with SubQ Savant
end-to-end across research, coding, LoRA training scripts, evaluation harness, and the
full companion paper—leveraging long context over the multi-module repo, 36 references,
and receipt logs in one workspace. Audited and verified by DeepSeek v4.1 Flash 1214 after
Savant did the work.

## Documentation

| Document | Contents |
|---|---|
| [`docs/quickstart.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/quickstart.md) | Commands, library snippets and pasted output |
| [`docs/architecture.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/architecture.md) | Layers, governed-step flow, trust boundaries, module reference |
| [`docs/prior-art.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/prior-art.md) | Prior art, references and Savvy's distinct contribution |
| [`docs/plugs.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/plugs.md) | Plug registry, extension points and packaging third-party plugs |
| [`docs/a11y.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/a11y.md) | Cross-platform accessibility adapters, canonical tree, conformance and license scan |
| [`docs/devices.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/devices.md) | Device matrix and the one-grammar device layer |
| [`docs/browser.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/browser.md) | Browser control: DOM driver, CDP transport, extension bridge |
| [`docs/code-dictation.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/code-dictation.md) | Spoken-code formatting, edit commands and push-to-talk latency budget |
| [`docs/gate.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/gate.md) | Safety gate: risk classes, fail-closed reasons, domain guard and red-team corpus |
| [`docs/receipts.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/receipts.md) | Receipt format, verification, schema and trust limits |
| [`docs/overlay.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/overlay.md) | Loopback HUD, approval prompt, keyboard/a11y and capture exclusion |
| [`docs/evaluation.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/evaluation.md) | Evaluation suites and target gates |
| [`docs/benchmarks.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/benchmarks.md) | Measured results, receipts and caveats |
| [`docs/benchmark-harness.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/benchmark-harness.md) | Task-pack benchmark harness, replay conformance and regression gate |
| [`docs/testing.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/testing.md) | Test commands, CI workflows and acceptance scripts |
| [`docs/packaging.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/packaging.md) | Distribution build, SBOM, checksums and PyPI publishing |
| [`docs/autolabel.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/autolabel.md) | Auto-labelled desktop grounding rows from a UIA tree and screenshot |
| [`paper/README.md`](https://github.com/Dirgha-AI/savvy/blob/main/paper/README.md) | Grounding paper, evidence and review copy |
| [`ROADMAP.md`](https://github.com/Dirgha-AI/savvy/blob/main/ROADMAP.md) | Pending work and known blockers |
| [`CONTRIBUTING.md`](https://github.com/Dirgha-AI/savvy/blob/main/CONTRIBUTING.md) | Development setup, style, test expectations and PR checklist |
| [`SECURITY.md`](https://github.com/Dirgha-AI/savvy/blob/main/SECURITY.md) | Threat model, invariants, limitations and reporting |
| [`RELEASE.md`](https://github.com/Dirgha-AI/savvy/blob/main/RELEASE.md) | Release build, tag, assets and PyPI steps |
| [`CHANGELOG.md`](https://github.com/Dirgha-AI/savvy/blob/main/CHANGELOG.md) | Release notes |
| [`AGENTS.md`](https://github.com/Dirgha-AI/savvy/blob/main/AGENTS.md) | Guide for coding agents working in this repository |
| [`schema/receipt.schema.json`](https://github.com/Dirgha-AI/savvy/blob/main/schema/receipt.schema.json) | Published receipt contract |
| [`examples/README.md`](https://github.com/Dirgha-AI/savvy/blob/main/examples/README.md) | Runnable embedding and custom-plug examples |
| [`extension/README.md`](https://github.com/Dirgha-AI/savvy/blob/main/extension/README.md) | Optional Chrome extension bridge |
| [`shell/README.md`](https://github.com/Dirgha-AI/savvy/blob/main/shell/README.md) | Render-only overlay canvas |
| [`datasets/README.md`](https://github.com/Dirgha-AI/savvy/blob/main/datasets/README.md) | Bundled dataset notes and rules |

## Contributing, security and licence

**Contributing.** Keep the gate fail-closed: a new device or channel needs a test and a
receipt; never put secrets or media into receipts. See
[`CONTRIBUTING.md`](https://github.com/Dirgha-AI/savvy/blob/main/CONTRIBUTING.md) and
[`docs/testing.md`](https://github.com/Dirgha-AI/savvy/blob/main/docs/testing.md).

**Security.** Report vulnerabilities privately through GitHub Security Advisories; never open
a public issue. Read
[`SECURITY.md`](https://github.com/Dirgha-AI/savvy/blob/main/SECURITY.md) for the threat model
and known limitations.

**Licence.** Apache-2.0. Third-party model and dataset licences are recorded in the catalogs
and dataset cards.
