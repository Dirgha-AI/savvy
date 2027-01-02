<div align="center">
  <img src="docs/assets/savvy-banner.png" alt="Dirgha Computer Use: an agent can use a screen, and every step passes a gate and leaves a receipt" width="100%" />
  <h1 align="center">Dirgha Computer Use (Savvy)</h1>
  <p align="center"><strong>An agent can drive a screen. Every step passes a gate and leaves a receipt.</strong></p>
</div>

Dirgha Computer Use is the screen-and-input module of Dirgha. Every agent action gets a rule, an owner, and a receipt. Dirgha is security, control and payment infrastructure for enterprise agents and robots.

This repository is the module's source. It ships as `dirgha-savvy`, and Dirgha calls it the module `computer-use`. Inside Dirgha it is off by default.

## What it is

This is the module that lets an agent look at a screen, plan one small step, check that step against policy and take it, with a record of what it did. A verified run compiles into a deterministic replay, so the same run can be read back later without a model.

It is a library and an MCP server, not an app. Two cores implement the same contracts: a Rust crate with no dependencies and a Python package on the standard library.

## What it does

- **Plans in small steps.** One intent in, and the loop is `perceive → plan → gate → verify → act`, repeated, rather than one large action assembled in advance.
- **Gates every step.** The policy check fails closed, and pointer targets are verified before the click or keystroke is dispatched.
- **Keeps stopping cheap.** Emergency stop sits outside the approval wait, so stopping never queues behind a decision.
- **Records each run.** A hash-chained receipt per run, and a replay compiled from the verified run.
- **Serves six tools over MCP:** `savvy_observe`, `savvy_plan`, `savvy_act`, `savvy_decide`, `savvy_stop`, `savvy_replay`.
- **Offloads heavy processing to InstaBox.** `savvy instabox` creates, runs commands on, pauses and deletes InstaBox cloud machines behind the same gate: dry-run by default, approval for writes, hash-only receipts. See [`docs/instabox.md`](docs/instabox.md).

## How it works

```text
intent → perceive → plan → gate → verify → act → receipt → replay
                              │ refuse
                              ▼
                       stop, with the reason recorded
```

Perception produces a structured view of the screen. The planner proposes one step against that view. The gate decides. The verifier checks that the target the plan named is the target on screen. The actuator acts through the most precise channel available: an accessibility call before a coordinate click. The receipt records each of those steps.

```bash
savvy doctor                      # check voices, executors and permissions
savvy parse "open settings"       # turn an intent into a plan without acting
savvy demo receipt                # offline demo of the receipt path
savvy mcp                         # dry-run MCP server over stdio
```

## Counterfactual evaluation (`savvy-twinsight`)

`packages/savvy-twinsight/` is TwinSight, folded into Savvy: paired-render counterfactual UI evaluation with a dual DOM/CDP/spec oracle, zero-model controls, a provider-pinned runner and a regression gate that runs in this repository's CI (37 synthetic checks against `baselines/main.json`, 28 live replay checks against `baselines/live.json`, and a negative fixture that must exit 1).

```bash
pip install -e "packages/savvy-twinsight[dev,render,clinical,sign]"
savvy evaluate-pair --dataset packages/savvy-twinsight/datasets/twinsight-v0.3 \
  --pair-id affordance_state-007-lc --base yes --twin no --json
```

The `twinsight` CLI is preserved (`twinsight gate`, `twinsight certify`, `twinsight verify-manifest`). See [`packages/savvy-twinsight/README.md`](packages/savvy-twinsight/README.md).

## Install

```bash
pip install dirgha-savvy
savvy doctor
```

### MCP server

`uvx` runs the published package without a checkout:

```bash
uvx --from dirgha-savvy savvy mcp
```

`savvy-mcp` is the same server as a bare command (for hosts that take no subcommand). The gate stays in the server; a host prompt can only add to it. Point a host at the command:

```json title="claude_desktop_config.json, or Cursor's ~/.cursor/mcp.json"
{"mcpServers": {"savvy": {"command": "uvx", "args": ["--from", "dirgha-savvy", "savvy", "mcp"]}}}
```

```json title=".vscode/mcp.json"
{"servers": {"savvy": {"type": "stdio", "command": "uvx", "args": ["--from", "dirgha-savvy", "savvy", "mcp"]}}}
```

Any other stdio host takes the same command and arguments; OpenCode and Hermes adapters are described in [`docs/mcp-tools.md`](docs/mcp-tools.md).

From source, with the Rust core:

```bash
git clone https://github.com/Dirgha-AI/savvy.git
cd savvy
pip install -e .
cargo build --release --manifest-path rust/Cargo.toml
./rust/target/release/savvy doctor
```

## Inside Dirgha

Dirgha ships the module disabled. Enabling it is a command, not a config file edit discovered later:

```bash
dirgha savvy status
dirgha savvy enable
```

The gate classifies each of the six tools as read or execute, and the execute side needs approval. The flag is written atomically, and the default on a fresh install is off.

## Status and roadmap

- **Developer alpha. Dry-run is the default.** Choose a live mode and wire an executor to enable clicks, typing or dispatch.
- **Unfamiliar interfaces fail closed.** Element recognition on unfamiliar interfaces is being broadened; the gate refuses the step rather than guessing a target.
- **The replay is a record.** A changed screen produces a different run, and the replay reports where it diverged.
- **Local voice backends are optional.** Accuracy varies by language and microphone, and voice is not required.
- **Certification is scheduled.** SOC 2, ISO 27001 and an independent penetration test are scheduled post-pilot milestones.

## Links

- **Documentation:** [`docs/`](docs/) · **Conformance:** `savvy conformance`
- **Security:** email [hello@dirgha.ai](mailto:hello@dirgha.ai) with `SECURITY` in the subject
- **Dirgha:** [github.com/Dirgha-AI/dirgha](https://github.com/Dirgha-AI/dirgha)

Apache-2.0.
