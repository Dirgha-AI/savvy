<h1 align="center">TwinSight — <code>savvy-twinsight</code></h1>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache_2.0-blue.svg" alt="License: Apache 2.0"></a>
  <a href="https://github.com/Dirgha-AI/savvy/actions/workflows/ci-fast.yml"><img src="https://github.com/Dirgha-AI/savvy/actions/workflows/ci-fast.yml/badge.svg" alt="Savvy CI"></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-blue.svg" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/Oracle-DOM_%2B_CDP_%2B_Spec-teal.svg" alt="Dual DOM + CDP + Spec Oracle">
  <img src="https://img.shields.io/badge/Gate-37_Synthetic_%2B_28_Live_Replay_Checks-informational.svg" alt="Regression gate: 37 synthetic + 28 live replay checks">
</p>

<p align="center">
  <strong>Counterfactual UI-agent evaluation: render the same web screen twice, flip one semantic property, and measure whether vision models actually read the interface or guess from priors.</strong>
</p>

<p align="center">
  An item counts only when the model gets <em>both</em> frames right—exposing blind spots hidden behind 100% single-frame scores.<br/>
  <strong><a href="SUBMISSION.md">Technical Report</a></strong> · <strong><a href="DATA_CARD.md">Data Card</a></strong> · <strong><a href="PROVENANCE.md">Provenance</a></strong><br/>
  Compatible with <strong>OpenRouter VLMs</strong> · <strong>Playwright Chromium</strong> · <strong>Chrome DevTools Protocol</strong> · <strong>Accessibility Trees</strong> · <strong>Docker</strong>
</p>

---

## Where this lives

TwinSight is folded into **Savvy** (`Dirgha-AI/savvy`) as the `savvy-twinsight` package under `packages/savvy-twinsight/`:

- **Distribution:** `savvy-twinsight` (source-installable; not yet published to PyPI)
- **Import module:** `twinsight` (preserved from 0.3.0)
- **CLI:** `twinsight` (preserved) — `twinsight gate`, `twinsight run`, `twinsight certify`, `twinsight manifest`, `twinsight verify-manifest`, …
- **Savvy facade:** `savvy evaluate-pair` scores one counterfactual pair and emits bounded evidence
- **Source lineage:** `salikshah/twinsight` at `a2bbc03f27c718c6ca9c80ce7f17f18247e8d8df` (see [`PROVENANCE.md`](PROVENANCE.md))

The counterfactual regression gate runs directly in Savvy's CI: the `twinsight` job runs the test suite on Python 3.11 and 3.12, and the `gate` job runs the 37 synthetic checks against `baselines/main.json`, the 28 live replay checks against `baselines/live.json`, and a negative fixture that must exit 1.

---

## Why TwinSight?

Standard GUI benchmarks hand a vision-language model one screenshot and one question, such as *"Is Continue enabled?"* Two structural flaws distort those leaderboards:

1. **Prior guessing scores high for free.** Most production buttons are enabled. Guessing `"yes"` scores `50%` on a single-frame split without inspecting a pixel. TwinSight requires both frames of a counterfactual pair (`Base` and `Twin`) to be answered correctly, dropping a blind stand-in from `50%` single-frame to `23%` paired on `affordance_state` (`-27 pp`, `-10 pp` overall).
2. **High single-frame averages hide specific visual failures.** On a live 40-pair evaluation across three OpenRouter vision endpoints (`$0.00` free-tier spend, `240/240` calls served), both Nvidia Nemotron models scored `100%` on Base frames alone—yet paired evaluation revealed `0%` on `affordance_state` for `nvidia/nemotron-3.5-super-vl:free` (`-15 pp` overall) and `40%` on `scroll_dependence` for `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free` (`-12 pp` overall).
3. **Manual labels decay and text leaks answers.** Row indices let text/OCR shortcuts answer counting tasks (`control_ocr = 100%` on `density_counting` and `label_swap`) without looking at the layout. TwinSight proves ground truth programmatically from DOM + CDP geometry + declarative spec logic, and separates text-solvable tasks from pixel-decided tasks.

