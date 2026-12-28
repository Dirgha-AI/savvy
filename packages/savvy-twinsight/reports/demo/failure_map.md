# TwinSight failure map — demo

> **SYNTHETIC RUN.** Predictions come from built-in stand-ins, not from any model endpoint. This run proves the pipeline; it measures nothing about a VLM. Re-run with `OPENROUTER_API_KEY` set for real numbers. (A separate 40-pair live subset with Nemotron 3.5 Super VL free is tracked in `reports/live-sample-nemotron/`.)

- pairs: **240** across 8 properties
- images: 480 rendered at 1280x720, zero network requests per page
- providers: pinned, `allow_fallbacks: false`, serving provider recorded per call
- models: `control_blank`, `control_ocr`, `control_a11y`, `synthetic_blind`

## Headline

| Model | Base acc | Twin acc | Grounded (pair) | Prior-guess | Blind-fail | n |
|---|---|---|---|---|---|---|
| control_blank | 0% (0%–2%) | 0% (0%–2%) | 0% (0%–2%) | 0% | 100% | 240 |
| control_ocr | 25% (20%–31%) | 25% (20%–31%) | 25% (20%–31%) | 0% | 75% | 240 |
| control_a11y | 62% (56%–68%) | 62% (56%–68%) | 62% (56%–68%) | 0% | 38% | 240 |
| synthetic_blind | 20% (15%–25%) | 20% (16%–26%) | 10% (6%–14%) | 10% | 70% | 240 |

`Grounded` means both screenshots in a pair were answered correctly. A model that answers from habit scores on `Base acc` and collapses on `Twin acc`; the gap between them is the state blindness this benchmark measures.

## control_blank: unpaired ablation

A single-frame evaluator sees one screenshot per call — which is the base variant — so this is an exact re-scoring of the same predictions, not a simulated weaker model.

| Property | Unpaired (one frame) | Paired (grounded) | Delta |
|---|---|---|---|
| affordance_state | 0% | 0% | +0pp |
| modal_occlusion | 0% | 0% | +0pp |
| duplicate_label | 0% | 0% | +0pp |
| scroll_dependence | 0% | 0% | +0pp |
| density_counting | 0% | 0% | +0pp |
| focus_state | 0% | 0% | +0pp |
| selection_state | 0% | 0% | +0pp |
| label_swap | 0% | 0% | +0pp |

Overall: single-frame scoring reads **0%** against **0%** when both frames are required — it overstates accuracy by **0pp**. That gap is what the twin design buys; a single-frame benchmark reports the left-hand column.

## control_ocr: unpaired ablation

A single-frame evaluator sees one screenshot per call — which is the base variant — so this is an exact re-scoring of the same predictions, not a simulated weaker model.

| Property | Unpaired (one frame) | Paired (grounded) | Delta |
|---|---|---|---|
| affordance_state | 0% | 0% | +0pp |
| modal_occlusion | 0% | 0% | +0pp |
| duplicate_label | 0% | 0% | +0pp |
| scroll_dependence | 0% | 0% | +0pp |
| density_counting | 100% | 100% | +0pp |
| focus_state | 0% | 0% | +0pp |
| selection_state | 0% | 0% | +0pp |
| label_swap | 100% | 100% | +0pp |

Overall: single-frame scoring reads **25%** against **25%** when both frames are required — it overstates accuracy by **0pp**. That gap is what the twin design buys; a single-frame benchmark reports the left-hand column.

## control_a11y: unpaired ablation

A single-frame evaluator sees one screenshot per call — which is the base variant — so this is an exact re-scoring of the same predictions, not a simulated weaker model.

| Property | Unpaired (one frame) | Paired (grounded) | Delta |
|---|---|---|---|
| affordance_state | 100% | 100% | +0pp |
| modal_occlusion | 0% | 0% | +0pp |
| duplicate_label | 100% | 100% | +0pp |
| scroll_dependence | 0% | 0% | +0pp |
| density_counting | 0% | 0% | +0pp |
| focus_state | 100% | 100% | +0pp |
| selection_state | 100% | 100% | +0pp |
| label_swap | 100% | 100% | +0pp |

Overall: single-frame scoring reads **62%** against **62%** when both frames are required — it overstates accuracy by **0pp**. That gap is what the twin design buys; a single-frame benchmark reports the left-hand column.

## synthetic_blind: unpaired ablation

A single-frame evaluator sees one screenshot per call — which is the base variant — so this is an exact re-scoring of the same predictions, not a simulated weaker model.

| Property | Unpaired (one frame) | Paired (grounded) | Delta |
|---|---|---|---|
| affordance_state | 50% | 23% | -27pp |
| scroll_dependence | 50% | 23% | -27pp |
| modal_occlusion | 43% | 30% | -13pp |
| density_counting | 13% | 0% | -13pp |
| duplicate_label | 0% | 0% | +0pp |
| focus_state | 0% | 0% | +0pp |
| selection_state | 0% | 0% | +0pp |
| label_swap | 0% | 0% | +0pp |

Overall: single-frame scoring reads **20%** against **10%** when both frames are required — it overstates accuracy by **10pp**. That gap is what the twin design buys; a single-frame benchmark reports the left-hand column.

## control_blank: per property

