# Changelog

All notable changes to TwinSight (`savvy-twinsight`) are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.4.0b0] — 2026-12-28

### Changed

- **Folded into Savvy as `savvy-twinsight`.** The package now lives at `packages/savvy-twinsight/` inside `Dirgha-AI/savvy` with distribution name `savvy-twinsight`, the `twinsight` import module and CLI preserved, and a new `savvy evaluate-pair` facade that scores one counterfactual pair and emits bounded evidence (`src/twinsight/evaluate.py`). Base install depends on `pydantic` only; rendering, provider calls, clinical research and signing are explicit extras (`render`, `providers`, `clinical`, `sign`), and Playwright is imported lazily so the base package imports without a browser.
- **Certificates bind `savvy-twinsight`, not `sancho`.** `certify.PRODUCT` is `savvy-twinsight` and `build_certificate` accepts a `product` override. `cryptography` is declared in the `sign` and `dev` extras.
- **Signed evaluation outcomes for Lokahi.** `twinsight certify --format evaluation-verdict` emits the integer-only `EVALUATION_VERDICT` envelope (canonical JSON, `kind`, `tolerance_ppm`, Unix-second timestamps, lowercase-hex Ed25519 signature with raw public key and SHA-256 `keyId`) consumed by Lokahi's witness adapter as bounded evidence only (`src/twinsight/outcome.py`).

### Fixed

- **Python 3.11 import failure in `gate.py`.** Hoisted the worst-engine suffixes out of the nested same-quote f-strings (PEP 701, Python 3.12+ only) so the declared `requires-python >=3.11` contract holds; the detail string is byte-identical. Savvy CI runs the suite on Python 3.11 and 3.12.
- **Claim drift reconciled.** README uses the live Savvy CI workflow badge instead of a static green gate badge; `SUBMISSION.md` reports the measured test count (275 passing, 6 browser-dependent skips without a browser); `docs/ENTERPRISE_READINESS.md` replaces the unimplemented "corrupted manifest signature" claim with the implemented `twinsight verify-manifest` check.

### Security

- **Removed the local credential-store fallback.** `resolve_api_key` reads an explicit key or `OPENROUTER_API_KEY` only; the OpenCode auth-file and SQLite lookups are gone (`src/twinsight/runner/client.py`).
- **Removed the committed demo audit key.** `reports/demo/audit/audit_key.json` is deleted and `audit_key.json` is git-ignored; a hygiene test fails if one is committed.

### Added

- **Counterfactual regression gate in Savvy CI.** The `gate` job runs the 37 synthetic checks against `baselines/main.json`, the 28 live replay checks against `baselines/live.json`, and a committed negative fixture (`tests/fixtures/regressed/`) that must exit 1; the `twinsight` job runs the unit suite on Python 3.11 and 3.12, `verify-manifest`, and the Harbor pilot checks.
- **Per-file SHA-256 manifest and provenance.** `datasets/twinsight-v0.3/MANIFEST.json` pins every file (1442 files, 480 images) with source commit, git commit, Chromium/Playwright image digest, OS, Python and bundled font hashes; `twinsight manifest` writes it and `twinsight verify-manifest` fails closed on missing, changed or unexpected files (`src/twinsight/manifest.py`).
- **Lockfile and Docker digest pin.** `uv.lock` pins the dependency set; the Dockerfile pins `mcr.microsoft.com/playwright/python:v1.65.3-noble@sha256:480ed466…`.
- **Tests:** `tests/test_manifest.py`, `tests/test_gate_cli.py`, `tests/test_evaluate.py`, `tests/test_hygiene.py`, and EVALUATION_VERDICT/Ed25519 coverage in `tests/test_certify.py`.

## [0.3.0] — 2026-12-06

### Added

- **Comparative multi-model free VLM evaluation & runner hardening:** Extended `twinsight/runner/client.py` and `twinsight/__main__.py` with cache-keyed `--max-tokens` (default `1024`), provider-pinned endpoints (`allow_fallbacks: false`), `--preset free-vlm` / `--tiers` / `--models` selection, stratified pair-complete `--limit` sampling, per-call latency/usage telemetry, and structured error recording. Added a 40-pair comparative benchmark across three OpenRouter `:free` vision models (`reports/live-benchmark/`, `baselines/live.json`, `240/240` calls served, `28/28` live gate checks passing).
- **Domain-separated SHA-256 seeding (`--seed-mode hashed`):** Added `derive_seed(master_seed, prop, index)` across `twinsight/generate/factory.py`, `pipeline.py`, and `__main__.py` while preserving `--seed-mode offset` as default for `twinsight-v0.3` digest (`17a22379`) parity (`tests/test_seed_independence.py`).
- **Dual-oracle & CDP `DOM.getBoxModel` box cross-check:** Unified `pipeline.validate_spec_dom` and `validate_pair` with `M1_SPEC_LIE` / `M4_NOOP_TWIN`, added independent CDP `DOM.getBoxModel` layout verification inside `Renderer.render()` and `M2_BBOX_REMEASURE`, and added full 8-gate test coverage (`tests/test_validation_issue2.py`).
- **Pipeline micro-benchmarks, audit calibration & enterprise guide:** Added `scripts/bench_pipeline.py` (generating `reports/benchmarks.json` and [`docs/BENCHMARKS.md`](docs/BENCHMARKS.md)), multi-rater Cohen's kappa calibration tests (`tests/test_audit_calibration.py`), [`docs/ENTERPRISE_READINESS.md`](docs/ENTERPRISE_READINESS.md), and [`AGENTS.md`](AGENTS.md).

### Baseline Dataset & Offline Verification

- **Counterfactual dataset (`twinsight-v0.3`):** 240 pairs (480 offline Chromium renders, `1280x720`, bundled Liberation Sans fonts, zero network requests) across 4 UI archetypes and 8 properties (`6` pixel-decided + `2` text-variant).
- **Zero-model control arms & single-frame ablation:** `control_blank` (`0%`), `control_ocr` (`25%` overall, `100%` text-variant), `control_a11y` (`62.5%`), plus deterministic blind stand-in ablation (`20% -> 10%` overall, `50% -> 23%` on `affordance_state` & `scroll_dependence`).
- **Human audit & Docker CI appliance:** Standalone 80-pair offline audit HTML workspace with Cohen's kappa scoring, `37`-check offline regression gate (`baselines/main.json`), and zero-network container execution (`Dockerfile`, `docker-compose.yml`).
