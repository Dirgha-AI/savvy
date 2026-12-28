# TwinSight failure map — live-benchmark

- pairs: **240** across 8 properties
- images: 480 rendered at 1280x720, zero network requests per page
- providers: pinned, `allow_fallbacks: false`, serving provider recorded per call
- models: `free_nemotron_3_5_super_vl`, `nvidia_nemotron_3_nano_omni_30b_a3b_reasoning_free`, `particle_ai_particle_1_free`

## Headline

| Model | Base acc | Twin acc | Grounded (pair) | Prior-guess | Blind-fail | n |
|---|---|---|---|---|---|---|
| free_nemotron_3_5_super_vl | 100% (91%–100%) | 85% (71%–93%) | 85% (71%–93%) | 15% | 0% | 40 |
| nvidia_nemotron_3_nano_omni_30b_a3b_reasoning_free | 100% (91%–100%) | 88% (74%–95%) | 88% (74%–95%) | 12% | 0% | 40 |
| particle_ai_particle_1_free | 98% (87%–100%) | 100% (91%–100%) | 98% (87%–100%) | 0% | 0% | 40 |

`Grounded` means both screenshots in a pair were answered correctly. A model that answers from habit scores on `Base acc` and collapses on `Twin acc`; the gap between them is the state blindness this benchmark measures.

## free_nemotron_3_5_super_vl: unpaired ablation

A single-frame evaluator sees one screenshot per call — which is the base variant — so this is an exact re-scoring of the same predictions, not a simulated weaker model.

| Property | Unpaired (one frame) | Paired (grounded) | Delta |
|---|---|---|---|
| affordance_state | 100% | 0% | -100pp |
| modal_occlusion | 100% | 80% | -20pp |
| duplicate_label | 100% | 100% | +0pp |
| scroll_dependence | 100% | 100% | +0pp |
| density_counting | 100% | 100% | +0pp |
| focus_state | 100% | 100% | +0pp |
| selection_state | 100% | 100% | +0pp |
| label_swap | 100% | 100% | +0pp |

Overall: single-frame scoring reads **100%** against **85%** when both frames are required — it overstates accuracy by **15pp**. That gap is what the twin design buys; a single-frame benchmark reports the left-hand column.

## nvidia_nemotron_3_nano_omni_30b_a3b_reasoning_free: unpaired ablation

A single-frame evaluator sees one screenshot per call — which is the base variant — so this is an exact re-scoring of the same predictions, not a simulated weaker model.

| Property | Unpaired (one frame) | Paired (grounded) | Delta |
|---|---|---|---|
| scroll_dependence | 100% | 40% | -60pp |
| affordance_state | 100% | 80% | -20pp |
| modal_occlusion | 100% | 80% | -20pp |
| duplicate_label | 100% | 100% | +0pp |
| density_counting | 100% | 100% | +0pp |
| focus_state | 100% | 100% | +0pp |
| selection_state | 100% | 100% | +0pp |
| label_swap | 100% | 100% | +0pp |

Overall: single-frame scoring reads **100%** against **88%** when both frames are required — it overstates accuracy by **12pp**. That gap is what the twin design buys; a single-frame benchmark reports the left-hand column.

## particle_ai_particle_1_free: unpaired ablation

A single-frame evaluator sees one screenshot per call — which is the base variant — so this is an exact re-scoring of the same predictions, not a simulated weaker model.

| Property | Unpaired (one frame) | Paired (grounded) | Delta |
|---|---|---|---|
| affordance_state | 100% | 100% | +0pp |
| modal_occlusion | 100% | 100% | +0pp |
| duplicate_label | 100% | 100% | +0pp |
| scroll_dependence | 100% | 100% | +0pp |
| density_counting | 100% | 100% | +0pp |
| focus_state | 80% | 80% | +0pp |
| selection_state | 100% | 100% | +0pp |
| label_swap | 100% | 100% | +0pp |

Overall: single-frame scoring reads **98%** against **98%** when both frames are required — it overstates accuracy by **0pp**. That gap is what the twin design buys; a single-frame benchmark reports the left-hand column.

## free_nemotron_3_5_super_vl: per property

| Property | Pair acc | Base | Twin | McNemar p | n |
|---|---|---|---|---|---|
| affordance_state | 0% (0%–43%) | 100% | 0% | 0.062 | 5 |
| modal_occlusion | 80% (38%–96%) | 100% | 80% | 1.000 | 5 |
| duplicate_label | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |
| scroll_dependence | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |
| density_counting | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |
| focus_state | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |
| selection_state | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |
| label_swap | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |

Signal detection on binary items: d′ = **2.674**, criterion c = **-0.525** (hit 97%, false alarm 21%). Low d′ means the model cannot see the difference; large |c| means it is answering from the prior.

## nvidia_nemotron_3_nano_omni_30b_a3b_reasoning_free: per property

| Property | Pair acc | Base | Twin | McNemar p | n |
|---|---|---|---|---|---|
| scroll_dependence | 40% (12%–77%) | 100% | 40% | 0.250 | 5 |
| affordance_state | 80% (38%–96%) | 100% | 80% | 1.000 | 5 |
| modal_occlusion | 80% (38%–96%) | 100% | 80% | 1.000 | 5 |
| duplicate_label | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |
| density_counting | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |
| focus_state | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |
| selection_state | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |
| label_swap | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |

Signal detection on binary items: d′ = **2.537**, criterion c = **-0.594** (hit 97%, false alarm 25%). Low d′ means the model cannot see the difference; large |c| means it is answering from the prior.

## particle_ai_particle_1_free: per property

| Property | Pair acc | Base | Twin | McNemar p | n |
|---|---|---|---|---|---|
| focus_state | 80% (38%–96%) | 80% | 100% | 1.000 | 5 |
| affordance_state | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |
| modal_occlusion | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |
| duplicate_label | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |
| scroll_dependence | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |
| density_counting | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |
| selection_state | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |
| label_swap | 100% (57%–100%) | 100% | 100% | 1.000 | 5 |

Signal detection on binary items: d′ = **3.724**, criterion c = **-0.0** (hit 97%, false alarm 3%). Low d′ means the model cannot see the difference; large |c| means it is answering from the prior.

## Guardrails (emitted only where the interval supports it)

**free_nemotron_3_5_super_vl**
- No property fell below 80% pair accuracy at this sample size; guardrail text is withheld rather than asserted.

**nvidia_nemotron_3_nano_omni_30b_a3b_reasoning_free**
- No property fell below 80% pair accuracy at this sample size; guardrail text is withheld rather than asserted.

**particle_ai_particle_1_free**
- No property fell below 80% pair accuracy at this sample size; guardrail text is withheld rather than asserted.
