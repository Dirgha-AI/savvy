# Benchmark harness

`src/savvy/benchmark.py` runs task packs of recorded, selector-free action plans against
in-memory fixture environments and scores them deterministically. It is the harness behind
the 50-task pack in `tests/fixtures/bench/` and the CI regression gate.

It is not an agent evaluation and it is not a sandbox. The plan in each task is replayed
as written; the environments are small scene graphs (fields, links, buttons, toggles), not
real browsers, phones or desktops. No screen, network, device or model is touched. The
harness catches pack drift, replay nondeterminism and scoring regressions, and it gives
every task a hash-chained receipt.

## Pack format

A pack is one of:

- **JSONL** (`.jsonl`): one task object per line; blank lines are skipped.
- **JSON** (`.json`): an array of task objects, or `{"version": 1, "tasks": [...]}`.

One task:

```json
{"id":"browser-contact-send-via-link","environment":"browser","instruction":"Open the contact page from the home page and send a message.","actions":[{"kind":"click","target":"Contact"},{"kind":"type","target":"Name","text":"Ada"},{"kind":"type","target":"Email","text":"ada@example.test"},{"kind":"type","target":"Message","text":"Hello from the benchmark."},{"kind":"click","target":"Send"}],"success":{"expect":{"scene":"thanks","flags":{"sent":true},"fields":{"Name":"Ada"}}},"tags":["form","navigation"]}
```

| Field | Required | Meaning |
|---|---|---|
| `id` | yes | Unique slug matching `[a-z0-9][a-z0-9._-]*`. |
| `environment` | yes | `browser`, `phone` or `desktop`. |
| `instruction` | yes | What the task asks, in natural language. |
| `setup` | no | Initial state overrides: `scene`, `fields`, `flags`. |
| `actions` | yes | 1-50 recorded steps, each `{kind, target?, text?}`. |
| `success` | yes | `{"expect": {...}}`; the final state must contain every expected key. |
| `tags` | no | List of strings for grouping. |
| `description` | no | Free-form note. |

Action kinds are `open`, `click`, `type`, `key`, `swipe` and `read`. Targets are visible
labels; `key` takes `back`, `home` or `enter`.

**Selector-free.** Actions may only carry `kind`, `target` and `text`. Element-addressing
keys (`selector`, `xpath`, `css`, `point`, `coords`, `bbox`, `element_id`, `ref`, ...) and
any other key are rejected at load time.

`success.expect` is matched as a recursive subset: expected objects must be present key by
key, while lists and scalars must match exactly. It can assert `scene`, `flags`, `fields`
and `history` of the final state.

## Fixture environments

Each environment is a `World` of named scenes. A scene has a URL/key and labelled
elements: a `field` accepts text, a `link` navigates, a `button` can require fields and set
flags, a `toggle` flips one flag. A fresh `FixtureExecutor` is created per replay, so no
task leaks state into another.

| Environment | Scenes (fixture) |
|---|---|
| `browser` | home, login, account, settings, profile, contact, thanks, careers, engineer, designer, apply, docs, results |
| `phone` | home, messages, messages_sent, contacts, contact_ada, contact_grace, settings, clock, alarms |
| `desktop` | desktop, notes, files, documents, editor, projects, report, terminal, settings |

Executors are injected: `run_pack(tasks, executors={"browser": factory, ...})`. A factory
returns a fresh object with `environment`, `state`, `reset(overrides)` and
`run(action) -> str`. Omitting `executors` uses the three fixture worlds.

## Scoring and replay conformance

Each task is replayed **twice** on fresh executors. A task passes only when:

1. every action applies without an error,
2. the final state matches `success.expect`, and
3. both replays produce the same state digest and the same action trace.

The report records per task: `status`, `reason` (`ok`, `action_error`,
`success_mismatch`, `nondeterministic`, `missing_executor`), `steps`, `replay` and a
SHA-256 `state_sha256` digest. The score is passed tasks divided by total tasks. Output
ordering follows the pack, so the JSON report is byte-for-byte reproducible.

## Running

From the repository root:

```bash
# Score the 50-task pack and print the human summary.
PYTHONPATH=src python -m savvy.benchmark tests/fixtures/bench/pack-50.jsonl

# CI gate: exit non-zero if the score drops or a baseline-passing task regresses.
PYTHONPATH=src python -m savvy.benchmark tests/fixtures/bench/pack-50.jsonl \
    --baseline tests/fixtures/bench/baseline.json

# Same run with an audit trail and a JSON report on disk.
PYTHONPATH=src python -m savvy.benchmark tests/fixtures/bench/pack-50.jsonl \
    --baseline tests/fixtures/bench/baseline.json \
    --receipts bench-receipts.jsonl --report bench-report.json

# Intentional baseline refresh (review the diff before committing it).
PYTHONPATH=src python -m savvy.benchmark tests/fixtures/bench/pack-50.jsonl \
    --write-baseline tests/fixtures/bench/baseline.json
```

The baseline run prints:

```
pack: pack-50.jsonl
score: 50/50 (1.000)
environments: browser 18/18, desktop 16/16, phone 16/16
failures: none
regression gate: PASS (score 1.000 >= baseline 1.000)
```

Options: `--json` prints the report object instead of the summary, `--report FILE`
writes it, `--receipts FILE` appends the receipt chain, `--write-baseline FILE` saves the
current result as the new baseline.

Exit codes: `0` gate passed, `1` regression or broken receipt chain, `2` usage, pack or
baseline error.

## Baseline and regression gate

`tests/fixtures/bench/baseline.json` stores the score and one `pass`/`fail` status per
task. The gate fails when:

- the report score is below the baseline score (with 1e-6 slack for stored rounding),
- a task that passed in the baseline now fails, or
- a baseline task is missing from the report.

New tasks are allowed, and a baseline-failing task that now passes is an improvement.
Update the baseline only for an intended change, and review the diff.

## Receipts

With `--receipts`, one record per task is appended to a hash-chained JSONL log:

```json
{"seq":0,"prev":"GENESIS","kind":"benchmark","payload":{"task":"browser-contact-send-via-link","environment":"browser","status":"pass","steps":5,"state_sha256":"...","replay":"match","reason":"ok"},"hash":"..."}
```

The log holds task ids, statuses, counts, digests and reason codes only - never
instructions, field values or action text. Verify it with `savvy.receipts.verify` or the
printed `receipts: ... (chain ok (N records))` line.

## Tests

`tests/test_benchmark.py` covers the 50-task score, reproducibility, receipts, replay
conformance, injected executors, malformed packs and the regression gate (planted
regression fails, baseline passes). Run it alone with:

```bash
PYTHONPATH=src python -m unittest discover -s tests -p 'test_benchmark.py' -v
```
