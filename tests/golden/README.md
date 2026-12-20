# Golden replay traces

Each `traces/NNN-*.json` file pins one deterministic replay run:

- `trace_id` — explicit run id, or `null` to derive it from the seeded RNG.
- `seed` — seed for `SeededRng` (trace id / nonce material only).
- `clock_ticks` — prescribed `FakeClock` readings (non-decreasing ints).
- `workflow` — version-1 replay workflow passed to `ReplayEngine`.
- `executor_script` — per-call results (`{"result": "ok"}`) or errors
  (`{"error": "message"}`); extra calls default to `{"result": "ok"}`.
- `verifier_script` — per-call booleans or `{"error": "message"}`; extra calls
  default to `True`.
- `max_steps` — optional step cap (default 100).
- `expected` — pinned `ok`, `steps`, `succeeded`, `failed_at`,
  `receipt_hashes`, `receipt_sha256` (file bytes) and `result_sha256`
  (SHA-256 of JCS(`result.to_dict()`)).

Run the checks (CI never updates):

```bash
PYTHONPATH=src python -m savvy.golden
PYTHONPATH=src python -m unittest tests.test_replay_golden -v
```

After an intentional contract change, regenerate expectations explicitly and
review the diff before committing:

```bash
PYTHONPATH=src python -m savvy.golden --update
```

The runner replays each trace on a fresh temporary receipt log with
`FakeClock`, `SeededRng`, `ScriptedExecutor` and `ScriptedVerifier`, then
compares every pinned field and verifies the hash chain. Two runs of the same
trace must produce byte-identical JSONL.
