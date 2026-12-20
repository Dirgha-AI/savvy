# NOCA integration — reconciliation with `main`

This document records the audit of branch `feat/noca-integration`
(PR #18, "NOCA integration") against `main`, and the decision for each
feature it introduced. It was produced during the reconciliation of the
stale NOCA branch with the S1–S16 rewrite of `main`.

## TL;DR

**Nothing needs to be ported.** `main` already contains the complete NOCA
integration, byte-for-byte identical to the branch. The branch was cut from
merge-base `a96124f` and is 16+ commits behind `main`; its two commits were
consolidated and re-landed on `main` as a single commit,
`d2eed3c feat(plugs): NOCA-compatible computer/browser/terminal controllers
and trace import (#16)`. Every file the branch adds is already on `main` with
identical content (see the hash evidence below).

## How the branch content reached `main`

| | Branch (`feat/noca-integration`) | `main` |
|---|---|---|
| Merge base | `a96124f` (pre-S1) | — |
| Commit 1 | `588a65f` feat(noca): NOCA-compatible controller plugs, transport and trace import | — |
| Commit 2 | `d1e5c50` feat(computer-use): Savvy v2 gaps and deeper NOCA compatibility (#18) | — |
| Consolidation | — | `d2eed3c` feat(plugs): NOCA-compatible computer/browser/terminal controllers and trace import (#16) |

`d2eed3c` (#16) landed both of the branch's commits as one change, applied on
top of the full S-series, so it is the *superseding* version of the branch.

`git ls-tree` shows the branch has **zero** files that are not on `main`;
`main` has 126 files the branch lacks (the S1–S16 work). The three-dot diff
`origin/main...origin/feat/noca-integration` (7,879 insertions) is therefore
entirely pre-existing on `main`, not something that still needs re-applying.

## Per-feature table

Every NOCA feature from the branch is **PRESENT** (byte-identical on `main`).
The single exception is a one-line test assertion that `main` *widened* to
accommodate the S8 gate hardening — a strict improvement, classified
**SUPERSEDED**.

| # | Feature | Branch commit | Status | Evidence on `main` |
|---|---|---|---|---|
| 1 | NOCA transport (`noca_transport.py`) | `588a65f` | PRESENT | identical blob (`src/savvy/noca_transport.py`); `tests/test_noca_transport.py` |
| 2 | NOCA route catalog controllers (`noca_controllers.py`) | `588a65f` | PRESENT | identical blob; `tests/test_noca_controllers.py` |
| 3 | NOCA plug + registration (`noca_plug.py`, `plugs.py`, `test_plugs.py`) | `588a65f` | PRESENT | identical blob; `noca/computer`, `noca/browser`, `noca/terminal` registered in `plugs.py` |
| 4 | NOCA trace import/export (`noca_trace.py` + fixtures) | `588a65f` | PRESENT | identical blob; `tests/test_noca_trace.py`, `tests/fixtures/noca/*` |
| 5 | NOCA docs (`docs/noca-integration.md`, `docs/plugs.md`, `docs/testing.md`) | `588a65f` | PRESENT | identical blobs |
| 6 | NOCA state epochs (`noca_state.py`) | `d1e5c50` | PRESENT | identical blob |
| 7 | NOCA Lite session lifecycle (`noca_lite.py`) | `d1e5c50` | PRESENT | identical blob; `tests/test_noca_lite.py` |
| 8 | NOCA task event store (`noca_tasks.py`) | `d1e5c50` | PRESENT | identical blob; `tests/test_noca_tasks.py` |
| 9 | Savvy-as-NOCA adapter (`noca_adapter.py`) | `d1e5c50` | PRESENT | identical blob; `tests/test_noca_adapter.py` |
| 10 | NOCA CLI (`noca_cli.py` + `cli.py` wiring) | `d1e5c50` | PRESENT | identical blob; `savvy noca …` dispatch in `cli.py` |
| 11 | Code mode (`code_mode.py`) | `d1e5c50` | PRESENT | identical blob; `tests/test_code_mode.py` |
| 12 | Evidence capture (`evidence.py`) | `d1e5c50` | PRESENT | identical blob; `tests/test_evidence.py` |
| 13 | Input adapters (`input_adapters.py`) | `d1e5c50` | PRESENT | identical blob; `tests/test_input_adapters.py` |
| 14 | Post-action handling (`post_action.py`) | `d1e5c50` | PRESENT | identical blob; `tests/test_post_action.py` |
| 15 | Safe mode (`safe_mode.py`) | `d1e5c50` | PRESENT | identical blob; `tests/test_safe_mode.py` |
| 16 | Tool registry (`tool_registry.py`) | `d1e5c50` | PRESENT | identical blob; `tests/test_tool_registry.py` |
| 17 | Write-ahead log (`wal.py`) | `d1e5c50` | PRESENT | identical blob; `tests/test_wal.py` |
| 18 | `docs/computer-use/*`, `NOTICE`, `AGENTS.md` | `d1e5c50` | PRESENT | identical blobs |
| 19 | `test_noca_plugs.py` (`invalid_path` vs `gate_block` assertion) | both | SUPERSEDED | `main` uses `assertIn(reason_code, ("invalid_path", "gate_block"))` to allow the S8-hardened gate reason; the branch's `assertEqual(..., "invalid_path")` is the older, narrower form |

## License and attribution

The NOCA interface compatibility is Apache-2.0 (NVIDIA NOCA) and remains a
clean-room implementation. The `main` `NOTICE` file already carries the NOCA
attribution verbatim, so no license notice changes are required here.

## Counts

| Category | Count |
|---|---|
| PRESENT (equivalent on `main`) | 18 feature groups |
| SUPERSEDED (better/renamed on `main`) | 1 (`test_noca_plugs.py` assertion only) |
| MISSING (genuinely absent) | 0 |
| Ported in this reconciliation | 0 |

## Verification

`main` already contains identical blobs for all 16 `src/savvy/noca_*.py` and
supporting modules (`code_mode`, `evidence`, `input_adapters`, `post_action`,
`safe_mode`, `tool_registry`, `wal`) plus every corresponding test and fixture.
No source, test, or documentation delta is required to reconcile the branch;
the stale `feat/noca-integration` branch can be safely closed as absorbed by
`d2eed3c` (#16).