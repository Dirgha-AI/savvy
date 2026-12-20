# AGENTS.md

Instructions for coding agents working in this repository. Read this file and
[`docs/architecture.md`](docs/architecture.md) before changing code.

## 1. What this repository is

Savvy is an embeddable, voice-first computer-use layer for agents: a stdlib-only Python
package (`src/savvy/`) and a zero-dependency Rust crate (`rust/`), plus an MCP stdio
server, optional browser extension, overlay canvas, evaluation harnesses and a paper.

The architecture in one line: **intent -> planner -> grammar -> gate -> verifier ->
actuator -> injected executor -> hash-chained receipts -> replay**. The model proposes;
the gate disposes; dry-run is the default; nothing dispatches without a live mode and an
executor.

- Distribution: `dirgha-savvy` on PyPI. Import package and CLI: `savvy`.
- Licence: Apache-2.0.
- Stage: developer alpha. Public release, PyPI upload and pushes need maintainer
  approval (see section 9).

## 2. Directory map

| Path | What lives there |
|---|---|
| `src/savvy/` | Python core, optional local backends, embeddable `Savvy` facade |
| `src/savvy/drivers/` | Perception drivers: `uia.py`, `ax.py`, `atspi.py`, `wda.py`, `android.py`, `screen_win.py` |
| `rust/src/` | Rust core library and `savvy` CLI binary (`main.rs`) |
| `rust/tests/` | Rust integration tests (parity, fuzz, security, perf, approval, MCP, CLI contract, session log, cross-core verify) |
| `tests/` | Python unittest suite; `tests/fixtures/` (`parity.tsv`, `rust-receipt.jsonl`); `tests/integration/` (MCP contract against the release binary) |
| `schema/` | `receipt.schema.json`, the published receipt contract |
| `docs/` | Guides: architecture, quickstart, plugs, devices, browser, receipts, evaluation, benchmarks, testing, packaging, autolabel, prior-art |
| `scripts/` | Release/SBOM, acceptance, dataset, evaluation, demo and live-smoke scripts |
| `modal/` | Modal GPU jobs: `screenspot_eval.py`, `train_grounder.py`, `envrisk.py`; receipts in `modal/receipts/` |
| `datasets/` | `README.md`, `risk-v0/` weak-label data and cards, `risk-v1-pilot/` files |
| `catalogs/` | `datasets.csv`, `datasets-v2.csv`, `decider-base-candidates.csv` |
| `examples/` | `embed_savvy.py`, `custom_plug.py`, `README.md` |
| `extension/` | Optional Chrome MV3 bridge (`manifest.json`, background and popup files) |
| `shell/` | Render-only overlay canvas (`overlay.html`) and README |
| `notebooks/` | Kaggle decider notebook |
| `tools/` | Standalone annotation page (`annotate.html`) |
| `paper/` | Paper draft, review copies and `paper/evidence/` |
| `.github/workflows/` | `ci.yml`, `acceptance-linux.yml`, `acceptance-macos.yml`, `publish-pypi.yml` |
| `pyproject.toml` | Python packaging metadata, extras and console script |
| `rust/Cargo.toml` | Rust crate metadata; `[dependencies]` must stay empty |
| `README.md`, `ROADMAP.md`, `CONTRIBUTING.md`, `SECURITY.md`, `RELEASE.md`, `CHANGELOG.md` | Project entry points |

## 3. Module map

### Rust (`rust/src/`)