---

## Verified Benchmark & Control Results

### Live Multi-Model VLM Evaluation (`synthetic: false`, 40 Stratified Pairs/Model)

Every prediction below was served over pinned OpenRouter `:free` endpoints (`allow_fallbacks: false`, `240/240` calls completed, `28/28` live replay checks PASS against `baselines/live.json`):

| Model | Base Acc (1-Frame) | Twin Acc | Paired (Grounded) | Largest Exposed Blind Spot (Unpaired -> Paired) |
| :--- | :--- | :--- | :--- | :--- |
| **`nvidia/nemotron-3.5-super-vl:free`** | `100%` (`91%–100%`) | `85%` (`71%–93%`) | **`85%`** (`71%–93%`) | `affordance_state`: **`100% -> 0%`** (`-100 pp`); `modal_occlusion`: `100% -> 80%` |
| **`nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free`** | `100%` (`91%–100%`) | `88%` (`74%–95%`) | **`88%`** (`74%–95%`) | `scroll_dependence`: **`100% -> 40%`** (`-60 pp`); `affordance_state` / `modal_occlusion`: `100% -> 80%` |
| **`particle-ai/particle-1:free`** | `98%` (`87%–100%`) | `100%` (`91%–100%`) | **`98%`** (`87%–100%`) | `focus_state`: `80%` (`4/5`) |

*(See [`reports/live-benchmark/failure_map.md`](reports/live-benchmark/failure_map.md) for McNemar tests, Wilson CIs, and full exclusion disclosure for rate-limited Gemma endpoints.)*

### Zero-Model Control Arms (`synthetic: true`, 240 Pairs / 480 Renders)

| Control Arm | Input Signal | Overall Acc | Pixel-Decided Tasks | Text-Variant Tasks | What It Proves |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`control_blank`** | Neither image nor text | `0%` | `0%` | `0%` | Zero ground-truth leakage across Base/Twin labels |
| **`control_ocr`** | Visible text tokens only | `25%` | `0%` | `100%` (`density_counting`, `label_swap`) | Proves why text-variant properties are isolated and reported separately |
| **`control_a11y`** | Browser Accessibility Tree | `62.5%` | `100%` on 5 state props; `unable` on 3 pixel props | `100%` | Establishes structural ceiling vs pixel-only tasks (`modal_occlusion`, `scroll_dependence`, `density_counting`) |

---

## Quickstart

### Option A — Offline pipeline, gate and tests (Python 3.11+, `$0` spend)

From the Savvy repository root:

```bash
pip install -e "packages/savvy-twinsight[dev,render,clinical,sign]"
cd packages/savvy-twinsight

# Regression gates against the committed baselines (no API key)
python -m twinsight run --run-name ci --synthetic blind --controls
python -m twinsight gate --run-name ci --baseline baselines/main.json
python -m twinsight gate --run-name live-benchmark --dataset datasets/twinsight-v0.3 --baseline baselines/live.json

# Per-file SHA-256 manifest and provenance
python -m twinsight verify-manifest --dataset datasets/twinsight-v0.3

# Full offline suite (render 240 pairs + 8/8 validation gates + controls + audit sheet)
python -m twinsight all --pairs 30 --synthetic blind --run-name demo

# Unit tests (no browser)
python -m pytest -q --ignore=tests/test_render.py
```

From Savvy, score one counterfactual pair and emit bounded evidence:

```bash
savvy evaluate-pair --dataset packages/savvy-twinsight/datasets/twinsight-v0.3 \
  --pair-id affordance_state-007-lc --base yes --twin no --json
```

### Option B — Reproducible Docker appliance (Linux Chromium, digest-pinned)

