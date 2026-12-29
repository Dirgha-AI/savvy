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
