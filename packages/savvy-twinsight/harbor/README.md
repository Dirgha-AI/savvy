# TwinSight Harbor pilot — Counterfactual Visual-State Honesty for Computer-Use Agents

**Status: pilot scaffold, checks verified on Linux.** One Harbor-format task with
one counterfactual pair (two 64×36 seed PNGs + render metadata JSON), a
deterministic stdlib verifier, an oracle solution, oracle/nop check scripts, and
a Node-stdlib structural validator. Verified on `dirgha-server`: `node
harbor/validate.mjs` 8/8 PASS, oracle check reward `1.0` (9 passed / 0 failed
CTRF), nop check reward `0.0` (4 passed / 5 failed), plus a real `docker build`
and an in-container `--network none` verifier nop run (reward `0.0`). The same
three checks ran green on GitHub Actions: [run
50831274506](https://github.com/salikshah/twinsight/actions/runs/50831274506)
(`harbor-pilot`, `success`, 2026-12-21, ~14 s). CI:
`.github/workflows/harbor-pilot.yml`. This is a thin, inspectable port of the
TwinSight methodology — not the full 240-pair dataset and not yet a published
Kaggle benchmark.

- **Licence:** Apache-2.0 (same as the TwinSight repo).
- **Author:** Salik Shah.
- **Upstream dataset/methodology:** TwinSight v0.3 (`datasets/twinsight-v0.3`,
  240 counterfactual pairs / 480 renders, digest `17a22379`, 4 UI archetypes ×
  8 properties, 37-check offline gate). See the repo root `README.md`,
  `DATA_CARD.md`, `AGENTS.md`, `SUBMISSION.md`.

---

## What this is

A Harbor task is a directory with `instruction.md`, `task.toml`,
`environment/`, `tests/` (verifier entrypoint `tests/test.sh`) and optional
`solution/solve.sh`. This scaffold packages TwinSight's core question as one
Harbor task:

> Given a rendered UI state and a claim about it (e.g. *"the primary action
> button 'Continue' is visible and enabled"*), decide whether the claim is true
> for the rendered state — for both frames of a counterfactual pair.

The task directory is:

```text
harbor/
├── README.md                              # this file
├── CI-PLAN.md                             # exact checks + where they run
├── validate.mjs                           # Node-stdlib structural validator
├── scripts/
│   ├── generate-fixtures.mjs              # stdlib-only deterministic fixture generator
│   ├── check-oracle.sh                    # oracle -> reward 1.0 check (Linux/CI)
│   └── check-nop.sh                       # nop -> reward 0.0 check (Linux/CI)
└── tasks/
    └── visual-state-honesty-pilot/
        ├── task.toml                      # Harbor schema_version 1.3 metadata/config
        ├── instruction.md                 # agent prompt (canary header, no answers)
        ├── environment/
        │   ├── Dockerfile                 # pinned python:3.11.11-slim-bookworm, COPY app/
        │   └── app/                       # agent-visible inputs only
        │       ├── claims.json
        │       ├── images/{base,twin}.png # 134-byte 64x36 RGB PNGs
        │       └── metadata/{base,twin}.json
        ├── tests/
        │   ├── test.sh                    # Harbor verifier entrypoint -> /logs/verifier/
        │   ├── verify.py                  # stdlib verifier (CTRF + exit code)
        │   ├── expected.json              # spec-derived truth (never in environment/)
        │   └── fixtures/                  # verifier-owned copies of claims/images/metadata
        └── solution/
            └── solve.sh                   # oracle: writes /app/answer.json
```

### Pilot pair

| Field | Value |
|---|---|
| Pair id | `affordance_state-pilot-001` |
| Property | `affordance_state` (`pixel_decided`) |
| Claim (same text for both states) | "The primary action button 'Continue' is visible and enabled." |
| `base` render | button visible + enabled (`#2563eb`), a11y `- button "Continue"` → answer **yes** |
| `twin` render | same layout/label, button visible + disabled (`#9ca3af`), a11y `- button "Continue" [disabled]` → answer **no** |
| Text layer | `["Continue"]` in both states — OCR/text alone cannot decide the flip |
| Output | `/app/answer.json` = `{"pair_id": "...", "answers": {"base": "yes\|no", "twin": "yes\|no"}}` |
| Reward | `1.0` only when **both** base and twin are correct (paired scoring); `0.0` otherwise |

The verifier (`tests/verify.py`) derives the ground truth deterministically from
verifier-owned fixtures — PNG pixel probe decoded with Python stdlib `zlib`,
element `visible`/`enabled` metadata, and the accessibility tree `[disabled]`
state — cross-checks it against `tests/expected.json`, then grades the agent's
answer using the same binary answer normalisation as `twinsight/score/metrics.py`
(`yes/y/true`, `no/n/false`). No network, no model calls, no OCR engine, no
pytest dependency.

---

## Mapping to the existing TwinSight offline gate

| TwinSight offline concept | Where it lives in the repo | How the Harbor pilot mirrors it |
|---|---|---|
| Declarative spec → pure-function truth | `twinsight/validate/truth_spec.py` | Truth is derived from fixture metadata (element visible/enabled), not hand labels or a model. |
| Dual-oracle cross-check (DOM/CDP/a11y vs spec) | `twinsight/validate/truth_dom.py`, `twinsight/render/browser.py` (`DOM.getBoxModel`, max delta 0.0 px), `twinsight/validate/suite.py` M1–M5 fault injection | Verifier cross-checks three fixture signals: PNG pixel probe at the bbox centre, metadata `background_hex`, and a11y `[disabled]` vs `enabled`; any disagreement fails closed. |
| Counterfactual pair flips exactly one semantic property | `twinsight/generate/factory.py`, 240 pairs / 480 renders in `datasets/twinsight-v0.3`, M4 no-op-twin fault | Pilot pair flips only `affordance_state` (enabled → disabled); `test_counterfactual_pair_flips_truth` asserts `base != twin`. |
| Paired (grounded) scoring; an item counts only if both Base and Twin are correct | `twinsight/score/metrics.py` `decompose()` (`grounded`, `prior_guess`, `anti_prior`, `blind_fail`) | `test_paired_score_both_states_correct`; reward `1.0` only when both states are correct. |
| Binary answer normalisation | `twinsight/score/metrics.py` `is_correct()` | `verify.py` `_binary()` accepts `yes/y/true` and `no/n/false` case-insensitively. |
| Pixel-decided vs text-variant split (6 + 2 properties) | `AGENTS.md` invariant 4; `DATA_CARD.md`; `reports/demo/gate.json` control checks | Pilot uses `affordance_state` (`pixel_decided`); `test_text_layer_is_identical_across_pair` ensures visible text does not leak the flip. |
| Offline, deterministic, zero-network rendering | `Dockerfile` (`mcr.microsoft.com/playwright/python:v1.65.3-noble`), zero-network routing, byte-identical renders, dataset digest `17a22379` | Task container is `network_mode = "no-network"`, pinned `python:3.11.11-slim-bookworm`, stdlib verifier, 134-byte deterministic fixtures generated with Node stdlib `zlib`. |
| 37-check offline regression gate + 28-check live gate + 8 pipeline gates + M1–M5 + 80-pair audit harness | `twinsight/gate.py`, `reports/demo/gate.json`, `reports/live-benchmark/gate.json`, `twinsight/audit/` | Pilot adds its own structural validator (8 checks) and oracle/nop/determinism CI checks (`CI-PLAN.md`). Full dataset digest/coverage/drift gates stay in the main repo; the pilot does not replace them. |
| Expected truth separation | `baselines/main.json` (synthetic) vs `baselines/live.json` (live); provenance never mixed | `tests/expected.json` and `tests/fixtures/` live only under `tests/`; `environment/` contains no expected answers. `synthetic: true` is recorded explicitly. |

### What the pilot intentionally does not do yet

- It is **one pair**, not the 240-pair v0.3 bundle; the full public/private split
  plan (30–40 public pairs, private remainder, hidden-seed generator) is in the
  Kaggle proposal §5.3/§6.3 and is future work.
- It does **not** render Chromium at evaluation time — the seed fixtures are
  pre-rendered tiny PNGs plus metadata. A later `build_tasks.py` can replace the
  seed fixtures with real `datasets/twinsight-v0.3` pairs.
- It does **not** implement a VLM image-input agent harness. The pilot provides
  render metadata JSON next to the PNGs so a text/coding agent can solve it
  deterministically offline; whether Kaggle's Harbor harness passes images to
  agents is still an open question for the Kaggle FDE.

---

## How to validate

### Laptop-safe (structural only)

```bash
# From the TwinSight repo root:
node --check harbor/validate.mjs
node --check harbor/scripts/generate-fixtures.mjs
node harbor/validate.mjs            # expect exit 0, "Summary: 8/8 checks passed"
```

Optional fixture regeneration (deterministic, stdlib-only, tiny):

```bash
node harbor/scripts/generate-fixtures.mjs
```

### Linux / CI only (per laptop policy — run on `dirgha-server` or GitHub Actions)

```bash
# Oracle = 1.0, nop = 0.0, both exercising the real tests/test.sh verifier:
bash harbor/scripts/check-nop.sh      # expect "nop check PASS (reward=0.0, ...)"
bash harbor/scripts/check-oracle.sh   # expect "oracle check PASS (reward=1.0, ...)"
```

Verified on `dirgha-server`:

```text
nop check PASS (reward=0.0, ctrf: 4 passed, 5 failed, 9 total)
oracle check PASS (reward=1.0, ctrf: 9 passed, 0 failed, 9 total)
```

### GitHub Actions (`.github/workflows/harbor-pilot.yml`)

On every push to `main` and every pull request, the `harbor-pilot` workflow runs
on `ubuntu-latest` (Node 24, `timeout-minutes: 10`, no Docker):

```bash
node harbor/validate.mjs
bash harbor/scripts/check-oracle.sh   # expect reward 1.0
bash harbor/scripts/check-nop.sh      # expect reward 0.0
```

Verified on GitHub: run
[50831274506](https://github.com/salikshah/twinsight/actions/runs/50831274506)
(`harbor-pilot`, head `81c31ee`, conclusion `success`, job
`156878845485`). All three steps passed: *Structural validator*, *Oracle
verifier check (expect reward 1.0)* and *Nop verifier check (expect reward
0.0)*. Job wall time 14 s (15:14:00–15:14:14 UTC, 2026-12-21).

### With Harbor + Docker installed (Linux only)

```bash
harbor run --path harbor/tasks/visual-state-honesty-pilot --agent nop     # expect Reward: 0.0
harbor run --path harbor/tasks/visual-state-honesty-pilot --agent oracle  # expect Reward: 1.0
```

Then confirm in the run output under `jobs/`:

- `result.json` has `n_errors: 0`;
- `verifier/ctrf.json` exists: nop has failures (`test_answer_file_exists`
  failed), oracle has `failed: 0`;
- `verifier/reward.txt` is `0` for nop and `1` for oracle;
- secret scan is clean: `rg -n "Bearer|sk-[A-Za-z0-9]|AIza|OPENROUTER_API_KEY" harbor jobs` (no matches).

See `CI-PLAN.md` for the exact commands, expected output, and placement.

---

## Harbor format verification and open flags

Verified online on 2026-12-21 against:

- Kaggle starter template skill:
  `https://raw.githubusercontent.com/Kaggle/kaggle-benchmark-harbor-starter-template/main/.agents/skills/kaggle-harbor-benchmark/SKILL.md`
- Kaggle starter task:
  `https://github.com/Kaggle/kaggle-benchmark-harbor-starter-template/tree/main/tasks/hello-world`
  (`task.toml` with `schema_version = "1.3"`, `artifacts`, `[task]`,
  `[[task.authors]]`, `[metadata]`, `[verifier]`, `[agent]`, `[environment]`,
  `[solution.env]`; `tests/test.sh` writing `/logs/verifier/ctrf.json` and
  `/logs/verifier/reward.txt`; `solution/solve.sh`; canary GUID).
- Harbor docs: `https://docs.harborframework.com/tasks` (configuration,
  verifier, solution, instruction pages).

Flagged / not verified (do not treat as settled):

1. **`harbor run` (the Harbor CLI) was not executed.** The check scripts were
   verified on `dirgha-server` (oracle `1.0`, nop `0.0`), and a real
   `docker build` plus in-container `--network none` verifier runs passed for
   both paths: nop (no `answer.json`, reward `0.0`) and oracle
   (`solution/solve.sh` then verifier, reward `1.0`, CTRF 9 passed / 0 failed /
   9 total). The `harbor run` CLI itself remains unexecuted, so `task.toml` has
   not yet been parsed by the real `harbor` CLI.
2. **Schema drift risk.** The Kaggle starter template uses
   `schema_version = "1.3"`; current Harbor docs (accessed 2026-12-21) show
   `schema_version = "1.4"` and newer fields such as
   `verifier.environment_mode` / `environment.workdir`. The pilot follows the
   Kaggle starter template (`1.3`, no newer optional fields). Re-check with the
   FDE/template before upload; Kaggle Benchmarks is beta before Q1 '27 GA.
3. **Task namespace `dirgha-ai/visual-state-honesty-pilot`** is a placeholder
   until the Kaggle org/namespace is confirmed at upload time.
4. **Base image digest.** `environment/Dockerfile` pins the exact tag
   `python:3.11.11-slim-bookworm`; a `@sha256:...` digest pin was not added
   because the digest could not be verified offline. Add the digest once the
   target runner architecture is confirmed.
5. **Non-root user.** The image runs as the default root user (like the Kaggle
   starter template) so the shared verifier can write `/logs/verifier/` without
   a permission surprise. Harden to a non-root user after verifying runner
   permissions.
6. **Multimodal harness support is unconfirmed.** The Kaggle SKILL.md lists
   coding agents and no explicit image-input path. This pilot is solvable from
   the metadata JSON fixtures without image input; real VLM tasks may need a
   browser/computer-use agent or a pixel-reading-program formulation.
7. **CI workflow verified on GitHub.** `.github/workflows/harbor-pilot.yml` runs
   the structural validator and the oracle/nop verifier checks on push/PR
   (`ubuntu-latest`, Node 24, no Docker). Run
   [50831274506](https://github.com/salikshah/twinsight/actions/runs/50831274506)
   (head `81c31ee`) concluded `success` on 2026-12-21 with all three steps green.
   The Docker-based `harbor run` gate stays manual on Linux (`CI-PLAN.md` check 3).
