# Savvy computer-use gap matrix (v2 branch)

Status vocabulary: **Real** = implemented code exercised by deterministic tests
(live-VM/live-device verification is its own row); **Partial** = real code but
missing a real backend or live check, or interface/fixture-tested only;
**Mock-only** = test double only; **Missing** = not implemented. No capability
is marked Real on the strength of a mock alone.

Totals (65 rows):

| Status | Before this branch | After this branch |
|---|---|---|
| Real | 17 | 53 |
| Partial | 15 | 11 |
| Mock-only | 0 | 0 |
| Missing | 18 | 1 |

| ID | Capability | Before | After | Evidence (files / tests) | Notes |
|---|---|---|---|---|---|
| CU-01 | Intent -> plan (streamed planner + line grammar) | Real | Real | `planner.py`, `grammar.py`, `providers.py`; `tests/test_planner.py`, `tests/test_parity.py` | Injected transport; SSE adapter stdlib only |
| CU-02 | Safety gate (hard rules, risk classes, confirm, credential block) | Real | Real | `gate.py`; `tests/test_adversarial_gate.py`, `tests/test_actuator.py` | Model proposes, gate disposes |
| CU-03 | Safe-mode confirmations for destructive actions | Missing | Real | `safe_mode.py`; `tests/test_safe_mode.py` | Host token required; injected/timeout/default deny; receipts |
| CU-04 | Out-of-band approval tokens + hardened prompt | Real | Real | `approval.py`; `tests/test_approval.py` | Exact-action hash, expiry, single-use nonce |
| CU-05 | Declarative policy manifests | Real | Real | `policy_manifest.py`; `tests/test_policy_manifest.py` | Default deny, digest check |
| CU-06 | Session state machine + governed worker | Real | Real | `session.py`; `tests/test_savvy.py` | Enum-only state; gate must return literal True |
| CU-07 | Hash-chained receipts | Real | Real | `receipts.py`, `receipt_schema.py`; `tests/test_receipts_*.py` | Forbidden-key rejection at append |
| CU-08 | Deterministic workflow replay | Real | Real | `replay.py`; `tests/test_replay.py` | Zero model calls; stop on first failure |
| CU-09 | Reconciliation WAL (resume without blind replay) | Missing | Real | `wal.py`; `tests/test_wal.py` | `in_flight` before dispatch; probe resolves applied/not_applied/unknown; duplicate submit refused |
| CU-10 | Evidence-gated completion | Missing | Real | `evidence.py`; `tests/test_evidence.py` | Complete only with eligible cited evidence; else `unverified` |
| CU-11 | Post-action grounded verification + retry/abort | Missing | Real | `post_action.py`; `tests/test_post_action.py` | Expectations over before/after snapshots; bounded retry/abort |
| CU-12 | Pre-action click/point verification | Real | Real | `click_verify.py`; `tests/test_verify_layer.py` | Geometry/model/composite verifiers |
| CU-13 | Instruction-match click verifier | Partial | Real | `gui_actor_verify.py`, `instruction_match.py`; `tests/test_gui_actor_verify.py`, `tests/test_instruction_match.py` | Deterministic lexical default (label/instruction overlap, ambiguity and better-match refusals, composes with `guarded_click`); model scorer still injectable |
| CU-14 | Perception fusion (element table) | Real | Real | `locate.py`; `tests/test_locate.py` | A11y + DOM + pixel channels |
| CU-15 | Observation pipeline | Real | Real | `observe.py`; `tests/test_observe.py` | Frame, changed blocks, fused elements |
| CU-16 | Frame diff + own-surface exclusion | Real | Real | `perception.py`; `tests/test_patterns.py` | Overlay exclusion contract |
| CU-17 | Desktop a11y perception drivers (UIA/AX/AT-SPI) | Partial | Partial | `drivers/uia.py`, `drivers/ax.py`, `drivers/atspi.py`; `tests/test_uia.py`, `tests/test_drivers_ax.py`, `tests/test_drivers_atspi.py` | Fixture-tested dumps; real OS not exercised in CI |
| CU-18 | Windows screen capture driver | Partial | Partial | `drivers/screen_win.py`; `tests/test_screen_win.py` | PowerShell 5.1 path; not run on Windows CI here |
| CU-19 | Cross-platform input adapters behind interfaces | Missing | Partial | `input_adapters.py`; `tests/test_input_adapters.py` | Interface + recording fake + injected-backend adapter; no OS backend shipped |
| CU-20 | Phone drivers (Android ADB, iOS WDA) | Partial | Partial | `drivers/android.py`, `drivers/wda.py`, `phone_session.py`; `tests/test_android.py`, `tests/test_wda.py`, `tests/test_devices.py` | Fixture-tested; no live device check |
| CU-21 | Browser CDP transport | Partial | Partial | `browser_cdp.py`, `live_browser.py`; `tests/test_browser_cdp.py`, `tests/test_live_browser.py`; `.github/workflows/acceptance-cdp.yml` | Loopback protocol tests plus receipted Linux Chromium navigation, fill, keypress, click and readback; other browsers/platforms unverified |
| CU-22 | Browser DOM driver/device | Partial | Partial | `browser_dom.py`, `browser_device.py`; `tests/test_browser_dom.py`, `tests/test_browser_device.py` | Pluggable transport; fixture-tested |
| CU-23 | Browser extension bridge (MV3) | Partial | Partial | `browser_extension.py`, `extension/`; `tests/test_browser_extension.py` | Handshake tested; live Chrome not exercised |
| CU-24 | Terminal executor | Real | Real | `exec_terminal.py`; `tests/test_exec_terminal.py` | Injectable runner; gate + bounded timeout |
| CU-25 | CLI-hub executor | Real | Real | `exec_cli.py`; `tests/test_exec_cli.py` | Generated CLI as a plug |
| CU-26 | Unified browser+desktop+terminal tool registry + capability discovery | Missing | Real | `tool_registry.py`; `tests/test_tool_registry.py` | Honest `available` reflects bound handler; NOCA v2 catalog export |
| CU-27 | Code-mode sandboxed scripted-action runtime | Missing | Real | `code_mode.py`; `tests/test_code_mode.py` | AST subset, no eval/exec/import/attribute, budgets, gate hook |
| CU-28 | Session replay from `traj.jsonl` (actions + screenshot refs) | Missing | Real | `noca_trace.py` (`compile_replay_plan`); `tests/test_noca_tasks.py` | Deterministic action list, `model_calls: 0`, screenshot SHA refs |
| CU-29 | Secret redaction in traces, task store, WAL and screenshot metadata | Partial | Real | `noca_trace.py`, `noca_tasks.py`, `wal.py`, `noca_transport.py`, `privacy.py`; `tests/test_noca_trace.py`, `tests/test_noca_tasks.py`, `tests/test_wal.py`, `tests/test_privacy.py` | Key redaction + privacy scrub + truncation; response bodies never stored; credential headers dropped |
| CU-30 | NOCA route allowlist v2 (exact + `{param}` templates) | Real | Real | `noca_controllers.py`, `noca_state.py`; `tests/test_noca_controllers.py`, `tests/test_noca_lite.py` | Templates accept 1-128 of `[A-Za-z0-9_.:-]`; bad path `invalid_path`, unlisted `unknown_route` |
| CU-31 | NOCA observation-bound `state_id` freshness | Partial | Real | `noca_state.py`, `noca_lite.py`, `noca_adapter.py`; `tests/test_noca_lite.py`, `tests/test_noca_adapter.py` | Epoch per view; stale/never-issued refused `stale_state_id` |
| CU-32 | NOCA Lite session lifecycle (one session, force, status, terminate) | Missing | Real | `noca_lite.py`; `tests/test_noca_lite.py` | `session_running`/`session_exists`; request/error counts; redacted recent requests |
| CU-33 | NOCA request/response envelope, HTTP errors as data | Real | Real | `noca_controllers.py`, `noca_lite.py`; `tests/test_noca_controllers.py`, `tests/test_noca_lite.py` | 4xx/5xx tool statuses returned as data; auth 401/403 typed |
| CU-34 | NOCA health probes (`/health/live`, `/health/ready`, `/health`) | Real | Real | `noca_plug.py`, `noca_controllers.py`; `tests/test_noca_plugs.py`, `tests/test_noca_adapter.py` | One attempt per route; unavailable cooldown |
| CU-35 | NOCA task event stream + pause/stop/inject/respond + feedback, persisted | Missing | Real | `noca_tasks.py`; `tests/test_noca_tasks.py` | Append-only JSONL; typed transition refusals; input-request handshake |
| CU-36 | NOCA trace import + export (`traj.jsonl` + `summary.json`) | Partial | Real | `noca_trace.py`, `noca_tasks.py`; `tests/test_noca_trace.py`, `tests/test_noca_tasks.py` | Export round-trips through import with receipt chain verify |
| CU-37 | NOCA controller plugs (gate-first, dry-run default, hash-only receipts) | Real | Real | `noca_plug.py`, `plugs.py`; `tests/test_noca_plugs.py`, `tests/test_plugs.py` | Lazy registry factories |
| CU-38 | `savvy noca` CLI surface | Missing | Real | `noca_cli.py`, `cli.py`; `tests/test_noca_adapter.py` | tools/health/send/import/export; dry-run default |
| CU-39 | Savvy-as-NOCA target adapter (in-process Lite requests) | Missing | Real | `noca_adapter.py`; `tests/test_noca_adapter.py` | Registry catalog, sessions, view/state_id, approver, gate; no socket |
| CU-40 | MCP server surface for Savvy tools | Partial | Partial | `mcp_server.py`, `mcp_approval.py`; `tests/test_mcp_server.py`, `tests/test_mcp_approval.py`, `tests/test_mcp_client.py`, `tests/test_mcp_cross.py` | 7 dry-run tools over stdio; mutating calls are approval-gated with action-hash binding; no live execution |
| CU-41 | Local/offline mode (no cloud model required) | Partial | Partial | `decider.py`, `config.py`, `api.py`; `tests/test_savvy.py`, `tests/test_api.py` | Offline rules decider + dry-run default + stdlib core; no explicit local-model router profile |
| CU-42 | Overlay/HUD + pre-action indicator | Partial | Partial | `shell/overlay.html`; `tests/test_patterns.py` | Render-only canvas; not wired live |
| CU-43 | Voice loop + offline optional backends | Partial | Partial | `voice_loop.py`, `voice_backends.py`, `voice_local.py`, `voice_sherpa.py`; `tests/test_voice_*.py` | Injected loop + lazy extras; weights not bundled |
| CU-44 | Domain guard (URL allow/prohibit, scheme checks) | Missing | Real | `egress.py`, `egress_navigation.py`; `tests/test_egress.py`, `tests/test_egress_navigation.py` | Session-level guard: resolves before deciding, re-validates every redirect hop, typed refusals |
| CU-45 | Secret vault indirection (placeholders resolved at dispatch) | Missing | Real | `vault.py`; `tests/test_vault.py` | `{{secret:handle}}` in plans/prompts; value resolved at the actuator boundary only when scope matches |
| CU-46 | Ed25519 receipt signing + anchor hook | Missing | Real | `receipt_v1.py`, `ed25519.py`, `anchor.py`; `tests/test_ed25519.py`, `tests/test_anchor.py`, `tests/test_egress_receipts_e2e.py` | RFC 8785 canonical bytes, per-record Ed25519 signature, chain-head anchor hook (no sockets in core) |
| CU-47 | Injection / bot-block judge signals | Missing | Real | `judge.py`; `tests/test_judge.py`, `tests/test_judge_agreement.py` | Fixed reason codes, bounded confidence, redacted excerpt; scans page/OCR/a11y/tool text |
| CU-48 | Benchmark harness (task packs + score regression) | Partial | Real | `benchmark.py`, `conformance.py`, `envrisk.py`; `tests/test_benchmark.py`, `tests/test_conformance.py`, `tests/test_envrisk.py` | Versioned packs, deterministic fixture replay, baseline regression gate wired into CI; no live-device pack (see CU-49) |
| CU-49 | Live VM/device end-to-end verification | Missing | Missing | Fixtures only (`tests/fixtures/noca/`) | Remaining: live controller VM, real desktop/browser/phone |
| CU-50 | Multi-target parallel sessions | Missing | Real | `multi_session.py`; `tests/test_multi_session.py` | Registered targets, all-or-nothing plan validation, bounded concurrency refused above the bound, per-session budget, target-isolated failures, one receipt per session (no instruction text) |
| CU-51 | Native VLM action protocol parser (unified desktop/mobile action space + JSON/tool-call forms) | Missing | Real | `native_actions.py`; `tests/test_native_actions.py` | Thought/Action split; click/double/right_click/drag/scroll/type/hotkey/wait/finished/call_user/long_press/open_app/home/back/enter; 0-1000, 0-1, box-centre and absolute-pixel rules; unknown or out-of-range fails closed |
| CU-52 | Native multi-step agent loop (observe -> prompt -> parse -> gate -> act -> receipt -> history) | Missing | Real | `native_loop.py`; `tests/test_native_loop.py` | Injected transport/observer/actuator; dry-run default; step budget; receipts verified at end; live path fails closed on identity without a planned target |
| CU-53 | Bounded observation/thought history window + native action prompt templates | Missing | Real | `native_loop.py`, `grounding_prompts.py`; `tests/test_native_loop.py` | Last N frames + thought/action/result text, trimmed to `max_history_chars`; computer-use and mobile-use templates; optional hybrid SDK action lines |
| CU-54 | Reflection / error recovery on refusal or verification failure | Missing | Real | `native_loop.py`; `tests/test_native_loop.py` | Refused/failed step appends a reflection to history; bounded by `max_reflections`; reflection reaches the next model call |
| CU-55 | Human handoff (`call_user`) terminal action | Missing | Real | `native_actions.py`, `native_loop.py`; `tests/test_native_actions.py`, `tests/test_native_loop.py` | `call_user()` ends the run as `user_input_required` with a receipt; never dispatches |
| CU-56 | Model profile registry + `savvy models` / `savvy run` CLI | Missing | Real | `model_profiles.py`, `native_cli.py`, `cli.py`; `tests/test_model_profiles.py`, `tests/test_native_cli.py` | Static profiles (coordinate space, prompt, context, licence, serving); `models list/show`; `run` dry-run only, `--live` refused; exit codes 0/1/2 |
| CU-57 | Hybrid GUI + SDK/tool actions under one gate and receipt chain | Missing | Real | `native_actions.py`, `native_loop.py`; `tests/test_native_loop.py` | `run`/`shell` -> `script`, `tool`/`mcp` -> `api`; gate classifies; dry-run receipts; live dispatch only through an injected tool executor |
| CU-58 | Pixel-only frame-bounds verifier (opt-in) | Missing | Real | `click_verify.py`; `tests/test_bounds_verifier.py` | `BoundsVerifier(width, height)` accepts a finite point inside the frame at confidence 0.5; composes with `GeometryVerifier`; rejects out-of-frame and non-finite points |
| CU-59 | Full native action-space parity + pyautogui interop | Missing | Real | `native_actions.py`, `native_cli.py`; `tests/test_native_action_space.py` | `select` -> `drag`, `keydown`/`hold` -> `hold`, `keyup`/`release` -> `release`, `press` -> single `key` (hotkey stays `press`); `to_pyautogui()` renders code only (never executed); `savvy parse --native --pyautogui` |
| CU-60 | Expanded model profiles + `savvy models serve` recipes | Missing | Real | `model_profiles.py`, `native_cli.py`; `tests/test_model_serving.py` | UI-TARS-2B-SFT/7B-DPO/72B-DPO + hosted Doubao-1.5-UI-TARS profiles with `hf_id`; closed `ui-tars-2` resolves to `generic`; static vLLM/llama.cpp/HF-endpoint/Ark/OpenAI-compatible recipes; unsupported runtime exits 2 |
| CU-61 | SDK parity: status enum, event stream, abort, timing, operator adapter | Missing | Real | `native_loop.py`, `native_cli.py`; `tests/test_native_sdk.py` | `RunStatus` + `sdk_status`; JSONL events (`--events`, `on_event`, `on_error`) with redaction; `abort()`/`cancel_event` stops before dispatch; per-step and total `elapsed_ms`; `OperatorAdapter` bridges `screenshot()`/`execute()` operators |
| CU-62 | Inference-time scaling (Best-of-N with gate-aware selection) | Missing | Real | `native_loop.py`, `native_cli.py`; `tests/test_native_best_of_n.py` | `best_of_n=N` samples per step; parseable > gate ALLOW > CONFIRM > BLOCK; optional `sample_scorer`; ties to earliest; `samples`/`chosen` on steps and events; `--best-of-n`; partial transport failure tolerated |
| CU-63 | Task completion verification on `finished()` claims | Missing | Real | `task_verify.py`, `native_loop.py`, `native_cli.py`; `tests/test_native_task_verify.py` | `task_verifier` callable/object; `FileExistsVerifier`, `TextContainsVerifier`, `AllOfVerifier`; unverified claim reflects and retries, terminal `task_unverified` with `task_verified: False`; verifier exception fails closed; `--verify-file`/`--verify-text` |
| CU-64 | Trajectory export/import (state-action pairs) | Missing | Real | `native_trajectories.py`, `native_cli.py`, `cli.py`; `tests/test_native_trajectories.py` | JSONL header + step rows (observation sha, thought, action, status, reflection, receipt hash, samples/chosen, elapsed_ms); redacted; `--export-trajectories`; `savvy trajectories show`; `load_trajectory` validates header/id/step numbering/count |
| CU-65 | Memory recall and write-back in the native loop | Missing | Real | `native_loop.py`, `native_cli.py`; `tests/test_native_memory.py` | `memory`/`memory_limit`/`memory_write`; recalled notes redacted into `## Relevant prior experience`; search failure ignored; `done` stores one note via `add`; `memory_recalled` in result/events; `--memory`/`--memory-write` |