| Module | Role |
|---|---|
| `lib.rs` | Crate root, module exports, `VERSION` |
| `main.rs` | CLI: `doctor`, `parse`, `bench`, `replay`, `mcp` (plus `demo` dispatch) |
| `grammar.rs` | Line-command parser, `VERBS`, incremental `LineParser`, element-ref validation |
| `gate.rs` | `Risk`, `GateDecision`, `Action`, `ActuationMode`, `classify`, `mode_allows`, credential detection, destructive shell rules |
| `decider.rs` | Bounded judgments, `OneTokenDecider` trait, `RulesDecider`, calibration |
| `approval.rs` | HMAC approval tokens, `ApprovalAuthority`, `ApprovalPrompt`, action hash |
| `session.rs` | Enum-only `SessionState`, `SessionMachine`, `Admission`, `Worker` |
| `session_log.rs` | Durable hash-chained JSONL session log, `replay`, `latest_state` |
| `receipts.rs` | `ReceiptLog`, canonical JSON hashing, forbidden-payload filter, `verify`, `timing_payload`, `compile_workflow` |
| `sha256.rs` | Minimal SHA-256 (FIPS 180-4), zero dependencies |
| `devices.rs` | Device kinds/outcomes, `PhoneAction`, ADB rendering and quoting, macro steps, `route_macro`, `cli_hub_command`, capped MCP line reader (`MCP_MAX_LINE`) |
| `executor.rs` | `Executor` trait, `MockExecutor`, `AdbExecutor` with bounded timeout, `run_bounded`, `run_with_timeout`, `action_to_shell` |
| `verify.rs` | Geometry/model/composite verifiers, `Verdict`, `require_ok` (port of `click_verify.py`) |
| `perception.rs` | Changed-region frame diffing with excluded rectangles |
| `providers.rs` | `vendor:model` provider and decider spec parsing |
| `voice.rs` | Licence-tagged backend registry, `NullVoice`, default TTS |
| `instant.rs` | Deterministic local phrase -> action mapping without a model call |
| `demo.rs` | Offline `savvy demo parse|gate|receipt|replay` scripts |
| `mcp_tools.rs` | MCP server dispatch: `tools/list` handling and dry-run `tools/call` replies |

### Python (`src/savvy/`)