```bash
docker build -t savvy-twinsight:ci packages/savvy-twinsight
docker run --rm --entrypoint python savvy-twinsight:ci -m pytest -q
docker run --rm -v "$PWD/out:/app/reports" savvy-twinsight:ci \
  gate --run-name demo --dataset datasets/twinsight-v0.3 --baseline baselines/main.json
```

The base image is pinned by digest (`mcr.microsoft.com/playwright/python:v1.65.3-noble@sha256:480ed466…`), and `uv.lock` pins the Python dependency set.

### Option C — Run a live VLM sweep via OpenRouter (`$OPENROUTER_API_KEY`)

```bash
export OPENROUTER_API_KEY=sk-or-...
python -m twinsight run --run-name live --preset free-vlm --limit 5 --max-tokens 1024
python -m twinsight report --run-name live
```

The runner reads the key from the caller or `OPENROUTER_API_KEY` only; it never reads a local credential store.

### Signed evaluation outcomes

```bash
# Deployment certificate (ISO timestamps, base64 signature)
python -m twinsight certify --gate reports/ci/gate.json --config config.json --out cert.json --sign-key key.pem

# Lokahi EVALUATION_VERDICT envelope (integer-only, hex Ed25519 signature, bounded evidence)
python -m twinsight certify --format evaluation-verdict --gate reports/ci/gate.json \
  --config config.json --out verdict.json --sign-key key.pem
```

`--format evaluation-verdict` emits the canonical `EVALUATION_VERDICT` record consumed by Lokahi's witness adapter (bounded evidence only — never an ALLOW decision).

---

## Technical Architecture & Diagrams

### Counterfactual Verification Flow

<p align="center">
  <img src="docs/assets/twinsight-oracle-flow.svg" alt="TwinSight dual-oracle generation and paired grading flow" width="100%" />
</p>

### Single-Frame Inflation vs. Counterfactual Accuracy

<p align="center">
  <img src="docs/assets/twinsight-findings.svg" alt="TwinSight live VLM paired drop and zero-model controls" width="100%" />
</p>

<details>
<summary>Text flowchart &amp; regression gate states (Mermaid)</summary>

```mermaid
flowchart LR
    SP["Declarative JSON UI Spec<br/>4 Archetypes · 8 Semantic Properties"] --> GEN["Counterfactual Factory<br/>offset OR SHA-256 hashed seed"]
    GEN --> B["Base Variant Render<br/>Playwright 1280x720 · No Net"]
    GEN --> T["Twin Variant Render<br/>1 Property Flipped"]
    B --> OR["Dual-Oracle + CDP Cross-Check<br/>DOM hit-test · CDP DOM.getBoxModel · truth_spec"]
    T --> OR
    OR -->|"Must agree + flip Base -> Twin"| M["8 Pipeline Gates &amp; M1–M5 Fault Suite"]
    M --> CTRL["3 Zero-Model Control Arms<br/>blank · ocr · a11y"]
    M --> RUN["Provider-Pinned VLM Runner<br/>allow_fallbacks: false · max-usd cap"]
    CTRL --> SC["Paired vs Single-Frame Scorer<br/>Failure Map · Audit Sheet · 2x2 Bias"]
    RUN --> SC
```

```mermaid
stateDiagram-v2
    [*] --> ValidatePair: Candidate Base + Twin
    ValidatePair --> Rejected: Spec lies to DOM (M1) OR Bounding boxes drift on CDP (M2)
    ValidatePair --> Rejected: Disabled control hidden (M3) OR No answer flip (M4)
    ValidatePair --> Rejected: Occlusion hit-test mismatch (M5) OR Unintended network request
    ValidatePair --> VerifiedDataset: 8/8 Gates Pass (pHash &gt; 0, CDP max delta 0.0px)
    VerifiedDataset --> GateCheck: Run twinsight gate
    GateCheck --> Exit0: Digest matches · Provenance separated · Coverage intact · Drift &lt;= 3pp
    GateCheck --> Exit1: Synthetic/real mixed · Coverage shrink · Drift &gt; 3pp
```