## New in this branch (summary)

- NOCA: route templates, fresh `state_id` epochs, Lite session lifecycle,
  task event stream + control + export, `savvy noca` CLI, Savvy-as-NOCA adapter.
- Verification: post-action checks with retry/abort, evidence-gated completion,
  reconciliation WAL, safe-mode confirmations, code-mode runtime.
- Discovery/interfaces: unified tool registry, cross-platform input adapters.
- Replay/redaction: deterministic plan from `traj.jsonl` with screenshot refs;
  redaction extended to task store, WAL and screenshot metadata.
- Safety/trust: egress domain guard, secret vault indirection, signed receipt v1
  with an anchor hook, injection/bot-block judge signals, deterministic
  instruction-match verifier, multi-target parallel sessions, benchmark packs
  with a CI regression gate.
- Native VLM loop: full native action parser (desktop/mobile + hybrid SDK
  actions), governed multi-step loop with bounded history and reflection,
  `call_user` handoff, model profile registry and serving recipes,
  `savvy models`/`savvy run`/`savvy parse`/`savvy trajectories` CLI, opt-in
  frame-bounds verifier, full action-space parity with pyautogui interop,
  SDK event stream/abort/timing and operator adapter, Best-of-N
  inference-time scaling, task completion verification, trajectory
  export/import and memory recall/write-back (CU-51 to CU-65).

## Honest remaining gaps

Live VM/device checks (CU-49) remain the one Missing row: every other row is
implemented and exercised by deterministic tests, but no CI job drives a real
VM, desktop or handset. The dedicated Linux `acceptance-cdp.yml` job exercises
a real Chromium browser; that transport check is not a live controller VM or
device check. Live-but-unverified rows stay Partial: real OS input backends
behind `input_adapters` (CU-19), browser/extension coverage beyond that Linux
transport check (CU-21..23), MCP live execution (CU-40), the explicit
local-model profile (CU-41), the overlay wired live (CU-42), voice weights not
bundled (CU-43).
