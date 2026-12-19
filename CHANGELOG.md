# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Cross-platform accessibility adapter layer (`savvy.a11y`): canonical observe-only tree
  with stable refs/ids, normalized roles, names, values, states, actions and bounds;
  Linux AT-SPI, Windows UIA, macOS AX and AccessKit-style JSON adapters behind injected
  JSON/text fixture transports; honest unavailable result when a backend is absent;
  bounded tree size; semantic lookup; gate-first `ObserveOnlySession.propose` with no
  dispatch path.
- Shared adapter conformance suite (`savvy.a11y_conformance`) and platform-shaped fixtures
  for all four adapters (`tests/fixtures/a11y/`).
- Offline license/linkage scan (`scripts/license_scan.py`) enforcing stdlib-only runtime,
  no GPL/AGPL linkage or imports, and documented non-bundled backend license metadata,
  with tests and CI security-job step.
- `docs/a11y.md` and plug-registry built-ins for `a11y/{accesskit,atspi,ax,uia}`.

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