| Module | Role |
|---|---|
| `__init__.py` | Public exports and `__version__`; states the stdlib-only/no-I/O core contract |
| `api.py` | `Savvy` facade: `start`, `observe`, `decide`, `plan`, `act`, `status`, `stop`, `redacted` |
| `config.py` | `SavvyConfig`, `ConfigError`, `redacted_repr` (fail-closed env parsing) |
| `gate.py` | `classify`, `mode_allows`, `is_credential_text`, `destructive_shell_reason`, `Action`, `Risk`, `GateDecision`, `ActuationMode` |
| `grammar.py` | `LineParser`, `parse_line`, `ParsedCommand`, verb/alias tables |
| `planner.py` | `LinePlanner`, `Transport` protocol, `UrllibSSETransport`, `PlannerError`, plan prompt builder |
| `providers.py` | `parse_provider`, `parse_decider`, provider vendor allowlist |
| `decider.py` | `RulesDecider`, `OneTokenDecider`, `CalibratedDecider`, `Judgment`, `ModelCalibration`, `judged`, `calibrate` |
| `judge.py` | `InjectionJudge`, `ModelHook`, `JudgeSignals`, `collect_text`, `receipt_fields`, `empty_signals`, `judge` (deterministic injection/bot-block signals) |
| `decider_remote.py` | `RemoteDecider`, `DeciderTransport`, `UrllibDeciderTransport` (strict JSON, fail-closed) |
| `calibration.py` | Reliability bins, ECE, temperature fitting, save/load |
| `session.py` | `SessionState`, `SessionMachine`, `Admission`, `Worker`, `IllegalTransition`, `PolicyDenied` |
| `approval.py` | `Approval`, `ApprovalAuthority`, `ApprovalPrompt`, `action_hash`, `model_cannot_approve` |
| `policy_manifest.py` | `PolicyManifest`, `Rule`, `PolicyEngine`, `load`, `compute_digest`, `example_manifest` |
| `receipts.py` | `ReceiptLog`, `verify`, `timing_payload`, `compile_workflow`, `TIMING_PHASES`, `LEGACY_PIPE` |
| `receipt_schema.py` | `validate_receipt`, `validate_chain` (dependency-free schema enforcement) |
| `replay.py` | `ReplayEngine`, `ReplayResult`, `load_workflow` |
| `actuator.py` | `Actuator` ladder, `ActOutcome`, `DeviceExecutor` protocol, `ActuationDenied` |
| `click_verify.py` | `GeometryVerifier`, `ModelVerifier`, `CompositeVerifier`, `Verdict`, `require_ok` |
| `gui_actor_verify.py` | `GuiActorVerifier`, `guard_click`, `guarded_click`, `NoModelVerifier` |
| `perception.py` | `Rect`, `changed_regions` |
| `locate.py` | `Element`, `iou`, `pixel_candidate`, `fuse`, `to_element_table`, `describe` |
| `observe.py` | `Observer`, `Observation` (composes capture, UIA, DOM and pixel channels) |
| `devices.py` | `DeviceKind`, `DeviceOutcome`, `PhoneAction`, `MacroStep`, `route_macro`, `cli_hub_command` |
| `phone_session.py` | `PhoneSession`, `PhoneRound`, `dry_runner` (macro-first rounds, injected runner, checkpoints) |
| `exec_cli.py` | `CliHubExecutor`, `SubprocessRunner`, `discover` (argv-only, sanitized env) |
| `exec_terminal.py` | `TerminalExecutor`, `SubprocessRunner`, `Gate` protocol, `shell_quote` (allowlist, argv-only) |
| `mcp_client.py` | `McpClient`, `Transport`, `StdioTransport`, `McpError` |
| `memory.py` | `SessionMemory`, `Note` (tenant/task-scoped, refuses sensitive text) |
| `skills.py` | `Skill`, `parse_frontmatter`, `load_skill`, `discover`, `match`, `render_for_prompt`, `SkillRegistry` |
| `skill_conformance.py` | `SkillGate`, `ConformantSkillRegistry`, `cli_gate` |
| `macros.py` | `Macro`, `MacroLibrary`, `plan_replay` (stable JSON, routing, stats) |
| `app_map.py` | `Operation`, `AppMap`, `mine_operations` |
| `privacy.py` | `redact`, `redact_for_model`, `redact_for_receipt`, `contains_sensitive`, `Redaction` |
| `envrisk.py` | `State`, `EffectSet`, `Policy`, `diff_effects`, `state_hash`, `StateProbe`, `run_episode` |
| `envrisk_runner.py` | `EnvRiskRunner`, `EpisodeConfig`, `summarize` |
| `conformance.py` | `load_task`, `run_program`, `check`, `TaskResult`, CLI `main` |
| `checkpoint.py` | `Checkpoint`, `CheckpointStore` (atomic, resumable, no media/secrets) |
| `helpdocs.py` | `build_app_help`, `render_markdown`, `HelpIndex`, `save`, `load` |
| `onboarding.py` | `run_doctor`, `format_doctor`, `run_demo`, `apply_fixes`, `find_chrome` |
| `diagnostics.py` | Read-only `python -m savvy.diagnostics` checks (python, rust binary, voice, drivers, models) |
| `cli.py` | Console entry point: `doctor`, `demo`, `mcp`, `noca`; no-subcommand legacy summary |
| `noca_cli.py` | `savvy noca tools|health|send|import|export` (JSON stdout, dry-run default) |
| `plugs.py` | `PlugRegistry`, `default_registry`, `register_entry_points` |
| `voice.py` | `BackendInfo`, `STTBackend`, `TTSBackend`, `NullVoice`, `REGISTRY`, `DEFAULT_TTS` |
| `voice_backends.py` | Lazy `FasterWhisperSTT`, `OpenWakeWord`, `PiperTTS`, `PhononTTS`, `resolve_tts`, `VoiceBackendError` |
| `voice_local.py` | Lazy local backends and `available()` probe |
| `voice_sherpa.py` | `SherpaSTT`, model file constants, `default_model_dir` |
| `voice_loop.py` | `VoiceLoop`, `BargeInMonitor`, `BargeInConfig`, STT/TTS/Planner protocols and nulls |
| `voice_realtime.py` | Realtime provider records, `resolve_provider`, `check_provider`, `DuplexSession`, `open_session`, `FakeDuplexTransport` |
| `audio_win.py` | Windows WinMM PCM16 capture, `RingBuffer`, `FakeCapture`, `wav_header` |
| `dictation.py` | `DictationSession`, `DryRunSink`, `ClipboardSink`, `UiaTypeSink`, `looks_like_password_field` |
| `code_dictation.py` | `CodeFormatter`, `TextBuffer`, edit commands with undo/redo, `CodeDictationSession` push-to-talk state machine and latency budget |
| `grounding_prompts.py` | `model_family`, `build_prompt`, `parse_native_point` |
| `sft_rows.py` | `to_matched_row`, `write_matched_jsonl`, prompt/point formatting helpers |
| `adapter_ref.py` | `parse_adapter_ref`, `pick_latest_checkpoint`, `describe` |
| `resume.py` | `count_rows_by_source`, `plan_resume`, `should_stop`, `append_mode`, `trim_torn_tail` |
| `drivers/__init__.py` | Package marker |
| `drivers/uia.py` | Read-only Windows UIA tree via PowerShell; `parse_dump`, `find`, `dump_tree`, `UiaDriver` |
| `drivers/ax.py` | macOS AX dump parser, `to_elements`, `find_by_title`, `AxTransport`, `FakeAxTransport` |
| `drivers/atspi.py` | Linux AT-SPI dump parser, `to_elements`, `find`, `AtspiTransport`, `FakeAtspiTransport` |
| `drivers/wda.py` | iOS WebDriverAgent client over `HttpTransport`; logical points vs physical pixels |
| `drivers/android.py` | `AndroidDriver` over injectable `AdbRunner`; screenshots, UI dumps, taps, text |
| `drivers/screen_win.py` | PowerShell + System.Drawing screen capture, `changed` regions, grayscale conversion |
| `browser_dom.py` | `DomDriver`, `Transport` protocol, `FakeTransport`, `PlaywrightTransport` (lazy) |
| `browser_cdp.py` | Stdlib RFC 6455 WebSocket and `CdpTransport` (`snapshot`, `click`, `fill`, `press`) |
| `browser_extension.py` | `ExtensionBridge` server/client for the Chrome extension; typed errors |
| `browser_device.py` | `BrowserDevice` gate-first device wrapper with dry-run and approval |
| `noca_transport.py` | `NocaTransport` protocol, `UrllibNocaTransport` (CA + bearer token, typed errors), `NocaResponse`, header sanitization |
| `noca_controllers.py` | `RouteCatalog` v2 allowlist, path validation, `NocaController`, `ArtifactStore`, `NocaResult` |
| `noca_state.py` | `resolve_pattern` (`{param}` templates), `StateIdTracker` freshness epochs, Lite error types |
| `noca_lite.py` | `LiteClient`: one running session, `view()`, `send()`, `status()`, `terminate()` |
| `noca_plug.py` | `NocaPlug` (`noca/computer`, `noca/browser`, `noca/terminal`): gate-first, dry-run default, hash-only receipts |
| `noca_tasks.py` | `TaskStore`, `TaskControl`, `export_trace` (`traj.jsonl` + `summary.json`), redacted append-only events |
| `noca_trace.py` | `import_trace`, `redact_value`, `compile_replay_plan` (deterministic action list + screenshot refs) |
| `noca_adapter.py` | `SavvyLiteAdapter`: serve a `ToolRegistry` to NOCA-style clients in-process |
| `tool_registry.py` | `ToolRegistry`, `ToolSpec`, `builtin_specs`: browser/desktop/terminal discovery + NOCA v2 catalog |
| `input_adapters.py` | `InputAdapter`, `FakeInputAdapter`, `BackendInputAdapter`, `create_adapter`, `dispatch_action` |
| `post_action.py` | `Snapshot`, `Expectation`, `RetryPolicy`, `GroundedActionRunner`: post-action state verification |
| `evidence.py` | `Requirement`, `Evidence`, `CompletionGate`: evidence-gated completion (fail closed -> `unverified`) |
| `wal.py` | `ActionJournal`: write-ahead journal + probe-driven `reconcile` (never blindly replays) |
| `safe_mode.py` | `SafeModeGate`, `SafeModeSession`: destructive confirmations bound to host approval tokens |
| `code_mode.py` | `run_script`: bounded AST-interpreted scripted actions over allowlisted tools (no eval/exec) |
| `docs/computer-use/` | `ARCHITECTURE.md`, `GAP-MATRIX.md`, `AGENTS.md` (module map, trust boundaries, capability gaps) |

