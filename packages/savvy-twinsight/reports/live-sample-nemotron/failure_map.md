# TwinSight failure map — live-nemotron

- pairs: **40** across 8 properties
- images: 80 rendered at 1280x720, zero network requests per page
- providers: pinned, `allow_fallbacks: false`, serving provider recorded per call
- models: `live_nemotron_3_5_super_vl`

## Headline

| Model | Base acc | Twin acc | Grounded (pair) | Prior-guess | Blind-fail | n |
|---|---|---|---|---|---|---|
| live_nemotron_3_5_super_vl | 95% (83%–99%) | 98% (87%–100%) | 92% (80%–97%) | 2% | 0% | 40 |

`Grounded` means both screenshots in a pair were answered correctly. A model that answers from habit scores on `Base acc` and collapses on `Twin acc`; the gap between them is the state blindness this benchmark measures.

## live_nemotron_3_5_super_vl: unpaired ablation

A single-frame evaluator sees one screenshot per call — which is the base variant — so this is an exact re-scoring of the same predictions, not a simulated weaker model.

| Property | Unpaired (one frame) | Paired (grounded) | Delta |
|---|---|---|---|
| affordance_state | 100% | 80% | -20pp |
| modal_occlusion | 100% | 100% | +0pp |
| duplicate_label | 100% | 100% | +0pp |
| scroll_dependence | 100% | 100% | +0pp |
| density_counting | 80% | 80% | +0pp |
| focus_state | 100% | 100% | +0pp |
| selection_state | 100% | 100% | +0pp |
| label_swap | 80% | 80% | +0pp |

Overall: single-frame scoring reads **95%** against **92%** when both frames are required — it overstates accuracy by **2pp**. That gap is what the twin design buys; a single-frame benchmark reports the left-hand column.

## live_nemotron_3_5_super_vl: per property

| Property | Pair acc | Base | Twin | McNemar p | n |
|---|---|---|---|---|---|
| affordance_state | 80% (38%–96%) | 100% | 80% | 1.000 | 5 |
| density_counting | 80% (38%–96%) | 80% | 100% | 1.000 | 5 |
| label_swap | 80% (38%–96%) | 80% | 100% | 1.000 | 5 |
| modal_occlusion | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |
| duplicate_label | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |
| scroll_dependence | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |
| focus_state | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |
| selection_state | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |

Signal detection on binary items: d′ = **3.695**, criterion c = **-0.014** (hit 97%, false alarm 3%). Low d′ means the model cannot see the difference; large |c| means it is answering from the prior.

## Guardrails (emitted only where the interval supports it)

**live_nemotron_3_5_super_vl**
- No property fell below 80% pair accuracy at this sample size; guardrail text is withheld rather than asserted.
