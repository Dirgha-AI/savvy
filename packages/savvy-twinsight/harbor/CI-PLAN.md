# Harbor pilot CI plan

Exact checks to wire for the TwinSight Harbor pilot, with expected results and
where each check runs. **Laptop policy:** only the structural checks (Node
stdlib) run locally; verifier execution, Docker, and Harbor run on
`dirgha-server` or GitHub Actions (`ubuntu-latest`).

Status (verified on `dirgha-server`, Linux): `node harbor/validate.mjs` 8/8
PASS; `bash harbor/scripts/check-oracle.sh` PASS reward `1.0` (9 passed / 0
failed CTRF); `bash harbor/scripts/check-nop.sh` PASS reward `0.0` (4 passed / 5
failed); and a real `docker build` + in-container `--network none` verifier run
succeeded with reward `0.0` (nop path, no `answer.json` mounted). GitHub
Actions: run
[50831274506](https://github.com/salikshah/twinsight/actions/runs/50831274506)
(`harbor-pilot`, head `81c31ee`, conclusion `success`) ran checks 1–2 green —
all three steps passed in 14 s on 2026-12-21. Still remaining: the oracle path
inside a real container and the `harbor run` CLI gate (check 3). CI:
`.github/workflows/harbor-pilot.yml` runs checks 1–2 on push/PR.

---

## Check 1 — Structural validator (any OS, laptop-safe)

Runs in seconds, no Python, no Docker, no network.

```bash
cd <repo-root>
node --check harbor/validate.mjs
node --check harbor/scripts/generate-fixtures.mjs
node harbor/validate.mjs
```

Expected:

- exit code `0`;
- stdout ends with `Summary: 8/8 checks passed` and `RESULT: PASS`.

Verified: 8/8 PASS locally and on `dirgha-server` (23 files, ~80 KB total).

What `validate.mjs` checks (all stdlib Node):

1. `required_files` — all 23 task/verifier/oracle/script files exist and are non-empty.
2. `task_toml_schema` — basic TOML parser accepts `task.toml`; checks
   `schema_version == "1.3"`, `artifacts` includes `/app/answer.json`,
   `[task]` org/name + description + keywords + first author `Salik Shah`,
   `[metadata]`, positive `[verifier].timeout_sec` and `[agent].timeout_sec`,
   `[environment].network_mode == "no-network"`, `os == "linux"`, positive
   `build_timeout_sec`.
3. `instruction_md` — non-empty, canary GUID present, names `/app/claims.json`
   and `/app/answer.json`, does not leak expected base/twin answers.
4. `dockerfile_pinned_offline` — `FROM` pinned by exact tag/digest (not
   `:latest`), no `curl`/`wget`/`pip install`/`apt-get install`/`npm install`,
   `COPY app/ /app/` present.
5. `verifier_ctrf_and_reward` — `tests/test.sh` defaults
   `VERIFIER_DIR=/logs/verifier`, invokes `verify.py`, guards `ctrf.json` and
   writes `reward.txt`; `verify.py` emits CTRF `results`/`summary`/`tests` and
   reads `/app/answer.json` by default; no expected-answer file or
   `ground_truth`/`answers` object exists under `environment/`.
6. `oracle_nop_scripts` — `solution/solve.sh` (oracle), `scripts/check-oracle.sh`,
   `scripts/check-nop.sh`, and `tests/test.sh` have bash shebangs and the
   required oracle-answer / reward logic.
7. `fixtures_self_consistent` — `environment/app/*` is byte-identical to
   `tests/fixtures/*`; PNGs decode to 64×36; pixel probe matches metadata
   `background_hex` and `probe.expected_hex`; a11y `[disabled]` agrees with
   `enabled`; label is in the text layer; derived base/twin truths match
   `tests/expected.json` and flip; text layer is identical across the pair;
   every fixture file is ≤ 4096 bytes.
8. `harbor_size_budget` — no file under `harbor/` > 64 KB, total < 200 KB.

### Fixture determinism re-run (Linux; also works in Git Bash)

```bash
cd <repo-root>
find harbor/tasks/visual-state-honesty-pilot -type f \( -name '*.png' -o -name '*.json' \) -print0 \
  | sort -z | xargs -0 sha256sum > /tmp/harbor-fixtures.before
node harbor/scripts/generate-fixtures.mjs
find harbor/tasks/visual-state-honesty-pilot -type f \( -name '*.png' -o -name '*.json' \) -print0 \
  | sort -z | xargs -0 sha256sum > /tmp/harbor-fixtures.after
diff -u /tmp/harbor-fixtures.before /tmp/harbor-fixtures.after
git diff --exit-code -- harbor/tasks/visual-state-honesty-pilot
```

Expected: no diff, exit `0` (generator is deterministic; PNGs carry no
timestamps, JSON has fixed key order).

---

## Check 2 — Oracle = 1.0 / nop = 0.0 (Linux only: `dirgha-server` or Actions)

These run the real `tests/test.sh` + `tests/verify.py` with temp path
overrides, no Docker and no network.

```bash
cd <repo-root>
bash harbor/scripts/check-nop.sh
bash harbor/scripts/check-oracle.sh
```

Expected stdout:

```text
nop check PASS (reward=0.0, ctrf: 4 passed, 5 failed, 9 total)
oracle check PASS (reward=1.0, ctrf: 9 passed, 0 failed, 9 total)
```

Verified on `dirgha-server` (2026-12-21) with exactly these two PASS lines and
exit `0`.

(9 verifier checks total: 4 fixture self-checks pass on nop, and the 5
answer-dependent checks fail when no answer exists — `test_answer_file_exists`,
`test_answer_schema_valid`, `test_base_claim_verdict`,
`test_twin_claim_verdict`, `test_paired_score_both_states_correct`. If the
counts differ, treat it as a failure to inspect.)

Each check asserts:

- `reward.txt` is exactly `0` (nop) or `1` (oracle);
- `ctrf.json` exists and parses, `results.tool.name == "twinsight-harbor-verifier"`;
- nop: `summary.failed > 0`, `test_answer_file_exists` failed;
- oracle: `summary.failed == 0`, `summary.passed == summary.tests`, and
  `test_base_claim_verdict`, `test_twin_claim_verdict`,
  `test_paired_score_both_states_correct` are present.

### Determinism re-run

Run both checks twice and require identical reward + CTRF test statuses:

```bash
for run in 1 2; do
  bash harbor/scripts/check-nop.sh
  bash harbor/scripts/check-oracle.sh
done
git diff --exit-code -- harbor/tasks/visual-state-honesty-pilot
```

Expected: both runs print identical `PASS` lines and exit `0`; fixtures
unchanged. (CTRF timestamps/durations vary by design; only rewards and test
statuses/names are deterministic.)

---

## Check 3 — Harbor integration gate (Linux + Docker: `dirgha-server` or Actions)

Executed on `dirgha-server`: `docker build` of `environment/Dockerfile`
succeeded, and the verifier ran inside the container with `--network none` for
both paths: nop (no `answer.json`) → reward `0.0`, and oracle
(`solution/solve.sh` then verifier) → reward `1.0` with CTRF 9 passed / 0 failed
/ 9 total. **Remaining:** the `harbor run` CLI itself. Requires Harbor installed
(`uv tool install harbor`) and Docker available.

```bash
cd <repo-root>
harbor run --path harbor/tasks/visual-state-honesty-pilot --agent nop
harbor run --path harbor/tasks/visual-state-honesty-pilot --agent oracle
```

Pass criteria:

- nop trial reward is `0.0`; oracle trial reward is `1.0`;
- `jobs/**/result.json` shows `n_errors: 0`;
- `jobs/**/verifier/ctrf.json` exists for both runs: nop has failed tests,
  oracle has `failed: 0`;
- `jobs/**/verifier/reward.txt` is `0` / `1`;
- no secrets in committed paths: `rg -n "Bearer|sk-[A-Za-z0-9]|AIza|OPENROUTER_API_KEY" harbor` returns no matches; scan `jobs/` before ever committing it;
- task container network is `no-network` per `task.toml` and the Dockerfile has
  no network installs (already checked structurally).

If the Harbor CLI rejects `task.toml` schema `1.3` (beta drift), update the
fields from the current Kaggle starter template and re-run `node harbor/validate.mjs`
plus this gate.

---

## Check 4 — Future checks when the pilot expands to the full split

From the Kaggle proposal §6.4, to add as more pairs/tasks are generated:

1. **Per-task oracle/nop** — every `tasks/<id>/` passes nop `0.0` and oracle
   `1.0`, `result.json` `n_errors: 0`.
2. **Schema lint** — every task has `task.toml`, `instruction.md`,
   `environment/Dockerfile`, `tests/`, `solution/solve.sh`; expected answers
   never under `environment/`.
3. **Twin-flip invariant** — for every pair in the manifest,
   `expected.base != expected.twin` (and text-variant properties are labelled
   and reported separately from pixel-decided ones).
4. **Determinism** — build image twice, compare hashes of `/app`; PNG SHA-256
   matches the dataset manifest (`twinsight-v0.3` digest `17a22379` when real
   v0.3 pairs are packaged).
5. **No-network smoke** — task container has no outbound access; no
   `curl`/`pip install` in Dockerfile `RUN`.
6. **Control sanity** — blank `0%`; OCR `0%` on pixel-decided properties (100%
   only on `density_counting`, `label_swap`); a11y reported separately (already
   enforced by the existing TwinSight gate/controls).
7. **Secret scan** over `jobs/` and `harbor/` (`Bearer`, `sk-`, `AIza`,
   `OPENROUTER_API_KEY`).
8. **Licence check** — Apache-2.0 + SIL OFL notice present; no third-party
   screenshots.
9. **Task count** — public sample = N, private = M, total = manifest count; no
   task silently skipped.

---

## Where each check runs

| Check | Laptop | `dirgha-server` (Linux) | GitHub Actions `ubuntu-latest` |
|---|---|---|---|
| `node --check` + `node harbor/validate.mjs` | ✅ allowed | ✅ | ✅ |
| Fixture determinism re-run | ✅ (tiny, < 1 s) | ✅ | ✅ |
| `check-nop.sh` / `check-oracle.sh` (real verifier) | ❌ tests only on Linux | ✅ | ✅ run 50831274506 `success` |
| `harbor run --agent nop/oracle` (Docker build) | ❌ no Docker builds | ✅ Docker build + nop verifier run verified; oracle-in-container + `harbor run` CLI remaining | ✅ (`ubuntu-latest` has Docker) |
| Full TwinSight gate (`python -m twinsight gate ...`) | ❌ | ✅ | ✅ existing `.github/workflows/ci.yml` |

### Wiring

- **GitHub Actions:** `.github/workflows/harbor-pilot.yml` (added) runs on push
  to `main` and on pull requests: checkout → setup-node 24 → `node
  harbor/validate.mjs` → `bash harbor/scripts/check-oracle.sh` → `bash
  harbor/scripts/check-nop.sh`, on `ubuntu-latest` with `timeout-minutes: 10`.
  Verified green: run
  [50831274506](https://github.com/salikshah/twinsight/actions/runs/50831274506)
  (`harbor-pilot`, head `81c31ee`, conclusion `success`, job `156878845485`;
  steps *Structural validator*, *Oracle verifier check*, *Nop verifier check*
  all `success`; 14 s). It is kept separate from `.github/workflows/ci.yml` and
  needs no Docker, so check 3 is not in CI yet; add `harbor run` only once the
  Harbor CLI version is pinned (Kaggle Benchmarks is beta and schema drift is
  possible).
- **`dirgha-server`:** sync the repo (or a worktree copy) and run checks 1–3 in
  a detached shell; read the log and `jobs/**/result.json` + `verifier/ctrf.json`.
- **Laptop:** run only check 1 and fixture regeneration; never run pytest,
  Docker, or Harbor locally.