### Tests, scripts and other assets

- **Python tests:** one `tests/test_<area>.py` per area; `tests/integration/mcp_contract.py`
  spawns the real release binary; fixtures in `tests/fixtures/`.
- **Rust tests:** `rust/tests/{approval,cli_contract,fuzz,mcp_tools,parity,patterns,perf,security,session_log,verify_crosscore}.rs`
  plus inline `#[cfg(test)]` modules in most `rust/src/*.rs` files.
- **Scripts:**

  | Script | Role |
  |---|---|
  | `build_release.ps1`, `sbom.py`, `capture_demo.ps1` | Release build, SBOM/checksums, demo capture |
  | `linux_atspi_acceptance.sh`, `gtk_fixture.py`, `atspi_smoke.py` | Linux live acceptance |
  | `macos_ax_acceptance.sh`, `ax_smoke.py` | macOS live acceptance |
  | `autolabel_desktop.py`, `autolabel_risk_v1.py`, `build_risk_v0.py`, `build_risk_v1_pilot.py`, `build_envrisk_dataset.py`, `merge_risk_candidates.py`, `review_risk_candidates.py`, `verify_risk_v1_pilot.py`, `export_decider_dataset.py` | Dataset builders and review helpers |
  | `eval_risk.py`, `train_decider.py`, `judge_agreement.py` | Decider evaluation and training |
  | `rescore_screenspot.py`, `sspro_bbox_check.py`, `check_screenspot_split.py`, `bench_table.py`, `paper_stats.py` | Grounding re-scoring, checks, tables and statistics |
  | `run_demo.py`, `demo_mock_run.py`, `drive_demo.py`, `demo_notepad_run.py`, `voice_demo.py`, `help_doc_live.py`, `live_observe.py`, `phone_smoke.py` | Demo and live-smoke scripts; real input only when invoked |
  | `write_datasets_catalog.py`, `write_datasets_v2.py` | Catalog generators |

