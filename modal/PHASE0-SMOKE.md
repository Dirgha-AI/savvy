# Phase-0 Modal smoke receipt (2026-12-16)

First working grounding baseline run on Modal, executed from `screenspot_eval.py`.

| Field | Value |
|---|---|
| Model | `Qwen/Qwen3-VL-4B-Instruct` |
| Dataset | `bevaya/ScreenSpot` (test split, Apache-2.0) |
| Samples | 10 |
| Accuracy (point-in-bbox, xywh) | **0.70** |
| Accuracy (xyxy interpretation) | 0.70 (bbox is normalized; both interpretations agree after scaling) |
| Parse failures | 0 |
| GPU | L4 |
| Wall GPU-hours | 0.0096 (~35 s) |
| Est. cost | ~$0.01 (L4 $0.742/h) |

Verification: receipt written to the `savvy-results` Modal volume
(`Qwen__Qwen3-VL-4B-Instruct__bevaya__ScreenSpot__n10.json`), CLI exit 0, app
`ap-5vmMvKQjDAkrLwkHXaMcIU`.

Notes:
- The n=20 run before this one had a bbox-scaling bug (normalized coords compared to
  pixel points) and a malformed-JSON parse miss; it is superseded and must not be cited.
- n=10 is a harness check, not a benchmark result. Scaling estimate: ~0.0035 GPU-h/sample
  → full ScreenSpot test split (~1,173 rows) ≈ 4 GPU-h ≈ **$3 on L4**, well inside the
  $72.50 available (Starter $30 + workspace $42.50).
- Next runs add per-app breakdowns and the Fara1.5-9B / UI-TARS-1.5-7B comparison on L40S.

## Full baseline run (same day, n=1,272)

| Field | Value |
|---|---|
| Model | `Qwen/Qwen3-VL-4B-Instruct` |
| Dataset | `bevaya/ScreenSpot` test (full split) |
| Samples | 1,272 |
| Accuracy | **0.6297** (xywh; 0.6116 under xyxy) |
| Parse failures | 0 |
| Wall GPU-hours | **0.5395** on L4 → **~$0.40** |

Per-group accuracy (worst first): android/icon 0.369 · ios/icon 0.449 · android/text 0.496 ·
macos/icon 0.526 · ios/text 0.547 · tool/icon 0.636 · gitlab/icon 0.649 · windows/icon 0.656 ·
forum/text 0.674 · forum/icon 0.674 · shop/icon 0.750 · windows/text 0.765 · tool/text 0.808 ·
macos/text 0.823 · gitlab/text 0.865 · shop/text 0.915.

Reading: mobile (android + ios) icon/text grounding is the weak spot; desktop text grounding is
strong. That is direct evidence for phone-specific training data (such as AndroidControl and AITW)
and for keeping a high-resolution phone eval in the gate.

## Three-model comparison (full ScreenSpot test, n=1,272)

All receipts in the `savvy-results` volume. Re-scored offline with one identical, documented
string-aware parser (`scripts/rescore_screenspot.py`).

| Model | Recorded first pass | **Re-scored strict** | Lenient | No parseable point | GPU-h | Cost |
|---|---:|---:|---:|---:|---:|---:|
| `Qwen/Qwen3-VL-4B-Instruct` (L4) | 0.6297 | **0.6423** | 0.6423 | 0 | 0.540 | ~$0.40 |
| `microsoft/Fara1.5-9B` (L40S) | 0.0770 | 0.1918 | 0.1934 | 38 | 0.606 | ~$1.21 |
| `ByteDance-Seed/UI-TARS-1.5-7B` (L40S) | 0.1336 | 0.1580 | 0.1596 | 30 | 0.325 | ~$0.65 |

**Decision:** Qwen3-VL-4B-Instruct is the grounder default under a common prompt by a wide margin.
The 9B/7B numbers are **harness-limited** (generic prompt; these models expect native action
formats) and are not a verdict on their agentic ability. A native-prompt harness variant is the
fair re-test before any swap. Total Phase-0 spend to date ≈ **$2.30** of $72.50.

Why the low numbers: Fara replies in prose with mixed/malformed coordinate encodings; UI-TARS
emits `{"x": "344,221", "y": "0.5"}`-style mixed strings. Both are real format-robustness findings
for a *decider/grounder in our stack*, where a strict parseable action is required.




## ScreenSpot-Pro full run (Qwen3-VL-4B, n=1,581)

| Field | Value |
|---|---|
| Dataset | `likaixin/ScreenSpot-Pro` (MIT), 26 professional apps |
| Samples | 1,581 |
| **Correct accuracy (bbox verified xyxy)** | **0.2581** |
| Same receipt under xywh (wrong interpretation) | 0.3789 |
| Parse failures | 0 |
| GPU | L4, 0.7016 GPU-h ≈ **$0.52** |
| Per-app range | 0.0588 (worst) … 0.7429 (best) |

**Gate: 0.2581 < 0.55 → do NOT conclude the model is too weak yet.** This run is harness-limited:
images are downsampled to 1 MP (`max_pixels`) though Pro screenshots are up to 4K, and the prompt is
generic rather than the official ScreenSpot-Pro protocol. Published 7B-class numbers (49–62%) use
the official protocol at higher resolution. Next experiment before any LoRA spend: official-style
variant (max_pixels 4M, bbox-style answer) on a 260-image subset; only if that still misses the gate
do we start Recipe A.

Cumulative Phase-0 spend ≈ **$2.82** of $72.50.

### Resolution experiment (ScreenSpot-Pro, 10/app = 260 images)

| Config | Accuracy (xyxy, correct) | GPU-h | Cost |
|---|---|---|---|
| 1 MP (full set, n=1,581) | 0.2581 | 0.7016 | ~$0.52 |
| 1 MP (52-image subset) | 0.2885 | ~0.15 | ~$0.11 |
| **4 MP (260-image subset)** | **0.4269** | 0.2125 | ~$0.16 |

Conclusion: input resolution is the dominant harness limiter (≈ +14 points from 1→4 MP on
overlapping-quality subsets). Gate 0.55 still not met at 4 MP, so the next step is 8 MP (L40S)
before any LoRA spend; only if 8 MP saturates below the gate do we train Recipe A.

### 8 MP probe (260-image subset, L40S)

| Config | Accuracy (xyxy, correct) | GPU-h | Cost |
|---|---|---|---|
| 4 MP | 0.4269 | 0.2125 | ~$0.16 |
| **8 MP** | **0.4462** | 0.1173 | ~$0.23 |

Resolution gain 4->8 MP is only +1.9 points: saturation around 0.45. The 0.55 gate is not met
under this harness. Per the decision rule, **Recipe A (grounder LoRA) is now justified**; the
residual caveat is prompt protocol (official Pro protocol may still add points, but the trend no
longer supports waiting on resolution alone). Cumulative Phase-0 spend ~ $3.21 of $72.50.
