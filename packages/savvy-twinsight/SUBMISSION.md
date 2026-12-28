# TwinSight — Technical Report

**Counterfactual UI-agent benchmark that catches visual-prior guessing behind 100% single-frame accuracy.**

TwinSight renders paired web screens (`Base` and `Twin`) from one declarative JSON specification (`twinsight-v0.3`, `240` pairs / `480` renders across `4` UI archetypes and `8` properties) where exactly one semantic property flips, causing the ground-truth answer to invert (`YES` -> `NO`). An evaluation task passes only when the vision model answers **both** frames correctly.

**Demo Video:** [TwinSight: Demo (YouTube)](https://youtu.be/0Ivc_Ty87Xg) · **Provenance:** [`PROVENANCE.md`](PROVENANCE.md) · **Data card:** [`DATA_CARD.md`](DATA_CARD.md)

---

## Key Verified Findings

### 1. Live Multi-Model VLM Evaluation (`synthetic: false`, $0.00 Free-Tier Benchmark)

A 40-pair stratified evaluation (`--limit 5` pairs/property, `--max-tokens 1024`, `allow_fallbacks: false`) across three OpenRouter vision models completed `240/240` API calls cleanly and passed all `28/28` regression checks in [`reports/live-benchmark/`](reports/live-benchmark/failure_map.md):

| Model | Base Acc (1-Frame) | Twin Acc | Paired (Grounded) | Prior Guess | Blind Spot Exposed by Pairing |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`nvidia/nemotron-3.5-super-vl:free`** | `100%` | `85%` | **`85%`** | `15%` | `affordance_state` drops `100% -> 0%` (`-100 pp`); `modal_occlusion` `100% -> 80%` |
| **`nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free`** | `100%` | `88%` | **`88%`** | `12%` | `scroll_dependence` drops `100% -> 40%` (`-60 pp`) |
| **`particle-ai/particle-1:free`** | `98%` | `100%` | **`98%`** | `0%` | `focus_state` `80%` (`4/5`) |

Single-frame scoring overstates both Nvidia Nemotron models at `100%` while hiding up to `15 pp` of state blindness and distinct per-property failure modes. Rate-limited Google Gemma endpoints returned HTTP `429` in pre-flight checks and are transparently excluded in [`reports/live-benchmark/README.md`](reports/live-benchmark/README.md).

### 2. Zero-Model Control Arms (`synthetic: true`, 240 Pairs / 480 Renders)

- **`control_blank`**: `0%` overall — proves zero label/position leakage.
- **`control_ocr`**: `25%` overall (`100%` on `density_counting` and `label_swap`; `0%` on the six pixel-decided properties) — enforces separated pixel-vs-text reporting.
- **`control_a11y`**: `62.5%` overall (`100%` on five state properties; explicitly returns `unable` on `modal_occlusion`, `scroll_dependence`, and `density_counting`).
- **Blind stand-in ablation**: Re-scoring the deterministic `"always enabled"` baseline drops accuracy from `20%` single-frame to `10%` paired overall (`50% -> 23%` on `affordance_state` and `scroll_dependence`).

---

## Architecture & Quality Hardening

- **Dual-Oracle + Independent CDP Cross-Check:** `Renderer.render()` verifies injected DOM hit-test geometry (`elementFromPoint()`) against independent Chrome DevTools Protocol `DOM.getBoxModel` bounding boxes (`max_delta = 0.0px`) and declarative `truth_spec` assertions (`M1`–`M5` fault-injection tests, `8/8` pipeline gates PASS).
- **Zero-Overlap Deterministic Seeding (`--seed-mode hashed`):** Domain-separated SHA-256 derivation (`derive_seed`) eliminates seed collisions across dataset split sizes while preserving `--seed-mode offset` for exact `17a22379` digest compatibility.
- **CI Regression Gates (`baselines/main.json` & `baselines/live.json`):** Enforces dataset digest immutability, synthetic-vs-live provenance separation, coverage parity, parse-rate stability, and a `3 pp` accuracy regression cap. Savvy CI's `gate` job runs the `37` synthetic checks and the `28` live replay checks, plus a negative fixture that must exit 1.
- **Reproducible Benchmarks & Calibration Tests:** `scripts/bench_pipeline.py` records per-stage timings (`docs/BENCHMARKS.md`, `reports/benchmarks.json`), supported by `275` passing pytest checks (6 browser-dependent skips) on Python 3.11 and 3.12 without a browser; the Docker appliance (`Dockerfile`) runs the full suite with Chromium. `datasets/twinsight-v0.3/MANIFEST.json` pins every file's SHA-256 and provenance (`twinsight verify-manifest`).

---

## Reproduction

```bash
pip install -e ".[dev,render]"
playwright install chromium
python -m pytest -q
python -m twinsight all --pairs 30 --synthetic blind --run-name demo
python -m twinsight gate --run-name demo --dataset datasets/twinsight-v0.3 --baseline baselines/main.json
python -m twinsight gate --run-name live-benchmark --dataset datasets/twinsight-v0.3 --baseline baselines/live.json
python -m twinsight verify-manifest --dataset datasets/twinsight-v0.3
```