- **Modal jobs:** `screenspot_eval.py` (grounding evaluation, L4/L40S, `--pro`,
  `--max-pixels`, adapters), `train_grounder.py` (prepare, matched rows, LoRA SFT),
  `envrisk.py` (scripted dry run; real VM sandbox is a stub).
- **Datasets:** `datasets/risk-v0/` (weak-label smoke data, predictions, metrics, dataset
  card), `datasets/risk-v1-pilot/` (pilot plan/schema/queue).
- **Paper:** `paper/savvy-paper.md`, `paper/README.md`, `paper/evidence/` (P1 evidence
  files copied from research). Do not edit `paper/` unless the task says so.

## 4. Commands

Run from the repository root. `python` means Python 3.11+.

```bash
# Python tests
PYTHONPATH=src python -m unittest discover -s tests
PYTHONPATH=src python -m unittest tests.test_parity -v

# Rust tests, lint, release build
cargo test --manifest-path rust/Cargo.toml
cargo clippy --manifest-path rust/Cargo.toml -- -D warnings
cargo build --release --manifest-path rust/Cargo.toml

# CLI checks
PYTHONPATH=src python -m savvy.cli doctor
PYTHONPATH=src python -m savvy.cli demo
python -m savvy.diagnostics          # read-only diagnostics
./rust/target/release/savvy doctor   # .exe on Windows
./rust/target/release/savvy demo receipt
echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' | ./rust/target/release/savvy mcp

# Windows release artifact (writes dist/)
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build_release.ps1

# Python distributions + SBOM
python -m build
python -m twine check dist/*
python scripts/sbom.py --dist dist --out dist/sbom.cdx.json --checksums dist/SHA256SUMS
```

Windows PowerShell equivalents: `$env:PYTHONPATH = "src"; python -m unittest discover -s tests`.

## 5. Invariants

Do not break these. If a change requires touching one, say so explicitly and add a test.

1. **Fail-closed gate.** The model proposes, the gate disposes. Hard-rule and credential
   text block outright; destructive/send/spend surfaces return `CONFIRM` and run only with
   explicit approval; unknown modes and unknown actions are denied, never defaulted.
2. **Dry-run is the default.** `SavvyConfig.mode` defaults to `dry-run`; `Actuator` defaults
   to `DRY_RUN`; the MCP server and offline demos execute nothing. Live dispatch requires
   a live mode and an injected executor.
3. **Stdlib-only Python core, zero-dependency Rust.** `pyproject.toml` `dependencies = []`;
   `rust/Cargo.toml` `[dependencies]` stays empty. A new crate or runtime dependency needs
   written justification and maintainer approval.
4. **No heavy imports at module load.** Importing `savvy`, `savvy.plugs`, `savvy.api` or
   any core module must not import torch, numpy, voice runtimes, browser libraries or open
   sockets/audio. Import heavy libraries inside the method or factory that needs them and
   raise `RuntimeError` / `VoiceBackendError` naming the extra when absent.
5. **No secrets or media in receipts.** `screenshot`, `audio`, `password`, `secret`,
   `api_key`, `token`, `credential` key names are rejected at the boundary (substring,
   case-insensitive), never redacted after. Receipts carry decisions, counts and hashes
   only. Do not put raw action text, targets or exception messages into receipts.
6. **argv-only execs.** `exec_cli.py`, `exec_terminal.py`, `conformance.py`,
   `dictation.py` subprocess sinks and the Rust executor use argv lists, never
   `shell=True`. Gate first, use a binary/command allowlist, pass a sanitized environment
   (`PYTHONPATH` stripped) and a bounded timeout. Quote interpolated values if a shell
   string is unavoidable (ADB action rendering does this).
