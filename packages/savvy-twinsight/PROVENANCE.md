# Provenance — `savvy-twinsight`

## Source

- **Repository:** `salikshah/twinsight` (public, Apache-2.0)
- **Commit:** `a2bbc03f27c718c6ca9c80ce7f17f18247e8d8df` (21 Dec 2026)
- **Folded into:** `Dirgha-AI/savvy`, package directory `packages/savvy-twinsight/`
- **Distribution:** `savvy-twinsight` (version `0.4.0b0`, source-installable; not yet published to PyPI)
- **Import module:** `twinsight` (preserved from 0.3.0)
- **CLI:** `twinsight` (preserved); Savvy facade: `savvy evaluate-pair`

## What moved

| Source path | Destination |
|---|---|
| `twinsight/` (33 modules) | `src/twinsight/` |
| `tests/` (15 modules + new manifest/outcome/gate-cli/evaluate/hygiene tests) | `tests/` |
| `baselines/{main,live}.json` | `baselines/` |
| `datasets/twinsight-v0.3/` (240 pairs / 480 renders) | `datasets/twinsight-v0.3/` + `MANIFEST.json` |
| `reports/live-benchmark/`, `reports/live-sample-nemotron/`, `reports/demo/` (without `audit/`) | `reports/` |
| `docs/{BENCHMARKS,ENTERPRISE_READINESS}.md`, `docs/assets/` | `docs/` |
| `harbor/` (pilot task + validator) | `harbor/` |
| `scripts/bench_pipeline.py` | `scripts/` |
| `README.md`, `CHANGELOG.md`, `DATA_CARD.md`, `SUBMISSION.md`, `AGENTS.md`, `LICENSE`, `NOTICE`, `Dockerfile`, `docker-compose.yml` | package root |

## What did not move

- `reports/TwinSight_Innodata_Submission.pdf` / `.pptx` — submission styling stays in the frozen source repository as archive material.
- `reports/demo/audit/audit_key.json` (and the generated demo audit payload/sheet) — the committed ground-truth key was removed; `audit_key.json` is never committed.
- `docs/demo/` screenshots — not referenced by the package docs.

## Compatibility identifiers

The wire schema identifiers `twinsight.gate/1`, `twinsight.run/1`, `twinsight.audit.key/1`, `twinsight.audit.payload/1` and the dataset name `twinsight-v0.3` are preserved so the committed baselines and reports remain comparable. The distribution name is `savvy-twinsight`; the product field in certificates and evaluation verdicts is `savvy-twinsight`.

## Pinned digests

- **Dataset digest (`dataset_digest`):** `17a22379557792549c010551a00eb363` (over `tasks.jsonl` + PNGs)
- **Per-file manifest digest:** see `datasets/twinsight-v0.3/MANIFEST.json` (`digest`, 1442 files, 480 images)
- **Container base image:** `mcr.microsoft.com/playwright/python:v1.65.3-noble@sha256:480ed4660a817474a498c4d4f8cd58871a6d4354e57aa048d8ed53c3f2cc17f6`
- **Python dependency lock:** `uv.lock` (35 packages, hashes pinned)
- **Bundled fonts:** Liberation Sans Regular/Bold + OFL.txt hashed in `MANIFEST.json` provenance

## Manifest build environment

`datasets/twinsight-v0.3/MANIFEST.json` was generated on Linux x86_64 with Python 3.13.5 on top of Savvy commit `adb01c6c0bca9c5c3002813fb73f73fc20c08d6e`. `provenance.chromium.executable_sha256` is filled when the manifest is generated in an environment with Playwright's Chromium installed; the Chromium build is pinned by the container image digest above.

## Licences

- Code and dataset: Apache-2.0 (`LICENSE`, `NOTICE`).
- Bundled Liberation Sans fonts: SIL Open Font License 1.1 (`src/twinsight/assets/OFL.txt`).
- Dataset is synthetic: no customer data, no scraped screenshots, no personal information.