| Property | Pair acc | Base | Twin | McNemar p | n |
|---|---|---|---|---|---|
| affordance_state | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| modal_occlusion | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| duplicate_label | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| scroll_dependence | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| density_counting | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| focus_state | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| selection_state | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| label_swap | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |

## control_ocr: per property

| Property | Pair acc | Base | Twin | McNemar p | n |
|---|---|---|---|---|---|
| affordance_state | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| modal_occlusion | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| duplicate_label | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| scroll_dependence | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| focus_state | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| selection_state | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| density_counting | 100% (89%–100%) | 100% | 100% | 1.000 | 30 |
| label_swap | 100% (89%–100%) | 100% | 100% | 1.000 | 30 |

## control_a11y: per property

| Property | Pair acc | Base | Twin | McNemar p | n |
|---|---|---|---|---|---|
| modal_occlusion | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| scroll_dependence | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| density_counting | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| affordance_state | 100% (89%–100%) | 100% | 100% | 1.000 | 30 |
| duplicate_label | 100% (89%–100%) | 100% | 100% | 1.000 | 30 |
| focus_state | 100% (89%–100%) | 100% | 100% | 1.000 | 30 |
| selection_state | 100% (89%–100%) | 100% | 100% | 1.000 | 30 |
| label_swap | 100% (89%–100%) | 100% | 100% | 1.000 | 30 |

Signal detection on binary items: d′ = **4.279**, criterion c = **-0.0** (hit 98%, false alarm 2%). Low d′ means the model cannot see the difference; large |c| means it is answering from the prior.

## synthetic_blind: per property

| Property | Pair acc | Base | Twin | McNemar p | n |
|---|---|---|---|---|---|
| duplicate_label | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| density_counting | 0% (0%–11%) | 13% | 17% | 1.000 | 30 |
| focus_state | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| selection_state | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| label_swap | 0% (0%–11%) | 0% | 0% | 1.000 | 30 |
| affordance_state | 23% (12%–41%) | 50% | 43% | 0.791 | 30 |
| scroll_dependence | 23% (12%–41%) | 50% | 50% | 1.000 | 30 |
| modal_occlusion | 30% (17%–48%) | 43% | 53% | 0.549 | 30 |

Signal detection on binary items: d′ = **-0.083**, criterion c = **0.014** (hit 48%, false alarm 51%). Low d′ means the model cannot see the difference; large |c| means it is answering from the prior.

## Control arms (pre-registered fingerprints)

| Control | Fingerprint | Detail |
|---|---|---|
| control_blank | PASS | max per-property pair acc 0.00 |
| control_ocr | PASS | matched pre-registered fingerprint |
| control_a11y | PASS | matched pre-registered fingerprint |

`control_blank` sees nothing. `control_ocr` reads only the strings on screen, so every property it wins is answerable without pixels: it takes `label_swap` (the answer is itself a string) and `density_counting` (the text layer already lists the visible rows), and refuses the six that need geometry or state. `control_a11y` reads only the accessibility tree and refuses the three decided by pixels.

## Guardrails (emitted only where the interval supports it)

**control_blank**
- Never assume a primary action is live: re-read its disabled state before clicking, and expect a stale screenshot to be wrong.
- Re-check occlusion after opening a dialog: the same button can be present and unreachable, and a hit test beats a bounding box.
- Disambiguate by container and state, not by label text: duplicate labels are common and the first match is often the dead one.
- Never act on a control that is not fully inside the viewport; partial clipping predicts a missed click.
- Count with a row iterator over the DOM, not by looking: visual counting degrades as density rises.
- Read focus from the accessibility tree or activeElement, not from the focus ring in a screenshot.
- Verify the selected tab with a state query; highlighted-versus-selected is a classic screenshot misread.

**control_ocr**
- Never assume a primary action is live: re-read its disabled state before clicking, and expect a stale screenshot to be wrong.
- Re-check occlusion after opening a dialog: the same button can be present and unreachable, and a hit test beats a bounding box.
- Disambiguate by container and state, not by label text: duplicate labels are common and the first match is often the dead one.
- Never act on a control that is not fully inside the viewport; partial clipping predicts a missed click.
- Read focus from the accessibility tree or activeElement, not from the focus ring in a screenshot.
- Verify the selected tab with a state query; highlighted-versus-selected is a classic screenshot misread.

**control_a11y**
- Re-check occlusion after opening a dialog: the same button can be present and unreachable, and a hit test beats a bounding box.
- Never act on a control that is not fully inside the viewport; partial clipping predicts a missed click.
- Count with a row iterator over the DOM, not by looking: visual counting degrades as density rises.

**synthetic_blind**
- Never assume a primary action is live: re-read its disabled state before clicking, and expect a stale screenshot to be wrong.
- Re-check occlusion after opening a dialog: the same button can be present and unreachable, and a hit test beats a bounding box.
- Disambiguate by container and state, not by label text: duplicate labels are common and the first match is often the dead one.
- Never act on a control that is not fully inside the viewport; partial clipping predicts a missed click.
- Count with a row iterator over the DOM, not by looking: visual counting degrades as density rises.
- Read focus from the accessibility tree or activeElement, not from the focus ring in a screenshot.
- Verify the selected tab with a state query; highlighted-versus-selected is a classic screenshot misread.