7. **Receipt hash chain.** Append-only JSONL `{seq, prev, kind, payload, hash}`; hash is
   SHA-256 of canonical JSON of `{kind, payload, prev, seq}` with sorted keys and compact
   separators. Python and Rust must produce and verify the same preimage. `verify` checks
   sequence continuity, `prev` linkage from `GENESIS` and hashes; the schema is
   `schema/receipt.schema.json`.
8. **Plug registry rules.** Plugs are structural protocols, registered as factories under
   lowercase `kind/name` slugs matching `[a-z0-9_-]+`, created lazily by name. Duplicate
   registration raises unless `replace=True`; unknown plugs raise `KeyError` listing what
   is available; no fallback between plugs. Entry points use the group `savvy.plug.<kind>`.
   Injection (`Savvy(decider=..., observer=...)`) is the other supported route; `None`
   means "not wired" and methods needing that plug fail closed.
9. **Rust/Python parity.** Grammar, gate, decider rules, devices, approval, session and
   receipts/verification exist in both cores and must agree on shared fixtures. Do not
   change one core's behavior without changing the other and the fixture.
10. **Security boundaries.** Treat model output, screen/DOM/tool content, MCP servers,
    device drivers and conformance task directories as untrusted. Redact identifiers
    before text leaves the device (`privacy.py`); keep media on-device; keep credentials
    in the environment or gateway, never in prompts, state or receipts.
11. **Person or state leakage.** Session state (`session.py`, `session_log.rs`) holds enum
    states and fixed event codes only. Checkpoints hold references, not media or secrets.

## 6. Where to make common changes

| Change | Files to touch | Tests / contracts |
|---|---|---|
| **New perception driver** | Add `src/savvy/drivers/<name>.py` with a parser + `Transport` protocol + fake; wire into `observe.py` or `browser_device.py`; register as `driver/<name>` in `plugs.py` if selected by name | Fake-only tests in `tests/test_<name>.py` or `tests/test_drivers_<name>.py`; fail closed to `[]` + `last_error` or typed error; never click/type |
| **New device executor** | Implement `actuator.DeviceExecutor` (`run(command) -> str`); Rust equivalent implements `executor.rs` `Executor`; keep it injected, never imported by core | Mock tests; gate-first refusal tests; bounded timeout; argv or quoted shell values; receipts hash only |
| **New plug kind or built-in plug** | Register factory in `plugs.py` (`default_registry`), document in `docs/plugs.md`; put the protocol where it is consumed | `tests/test_plugs.py` (slug, duplicate, lazy import, `KeyError`), protocol test with a fake; keep heavy imports inside the factory/method |
| **New voice backend** | Add lazy class in `voice_backends.py` or `voice_local.py`; add `BackendInfo` to `voice.REGISTRY` (and Rust `voice.rs` if it belongs in the licence registry); raise naming the extra when absent | `tests/test_voice_backends.py` / `test_voice_local.py` with patched `sys.modules`; assert module not imported at load; refuse NC defaults unless explicit |
| **New grammar command / alias** | `src/savvy/grammar.py` (`VERBS`, `ALIASES`, verb sets, `parse_line`) and `rust/src/grammar.rs`; device rendering if it acts | Add rows to `tests/fixtures/parity.tsv`; run `tests/test_parity.py` and `cargo test --test parity`; add `tests/test_planner.py` case |
| **New gate rule / risk class** | `src/savvy/gate.py` and `rust/src/gate.rs`; update `docs/architecture.md` gate row and `SECURITY.md` if it is a security invariant | `tests/test_adversarial_gate.py`, `tests/test_exec_terminal.py`, `tests/test_e2e_dryrun.py`; Rust inline tests + `rust/tests/security.rs`; add refusal cases first |
| **New receipt field, kind or payload rule** | `src/savvy/receipts.py`, `rust/src/receipts.rs`, `schema/receipt.schema.json`, `src/savvy/receipt_schema.py`, `docs/receipts.md` | `tests/test_receipts_nested.py`, `test_receipt_schema.py`, `test_receipts_crosscore.py`; regenerate `tests/fixtures/rust-receipt.jsonl` via ignored Rust `write_fixture` test; never add media/secret-bearing fields |
| **New MCP tool or argument** | `rust/src/mcp_tools.rs` (`dispatch`, and `main.rs` `tools/list` JSON), `tests/integration/mcp_contract.py` expectations | `rust/tests/mcp_tools.rs`, `rust/tests/cli_contract.rs`, `tests/test_mcp_cross.py`, `tests/integration/mcp_contract.py`; keep dry-run-only, no execution, one JSON-RPC line |
| **New verifier** | `src/savvy/click_verify.py` (Python) and `rust/src/verify.rs` (parity) | `tests/test_verify_layer.py`, `rust/tests/verify_crosscore.rs`; fail closed when no verifier accepts |
| **New CLI command** | Rust `rust/src/main.rs` (and `demo.rs` for offline demos) or Python `src/savvy/cli.py`; document in `docs/quickstart.md` | `rust/tests/cli_contract.rs` for exit codes/stable keys; `tests/test_cli_onboarding.py`; never click or capture |
| **New approval/session transition** | `src/savvy/session.py`, `src/savvy/approval.py` and Rust counterparts | `tests/test_approval.py`, `tests/test_e2e_dryrun.py`, `rust/tests/approval.rs`; enum states/events only |
| **Eval or training helper** | `src/savvy/grounding_prompts.py`, `sft_rows.py`, `adapter_ref.py`, `resume.py`, `modal/*.py`, `scripts/*` | Pure helpers tested with fixed inputs; GPU jobs emit a receipt under `modal/receipts/`; record numbers in `docs/benchmarks.md` with the receipt path |

