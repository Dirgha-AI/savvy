# Savvy computer-use architecture

Savvy is a stdlib-only Python computer-use engine (with a zero-dependency Rust
mirror for the core gate/grammar/receipts contracts). This document maps the
modules, the data flow for one governed action, the trust boundaries and the
NOCA-compatible controller surface. Sibling docs: [gap matrix](GAP-MATRIX.md),
[architecture](../architecture.md), [NOCA integration](../noca-integration.md).

## 1. Module map

### Surfaces and orchestration

| Module | Role |
|---|---|
| `src/savvy/api.py` | `Savvy` facade: start/stop/observe/decide/plan/act; every plug injected |
| `src/savvy/cli.py` | `savvy doctor`, `demo`, `mcp`, `noca`, `run`, `models` entry points |
| `src/savvy/native_actions.py` | Native VLM action parser: thought/action split, unified action space, hybrid SDK actions, coordinate rules |
| `src/savvy/native_loop.py` | Governed multi-step native loop: history window, reflection, `call_user`, transports, trace |
| `src/savvy/model_profiles.py` | Static model profiles: coordinate space, prompt template, context, licence, serving |
| `src/savvy/native_cli.py` | `savvy run` (dry-run) and `savvy models list/show` |
| `src/savvy/noca_cli.py` | `savvy noca tools/health/send/import/export` |
| `src/savvy/mcp_server.py` | MCP stdio server (6 dry-run tools, JSON-RPC 2.0) |
| `src/savvy/mcp_client.py` | MCP client over injectable stdio transport |
| `src/savvy/session.py`, `config.py`, `checkpoint.py`, `resume.py` | Enum-only session machine, fail-closed config, resumable checkpoints |
| `src/savvy/plugs.py` | Named plug registry (decider, driver, executor, noca/*) |

### Planning, decision, memory

| Module | Role |
|---|---|
| `src/savvy/planner.py`, `grammar.py`, `providers.py` | Streamed planner over injected transport; line-command grammar; `vendor:model` specs |
| `src/savvy/decider.py`, `decider_remote.py`, `calibration.py` | Bounded judgments; offline rules default; remote plug; score calibration |
| `src/savvy/memory.py`, `skills.py`, `skill_conformance.py`, `app_map.py`, `helpdocs.py`, `macros.py` | Session memory, skills, per-app maps, help docs, macro library |
| `src/savvy/code_mode.py` | Bounded AST-interpreted scripted actions over allowlisted tools (no eval/exec, no shell escape) |

### Perception and grounding

| Module | Role |
|---|---|
| `src/savvy/observe.py`, `perception.py`, `locate.py` | One observation pass; changed-region diffing with own-surface exclusion; element fusion |
| `src/savvy/grounding_prompts.py`, `gui_actor_verify.py` | Native VLM point/box parsers; instruction-match click verifier |
| `src/savvy/drivers/uia.py`, `ax.py`, `atspi.py` | Desktop a11y perception drivers (injectable dumps; fixture-tested) |
| `src/savvy/drivers/android.py`, `wda.py`, `screen_win.py` | Android ADB, iOS WDA, Windows screen capture drivers |
| `src/savvy/browser_cdp.py`, `browser_dom.py`, `browser_device.py`, `browser_extension.py` | Stdlib CDP transport, DOM driver/device, MV3 extension bridge |
| `src/savvy/devices.py`, `phone_session.py` | Device kinds, normalized coordinates, phone session loop |

### Action, safety, verification

| Module | Role |
|---|---|
| `src/savvy/gate.py` | Hard-rule block, risk class (read/write/spend/destructive), CONFIRM/ALLOW/BLOCK, credential-text detection |
| `src/savvy/approval.py` | Host-held HMAC approval tokens (exact-action hash, expiry, single-use) and hardened prompt |
| `src/savvy/safe_mode.py` | Safe-mode gate + session: destructive/CONFIRM needs a verified host token; prompt flow denies injected/timeout/default |
| `src/savvy/policy_manifest.py` | Declarative fail-closed policy manifests |
| `src/savvy/actuator.py` | One-step ladder: gate -> mode -> pre-verify -> render -> dispatch -> receipt |
| `src/savvy/click_verify.py` | Pre-action point/element verifiers (geometry, model, composite) |
| `src/savvy/post_action.py` | Post-action expectations over before/after snapshots; retry/abort runner |
| `src/savvy/evidence.py` | Evidence ledger + evidence-gated completion (citations, unresolved outcomes) |
| `src/savvy/tool_registry.py` | Unified browser/desktop/terminal tool registry with capability discovery and NOCA v2 catalog export |
| `src/savvy/input_adapters.py` | Cross-platform input adapter interface, recording fake, injected-backend adapter |
| `src/savvy/exec_terminal.py`, `exec_cli.py` | Terminal executor and CLI-hub executor over injectable runners |
| `src/savvy/envrisk.py`, `envrisk_runner.py` | Consequence-grounded effect detection and bounded probe episodes |

### NOCA-compatible controller surface (clean-room, Apache-2.0 interface)

| Module | Role |
|---|---|
| `src/savvy/noca_transport.py` | Injectable transport protocol; `urllib` HTTPS with CA + bearer token; typed errors; header sanitization |
| `src/savvy/noca_controllers.py` | `RouteCatalog` v2 allowlist, path validation, mutating tags, artifacts, `NocaController` |
| `src/savvy/noca_state.py` | `{param}` route template resolution (1-128 of `[A-Za-z0-9_.:-]`) and `StateIdTracker` freshness epochs |
| `src/savvy/noca_lite.py` | `LiteClient`: one-session lifecycle, `view()` state ids, `send()` allowlist/approval/fresh state_id, redacted request summaries |
| `src/savvy/noca_plug.py` | `NocaPlug` behind `noca/computer`, `noca/browser`, `noca/terminal`: gate-first, dry-run default, hash-only receipts, unavailable cooldown |
| `src/savvy/noca_tasks.py` | Append-only task event store, pause/stop/inject/respond/feedback control, `traj.jsonl` + `summary.json` export |
| `src/savvy/noca_trace.py` | Trace import with redaction + hash-chained receipts; deterministic replay-plan compiler |
| `src/savvy/noca_adapter.py` | `SavvyLiteAdapter`: exposes a Savvy `ToolRegistry` as a NOCA-style in-process target |

### Audit and replay

| Module | Role |
|---|---|
| `src/savvy/receipts.py`, `receipt_schema.py` | Hash-chained JSONL receipts, forbidden-key rejection, chain verify, workflow compiler |
| `src/savvy/replay.py` | Deterministic workflow replay (gate -> execute -> verify -> receipt; zero model calls) |
| `src/savvy/wal.py` | Reconciliation write-ahead journal: `in_flight` before dispatch, probe-driven reconcile, replay only confirmed `not_applied` |
| `src/savvy/privacy.py` | Identifier/secret redaction boundary |

## 2. Data flow: one governed action

```mermaid
flowchart LR
  U["Voice / text / API / MCP"] --> P["Planner + grammar"]
  P --> G{"Gate classify"}
  G -->|BLOCK| R["Receipt: blocked"]
  G -->|CONFIRM| A["Approval / safe mode<br/>host token + prompt"]
  A -->|denied| R
  A -->|approved| V
  G -->|ALLOW| V["Pre-verify<br/>click_verify / identity"]
  V -->|reject| R
  V -->|ok| M{"Mode"}
  M -->|dry-run/guide| R
  M -->|background/drive| W["WAL begin<br/>(in_flight)"]
  W --> X["Adapter / executor<br/>browser · desktop · terminal · NOCA"]
  X --> O["Fresh observation"]
  O --> PA["Post-action check<br/>(post_action)"]
  PA -->|pass| E["Evidence ledger<br/>cite"]
  PA -->|fail| RA["Retry or abort<br/>(bounded)"]
  E --> R2["Hash-chained receipt"]
  RA --> R2
  X --> N["NOCA task store / trace export"]
  R2 --> RP["Deterministic replay /<br/>reconcile on resume"]
```

ASCII view of the same ladder:

```
intent -> planner -> grammar -> gate --BLOCK--> blocked receipt
                                   |--CONFIRM--> approval/safe-mode token
                                   '--ALLOW--> pre-verify -> mode
mode dry-run/guide --> plan receipt
mode background/drive -> WAL.begin -> adapter/executor -> fresh observe
                      -> post-action check -> evidence cite -> receipt
                      -> retry/abort policy on mismatch
```

## 3. NOCA-compatible surface

```
NOCA-style client  --(tools catalog v2)--> RouteCatalog (allowlist)
      |                                        |
      |  Lite request                          v
      +--> SavvyLiteAdapter --gate/approver--> ToolRegistry --> browser/desktop/terminal handlers
      |         ^ state_id epochs (StateIdTracker)
      |
Savvy NocaPlug --gate--> NocaPlug.act --> NocaController / LiteClient --> injectable transport
      |                                        |
      +--> hash-only receipt                   +--> response envelope (HTTP error status = data)
                                               +--> ArtifactStore (content-addressed PNG/JSON)
TaskControl --append-only JSONL--> export_trace --> traj.jsonl + summary.json
                                                  --> noca_trace.import_trace --> receipts
                                                  --> compile_replay_plan --> deterministic steps
```

Five safety controls mapped onto Savvy modules:

| Control | Where it lives |
|---|---|
| Separation of authority | host-held approval secret (`approval.py`), token never in transport/logs (`noca_transport.py`), injected approver on adapter |
| Observation-bound actions | `StateIdTracker` epoch freshness (`noca_state.py`), `state_id` required on screen actions, pre-action `click_verify.py` |
| Reconciliation instead of replay | `wal.py` (`in_flight` before dispatch, probe-driven `reconcile`, only `not_applied` replayable) |
| Exact-call approvals | `approval.py` action hash + single-use nonce; `safe_mode.py` consumes token for the exact action |
| Evidence-gated completion | `post_action.py` expectations + `evidence.py` citations; `complete()` returns `unverified` without eligible cited evidence |

## 4. Trust boundaries

1. **Model / planner boundary.** Planner output is untrusted text. Grammar
   parses it; the gate classifies it; credentials in typed text block. Code
   mode never calls Python `eval`/`exec`: only an AST subset with allowlisted
   tool names, named arguments, budgets and an injected pre-call check.
2. **Gate / approval boundary.** The model cannot mint approvals. Only a
   `human` source can issue a token; injected input, default and timeout deny.
   Safe mode refuses bare `approved=True` for destructive actions.
3. **Transport boundary.** `noca_transport` is the only network module; the
   token is sent in the `Authorization` header only, never logged, and
   credential-bearing response headers are dropped. Tests inject fake
   transports or use loopback fixtures.
4. **Filesystem / artifact boundary.** `ArtifactStore` writes under SHA-256
   digests with atomic replace and a size cap; receipts carry hashes only and
   reject forbidden keys at append time.
5. **Persistence boundary.** Task events and WAL entries are append-only JSONL;
   request bodies are redacted and truncated before write, response bodies are
   never stored, and corrupt files fail closed on load.
6. **OS / device boundary.** Platform input and perception live behind
   interfaces (`InputAdapter`, driver transport classes); tests use fakes and
   fixtures, so core imports never touch an OS API.

## 5. Status vocabulary

- **Real**: implemented code exercised by deterministic tests. This does not
  claim live-VM/live-device verification (tracked separately).
- **Partial**: real code exists but a real backend or end-to-end live check is
  missing, or the surface is fixture/interface-only.
- **Mock-only**: test double or stub only, no production path.
- **Missing**: not implemented.