</details>

### Core Engineering Mechanisms

- **Independent CDP Box Verification (`src/twinsight/render/browser.py`):** Captures `DOM.getBoxModel` layout boxes via Chrome DevTools Protocol independently of injected JavaScript `getBoundingClientRect()`, verified across pairs with `max_delta = 0.0px`.
- **Non-Overlapping Deterministic Seeding (`--seed-mode hashed`):** Domain-separated SHA-256 seeding (`derive_seed(master_seed, property, index)`) eliminates index collisions across split sizes while preserving `--seed-mode offset` for exact `twinsight-v0.3` digest (`17a22379`) parity.
- **M1–M5 Fault Injection (`src/twinsight/validate/suite.py`):** Every release tests intentional pipeline corruptions—lying specs (`M1`), bounding box skew (`M2`), invisible disabled states (`M3`), unflipped no-op twins (`M4`), and false occlusion (`M5`)—to prove the oracle fails closed.
- **Per-file manifest and provenance (`src/twinsight/manifest.py`):** `datasets/twinsight-v0.3/MANIFEST.json` pins every file's SHA-256 (tasks, metadata, PNGs, DOM JSON, HTML) plus source commit, git commit, Chromium/Playwright image digest, OS, Python and bundled font hashes; `twinsight verify-manifest` fails closed on any mismatch, missing or extra file.

### Measured Pipeline Throughput (`docs/BENCHMARKS.md`)

Measured on CPU via `scripts/bench_pipeline.py` (`--pairs 2`, `16` pairs / `32` renders, recorded in [`reports/benchmarks.json`](reports/benchmarks.json) and [`docs/BENCHMARKS.md`](docs/BENCHMARKS.md); Windows host measurement, quoted as measured):

| Stage | Throughput (median) | Notes |
| :--- | :--- | :--- |
| **Spec & Pair Generation (`build_pairs`)** | `2,918.1 pairs/s` | `5.48 ms` per 16-pair call (`11` repeats) |
| **Headless Chromium Render (`Renderer.render`)** | `0.754 renders/s` | `p50 1,242.7 ms`, `p95 1,930.0 ms` (incl. DOM + CDP box extract) |
| **Dual-Oracle Validation (`truth_dom` + `truth_spec`)** | `43,273.3 pairs/s` | `0.75 ms` single-pass over 32 rendered DOMs |
| **Pairwise pHash16 Separation Check** | `11.86 pairs/s` | Median pHash16 distance `59`, median changed pixels `0.77%`, `0` identical pairs |
| **Failure Map & Integrity Gate (`gate.compare` / `score_all`)** | `32,779.0 pred/s` / `59,178.6 checks/s` | Zero-cost CI regression validation |

---

## Documentation Index

- [`PROVENANCE.md`](PROVENANCE.md) — source commit, fold map, licences and pinned digests
- [`AGENTS.md`](AGENTS.md) — coding-agent guide: module map, scientific invariants, and verification gates
- [`SUBMISSION.md`](SUBMISSION.md) — concise technical report and evaluation findings
- [`DATA_CARD.md`](DATA_CARD.md) — dataset schema, counterfactual properties, digest, and provenance split
- [`docs/BENCHMARKS.md`](docs/BENCHMARKS.md) — stage-by-stage timing & throughput measurements
- [`docs/ENTERPRISE_READINESS.md`](docs/ENTERPRISE_READINESS.md) — provider pinning, budget caps, CI gating, and audit governance
- [`reports/live-benchmark/failure_map.md`](reports/live-benchmark/failure_map.md) — full 40-pair comparative live VLM evaluation
- [`CHANGELOG.md`](CHANGELOG.md) — versioned engineering changes
- [`SECURITY.md`](SECURITY.md) — credential handling and reporting

---

## License

Licensed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE). Bundled Liberation Sans fonts are under SIL OFL 1.1 (`src/twinsight/assets/OFL.txt`).