## 7. Contracts and parity expectations

- **Shared fixtures:**
  - `tests/fixtures/parity.tsv` — grammar lines parsed identically by
    `tests/test_parity.py` and `rust/tests/parity.rs`.
  - `tests/fixtures/rust-receipt.jsonl` — a real Rust-written receipt chain with pinned
    hashes, verified by `tests/test_receipts_crosscore.py`.
  - Rust `rust/tests/verify_crosscore.rs` — geometry verifier parity.
- **Parity surfaces:** grammar, gate (`classify`, `mode_allows`, credential detection),
  decider rules, devices (`PhoneAction`, `to_adb`, `route_macro`, `cli_hub_command`),
  approval tokens, session transitions, receipts hashing/payload filter, verifier,
  provider spec parsing, MCP tool names and dry-run replies.
- **Python-only surfaces:** planner transport, actuator coordination, observe/locate,
  memory, skills, macros, app map, privacy, envrisk, conformance, policy manifest,
  checkpoint, helpdocs, onboarding, diagnostics, voice loop/backends, browser and OS
  drivers (the Rust core exposes perception diff, verify, devices, executor but not the
  Python driver stack).
- Changing a protocol signature (e.g. `STTBackend.transcribe`, `DeviceExecutor.run`,
  `Transport.stream`, `DomDriver` methods) is a breaking change for plugs. Search the
  repository and docs for implementations and fakes before changing it.
- Update `docs/architecture.md` and the relevant guide when you add a layer, tool, mode,
  file format or safety rule.

## 8. Security and trust boundaries

Read [`SECURITY.md`](SECURITY.md) before touching gate, approval, actuation, receipts,
privacy, MCP, drivers, executors or conformance.

- **Never log or print secrets.** API keys come from environment variables or explicit
  arguments; config repr is redacted; receipts reject secret key names.
- **Untrusted model output:** validate element ids, bounded decider replies, strict JSON
  parsing, no free-form eval of model output.
- **Untrusted tool/device output:** fail closed with typed errors or `[]` + `last_error`;
  never partially act on malformed data.
- **Local process boundary:** argv-only, allowlists, sanitized env, timeouts, no shell
  interpolation. Do not splice text into PowerShell scripts; pass values through the
  environment (see `drive_demo.py` and `uia.py`).
- **Receipts are tamper-evident, not tamper-proof.** They are not signed; redaction and
  key filtering are boundary checks, not encryption. Do not claim otherwise.
- **Savvy is not a sandbox.** Conformance runs task-directory code; say so if you touch
  it.

## 9. Documentation and writing style

- Plain, precise language. Short sentences. No marketing adjectives, no filler, no emoji.
- **No volatile claims in README or quickstart:** no test counts, timing numbers, version
  churn or "all green" claims. Measured numbers belong in `docs/benchmarks.md` (with the
  receipt path and caveat) and `paper/`.
- **No competitor product names** in docs, README, release notes or public text. Model,
  benchmark and dataset names are fine. Describe protocols as "OpenAI-compatible" etc.
  Do not mention closed competitor products or other agent frameworks by name.
- **Internal material stays internal.** Do not add strategy notes, research scratchpads,
  marketing plans, session logs or personal notes to this repository. Documentation
  describes what users and contributors need.
