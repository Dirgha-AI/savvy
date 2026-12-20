# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Computer-use v2:
  - NOCA compatibility deepened: `{param}` route templates and fresh `state_id`
    epochs (`savvy.noca_state`), Lite session lifecycle with one running session
    (`savvy.noca_lite`), append-only task event store with pause/stop/inject/respond
    and feedback (`savvy.noca_tasks`), `traj.jsonl` + `summary.json` export and a
    deterministic replay plan with screenshot refs (`compile_replay_plan`), an
    in-process Savvy-as-NOCA target adapter (`savvy.noca_adapter`) and the
    `savvy noca tools|health|send|import|export` CLI (`savvy.noca_cli`).
  - Verification and safety: post-action expectations with bounded retry/abort
    (`savvy.post_action`), evidence-gated completion (`savvy.evidence`),
    reconciliation write-ahead journal that never blindly replays (`savvy.wal`),
    safe-mode destructive confirmations bound to host approval tokens
    (`savvy.safe_mode`), and a bounded AST-interpreted code-mode runtime with no
    eval/exec/shell escape (`savvy.code_mode`).
  - Discovery and interfaces: unified browser/desktop/terminal tool registry with
    capability discovery and NOCA v2 catalog export (`savvy.tool_registry`), and
    cross-platform input adapters behind one interface (`savvy.input_adapters`).
  - Docs: `docs/computer-use/ARCHITECTURE.md` (module map, data flow, trust
    boundaries) and `docs/computer-use/GAP-MATRIX.md` (50 capabilities, before/after
    status). Tests: `tests/test_noca_lite.py`, `tests/test_noca_tasks.py`,
    `tests/test_noca_adapter.py`, `tests/test_tool_registry.py`,
    `tests/test_input_adapters.py`, `tests/test_post_action.py`,
    `tests/test_evidence.py`, `tests/test_wal.py`, `tests/test_code_mode.py`,
    `tests/test_safe_mode.py`.
- NOCA controller integration: `savvy.noca_transport` (injectable authenticated HTTPS,
  typed `auth_denied`/`not_found`/`timeout`/`unreachable` errors, token never logged),
  `savvy.noca_controllers` (catalog-driven route allowlist, path-traversal rejection,
  mutating-route tagging, `state_id` for screen actions, content-addressed
  screenshot/response artifacts), `savvy.noca_trace` (`traj.jsonl` + `summary.json`
  import with secret redaction, Savvy observation records and hash-chained receipts)
  and `savvy.noca_plug` (`noca/computer`, `noca/browser`, `noca/terminal`: gate-first,
  dry-run default, honest unavailable with cooldown, hash-only receipts). Clean-room
  Apache-2.0 interface compatibility with NVIDIA NOCA; no NOCA code copied. Docs:
  `docs/noca-integration.md`; loopback fake service and tests in `tests/fixtures/noca/`
  and `tests/test_noca_*.py`.

## [0.2.0] - 2026-12-19

### Added

- Python stdlib MCP stdio server (`savvy.mcp_server` / `savvy mcp`) with the same six dry-run
  tools and JSON-RPC behavior as the Rust CLI; loopback client tests and CLI subcommand.
- Final paper PDF compiled with Tectonic 0.17 (18 pages); public repository/PyPI wording and
  arXiv bundle refreshed.

## [0.1.1] - 2026-12-19

### Changed

- README: centered Savvy banner, title and description; Research links; SubQ Savant 1.4
  attribution and verification note.
- Version metadata aligned across Python, Rust and extension manifests; no functional code
  changes.

## [0.1.0] - 2026-12-17

### Added

**Rust core**

- Zero-dependency `rust/` crate: command grammar and parser, fail-closed policy gate, decider,
  session state machine, device action mapping, executor interface, perception diffing, provider
  and voice registries, and SHA-256 hash-chained receipts.
- Durable hash-chained session log (JSONL, tamper-detecting replay, resume, latest-state lookup)
  with no serde dependency.
- `savvy` CLI with `doctor`, `parse`, `bench`, `replay` and `mcp` commands, plus offline
  `demo parse|gate|receipt|replay`.
- MCP server over stdio exposing `savvy_observe`, `savvy_plan`, `savvy_act`, `savvy_decide`,
  `savvy_stop` and `savvy_replay`; every call replies with a dry-run answer.

**Python SDK**

- Voice loop and protocols, with local voice backends as optional extras: lazy faster-whisper
  STT, openWakeWord, Piper and Phonon 31M TTS (40M NC checkpoints refused unless supplied by
  the user), barge-in on partials, and Windows microphone capture.
- Drivers: Windows UIA, macOS AX, Linux AT-SPI, browser DOM (injected transport), iOS WDA and
  Windows screen capture.
- Locate fusion across perception channels, a pre-click geometry verifier with a model-scorer
  wrapper, and a GUI-Actor click verifier that fails closed for write/spend clicks.
- Planner loop, fail-closed actuator, remote decider plug (strict JSON, calibration, fail-closed)
  and a fail-closed MCP client.
- Memory (session store and search), macros (library, routing, replay plan), app map, privacy
  redaction, conformance checks and SKILL.md discovery and matching.
- Receipt schema and hash-chained receipt log with offline verification; EnvRisk consequence
  detectors; argv-only terminal executor with an allowlist and gate-first dispatch.

**Data and research**

- risk-v0 dataset and smoke test: pipeline validation only, not a production training set.
- risk-v1 plan and pilot: source selection, annotation schema, manifest and annotation queue.
- Dataset catalog with licence-tagged entries mapped to Savvy phases.
- Grounding evaluation receipts and a paper draft with evidence.

**Docs**

- README, quickstart, architecture, plugs, devices, browser, receipts, evaluation, benchmarks,
  testing, packaging, prior art, contributing, security, roadmap, release and changelog.
