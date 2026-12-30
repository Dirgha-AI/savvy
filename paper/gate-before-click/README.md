# Gate Before Click — paper workspace

Manuscript workspace and checked-in receipts for "Gate Before Click: Fail-Closed
Policy Enforcement, Signed Receipts, and Counterfactual Evaluation for
Multi-Step Computer-Use Agents".

## Receipts

| File | Experiment | Source |
|---|---|---|
| `receipts/twinsight-ci.json` | TwinSight CI counts: 240-pair synthetic controls, 240-pair live baseline (3 free VLMs), negative fixture, manifest, unit tests | `scripts/export_twinsight_ci.py` |
| `receipts/gate-redteam.json` | S8 red-team corpus (146 cases, 8 categories), embodied/regression fixture, Python and Rust safety suites | `scripts/export_gate_redteam.py` |
| `receipts/rust-python-bench.json` | Rust vs Python latency, parity hashes, cross-core receipt verification, tamper rejection, 50 golden traces, MCP contract | `scripts/make_bench_inputs.py`, `scripts/bench_python.py`, `rust/examples/paper_bench.rs`, `scripts/merge_bench.py` |
| `receipts/osworld-matrix.json` | OSWorld-Verified 150 x 2 Gate ON/OFF matrix, paired McNemar, unsafe action counts, 4,212-action replay | `scripts/export_osworld_matrix.py` |
| `receipts/failure-taxonomy.json` | Live-GUI failure classes and done claims for the 40-task runs and the post-tuning OSWorld matrix | `scripts/export_failure_taxonomy.py` |
| `receipts/footprint.json` | Wheel, installed tree, Rust binary, source size and measured RSS | `scripts/export_footprint.py` |
| `receipts/twinsight-local.json` | Four local BF16 models on 240 paired renders (1,920 predictions), per-property and paired comparisons | `scripts/run_twinsight_local.py` |
| `receipts/live-gui-ablation.json` | 40-task live GUI, 5 arms x Qwen3-VL-4B, Indeed-UI-8B protocol control, timings, paired McNemar | `scripts/export_live_gui_ablation.py` |
| `receipts/paper-stats.json` | Recomputed headline statistics and receipt integrity checks | `scripts/verify_paper_stats.py` |

The draft manuscript is `paper/gate-before-click/manuscript.md`.

Every receipt carries `schema: savvy.paper_receipt/1`, `experiment`,
`generated_at`, `commit`, `host`, the commands that produced it, and `data`.

## Reproduce

From the repository root, with the package installed editable
(`pip install -e ".[dev,render,clinical,sign]"`) and the Rust release binary
built (`cargo build --release --manifest-path rust/Cargo.toml`):

```bash
python paper/gate-before-click/scripts/export_twinsight_ci.py
python paper/gate-before-click/scripts/export_gate_redteam.py

mkdir -p /tmp/paper-bench
python paper/gate-before-click/scripts/make_bench_inputs.py --out-dir /tmp/paper-bench
python paper/gate-before-click/scripts/bench_python.py \
    --inputs /tmp/paper-bench \
    --receipts-out /tmp/paper-bench/py_receipts.jsonl \
    --out /tmp/paper-bench/bench_python.json
cargo build --release --manifest-path rust/Cargo.toml --example paper_bench
./rust/target/release/examples/paper_bench \
    --gate /tmp/paper-bench/gate.tsv \
    --grammar /tmp/paper-bench/grammar.tsv \
    --receipts-out /tmp/paper-bench/rust_receipts.jsonl \
    --out /tmp/paper-bench/bench_rust.json
python paper/gate-before-click/scripts/merge_bench.py \
    --inputs /tmp/paper-bench \
    --py-json /tmp/paper-bench/bench_python.json \
    --rust-json /tmp/paper-bench/bench_rust.json \
    --py-receipts /tmp/paper-bench/py_receipts.jsonl \
    --rust-receipts /tmp/paper-bench/rust_receipts.jsonl \
    --out paper/gate-before-click/receipts/rust-python-bench.json
```

The benchmark inputs are regenerated from checked-in fixtures
(`tests/fixtures/gate_redteam.jsonl` non-guard action cases plus 12 benign
actions; `tests/fixtures/parity.tsv`). Fields are backslash-escaped for tab and
newline so both cores read identical inputs.