- **Accurate to code.** Every command, path, output snippet and link you add must exist
  and work; run it or check the file. Verify relative links before finishing.
- **Keep docs map in sync:** new docs should be listed in `README.md` and linked from a
  relevant guide.
- Prefer "distribution `dirgha-savvy`, import `savvy`, CLI `savvy`" wording.

## 10. Release and publishing rules

- **Private first.** The repository is private; public launch, PyPI publish, GitHub
  release, push to any remote and PR creation are public acts. **Never run `git push`,
  `gh release create`, `twine upload`, `publish-pypi.yml` dispatch or any publishing
  action without explicit, per-instance approval from the maintainer (Salik).** Local
  commits are fine.
- **Identity — always Salik Shah.** Every commit, tag, release, package metadata entry,
  PR, email, message or post is authored and published as **Salik Shah** (`salikshah`
  on GitHub; linked noreply `793369+salikshah@users.noreply.github.com` for git).
  Never commit, sign off, publish or post under an agent, worker, bot, or brand alias
  (for example "Dirgha", "Architect", "worker", or a model name). Before committing,
  set `git config user.name "Salik Shah"` and
  `git config user.email "793369+salikshah@users.noreply.github.com"`. Package
  `authors` metadata is Salik Shah. Check with `git log --format='%an <%ae>'` and
  `gh api repos/<owner>/<repo>/commits`; a commit not linked to `salikshah` is wrong.
- **PyPI name:** distribution `dirgha-savvy`; import package and CLI `savvy`. The plain
  `savvy` PyPI name belongs to an unrelated project and must not be used.
- **Versions:** keep `pyproject.toml`, `rust/Cargo.toml` and `src/savvy/__init__.py`
  aligned. Update `CHANGELOG.md`.
- **Release sequence:** see [`RELEASE.md`](RELEASE.md) and
  [`docs/packaging.md`](docs/packaging.md). Only promote artifacts whose `doctor` log is
  attached and passing. Fix defects in a new patch release; never force-push a published
  tag.
- **Model and dataset evidence:** record licences for new models or datasets in the
  catalogs; GPU runs leave receipts in `modal/receipts/`.
- **Paper and research artifacts:** do not edit `paper/` as part of code changes; paper
  submission needs maintainer approval.

## 11. Common pitfalls

- **Do not import heavy modules at module scope.** `import numpy`, `import torch`, voice
  or browser libraries at the top of a core module breaks the stdlib-only contract and
  the laziness tests. Import inside the method/factory.
- **Do not bypass the gate for convenience.** Tests and demos must go through
  `gate.classify` / `Actuator`, not call executors directly in product code.
- **Do not put raw text in receipts.** Use `command_sha256` or fixed reason codes; adding
  `"text"` or `"target"` breaks the media/secret-free rule and may be rejected by the
  substring filter (`token_count` is rejected because it contains `token`).
- **Do not change only one core.** Grammar, gate, receipts, approval, devices or
  verifier changes need the Rust and Python sides plus fixtures.
- **Do not assume Python `verify` rejects legacy chains.** While `LEGACY_PIPE = True`,
  `verify` also accepts the legacy pipe preimage for older Rust chains; new chains use
  canonical JSON. Do not remove legacy acceptance without a migration note.
- **Do not trust Windows paths in tests.** Use `pathlib`, `tempfile` and forward-slash
  paths in Markdown. The binary is `savvy.exe` on Windows and `savvy` elsewhere.
- **`tests/integration/mcp_contract.py` needs the release binary.** Build it or set
  `SAVVY_BIN`; otherwise the test skips.
- **`perf.rs` is timing-sensitive.** Run it alone on an idle machine before suspecting a
  regression.
- **Live acceptance is destructive on the user's desktop.** `macos_ax_acceptance.sh`
  quits TextEdit without saving; `drive_demo.py` opens and closes Notepad. Use only on a
  runner or with permission.
- **Windows shell quoting.** In PowerShell, set `$env:PYTHONPATH = "src"` instead of
  inline `VAR=... cmd`. Avoid `$_` in inline PowerShell sent through tool layers; write a
  `.ps1` if needed.
- **No network in tests.** Fakes and injected transports only. Do not add skip markers to
  hide network failures — make the seam injectable.
- **Do not delete tests to fix an import-order or shadowing issue.** Fix the test or the
  module name.
- **Keep README links relative and existing.** New docs must be linked from `README.md`
  and must not point at removed files.
