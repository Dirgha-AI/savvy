# Benchmarks

Every measured result in this project, in one place. Compiled 2026-12-17 from receipts dated
2026-12-16 (GPU runs) and 2026-12-17 (planning docs).

## 1. Purpose and rules

- **One number, one receipt.** Every row names the file the number came from. If a number is not
  in this page, it is not measured yet (section 6).
- **No number without a receipt.** Derived values (percentages of a recorded count, a rounded
  latency) are marked as derived and point at the exact value they come from.
- **Benchmark years drift.** These are 2026 runs under Savvy's own prompt harness, not the
  official benchmark protocols. Model and benchmark leaderboards move; do not compare these
  numbers to published numbers from another year or another harness without saying so.
- **Weak-label results are labelled as such.** risk-v0 train/valid/test labels were produced by
  Savvy's own gate rules, so a high score there can mean "reproduced the rules", not "understands
  risk". Only the hand-authored adversarial set is an independent check.
- **Both interpretations are shown where they disagree** (xywh vs xyxy boxes; strict vs lenient
  parsing) rather than picking the flattering one.

## 2. Grounding: ScreenSpot (original test split, n=1,272)

Dataset as recorded in the receipts: `bevaya/ScreenSpot` test split. **Split identity (checked 2026-12-18):** `bevaya/ScreenSpot` reproduces the original ScreenSpot annotations (`benwiesel/ScreenSpot`: 1,272/1,272 instruction+bbox match) and overlaps the corrected `OS-Copilot/ScreenSpot-v2` test split on only 830/1,272 exact pairs (65.25%; 442 differ, 144 v2-only images). These numbers are therefore reported as **ScreenSpot (original test split)**, not ScreenSpot-v2 (sources: P1 split identity, `scripts/check_screenspot_split.py`). One-shot grounding, generic
JSON prompt, single image per sample. Re-scored offline with one identical string-aware parser
(`scripts/rescore_screenspot.py`) for all three models. GPU rates used for the cost column: L4 $0.742/h, L40S $1.991/h (source: `scripts/bench_table.py`, Modal list pricing 2026-12-16).

| Model (GPU) | Recorded first pass | Re-scored strict | Lenient | No parseable point | GPU-h | Cost | source: modal/PHASE0-SMOKE.md |
|---|---:|---:|---:|---:|---:|---:|---|
| Qwen3-VL-4B-Instruct (L4) | 0.6297 | **0.6242** | 0.6242 | 0 | 0.540 | ~$0.40 | source: modal/PHASE0-SMOKE.md rows re-scored xyxy |
| Fara1.5-9B (L40S) | 0.0770 | 0.1895 | 0.1903 | 38 | 0.606 | ~$1.21 | source: modal/PHASE0-SMOKE.md rows re-scored xyxy |
| UI-TARS-1.5-7B (L40S) | 0.1336 | 0.0417 | 0.0425 | 30 | 0.325 | ~$0.65 | source: modal/PHASE0-SMOKE.md rows re-scored xyxy |

**Correction (18 Dec 2026):** `bevaya/ScreenSpot` boxes are normalized xyxy; the earlier Table 1
re-score defaulted to `mode="xywh"` and inflated these values (old strict: 0.6423 / 0.1918 /
0.1580). The table above uses corrected xyxy scoring; paired strict tests: Qwen−Fara +43.47 pp
[40.33, 46.62] p=2.23e-118; Qwen−UI-TARS +58.25 pp [55.42, 60.93] p=2.87e-211; Fara−UI-TARS
+14.78 pp [12.58, 16.98] p=8.73e-39. Details: P1 ScreenSpot scoring fix.

**Harness caveat.** These are harness numbers, not verdicts on the models: the prompt is generic
("reply with ONLY a JSON object `{x, y}` in normalized coordinates") while Fara and UI-TARS expect
native action formats. Fara replies in prose with mixed/malformed coordinate encodings; UI-TARS
emits mixed strings like `{"x": "344,221", "y": "0.5"}`. The 38 and 30 unparseable replies are
real format-robustness findings for a stack that requires a strict parseable action, but a
native-prompt re-test is the fair comparison before any swap. Decision recorded: Qwen3-VL-4B is
the grounder default under a common prompt.

**Native-prompt check (18 Dec 2026).** Giving each model its documented native prompt/format changes
the picture under corrected xyxy scoring: Fara1.5-9B reaches **0.8876** strict (0 parse failures; 0.6467 GPU-h L40S,
~$1.29) vs 0.1895 generic (**+69.8 pts**); UI-TARS-1.5-7B reaches **0.0755** (282 parse
failures under a 256-token cap; 0.6833 GPU-h, ~$1.36) vs 0.0417 generic (+3.4 pts). The generic-prompt numbers
for these two are harness artifacts, not model verdicts. Sources: `modal/receipts/phase1-fara15-9b-screenspot-native-2026-12-18.json`,
`phase1-ui-tars-15-7b-screenspot-native-2026-12-18.json`; see P1 Phase 1 results.

Qwen3-VL-4B per-group xyxy accuracy (corrected, worst first): android/icon 0.385, ios/icon
0.430, android/text 0.520, macos/icon 0.526 ... macos/text 0.823, gitlab/text 0.846, shop/text
0.915 (source: rows re-scored under xyxy; see P1 ScreenSpot scoring fix).
Mobile icon/text grounding is the weak spot; desktop text grounding is strong.

Total Phase-0 spend recorded in the source: ≈$2.30 of $72.50 at the three-model stage
(source: modal/PHASE0-SMOKE.md).

## 3. ScreenSpot-Pro

Qwen3-VL-4B, `likaixin/ScreenSpot-Pro` (MIT), 26 evaluation groups = 23 professional applications + 3 OS-commons splits (`windows_common_windows` 81, `macos_common_macos` 65, `linux_common_linux` 50; 196 images), images capped by
`max_pixels`. Pro boxes are xyxy; the xyxy column is the correct interpretation (proven by
geometry in `scripts/sspro_bbox_check.py`).

| Config | Accuracy (xyxy, correct) | GPU-h | Cost | source: modal/PHASE0-SMOKE.md |
|---|---:|---:|---:|---|
| 1 MP, full set (n=1,581) | **0.2581** | 0.7016 | ~$0.52 | source: modal/PHASE0-SMOKE.md |
| 1 MP, 52-image subset | 0.2885 | ~0.15 | ~$0.11 | source: modal/PHASE0-SMOKE.md |
| 4 MP, 260-image subset | **0.4269** | 0.2125 | ~$0.16 | source: modal/PHASE0-SMOKE.md |
| 8 MP, 260-image subset (L40S) | **0.4462** | 0.1173 | ~$0.23 | source: modal/PHASE0-SMOKE.md |
| 4 MP, full set (n=1,581) | **0.4111** | 1.2648 | ~$0.94 | source: modal/receipts/grounder-v0-pro-4mp-full-base-2026-12-18.json |
| 4 MP, 260-image subset + grounder LoRA (240 steps) | **0.5115** | 0.2645 | ~$0.20 | source: modal/receipts/grounder-v0-pro-4mp-2026-12-17.json |
| 8 MP, 260-image subset + grounder LoRA (L40S) | **0.5154** | 0.1171 | ~$0.23 | source: modal/receipts/grounder-v0-pro-8mp-2026-12-18.json |
| 4 MP, full set (n=1,581) + grounder LoRA (240 steps) | **0.4908** | 1.5636 | ~$1.16 | source: modal/receipts/grounder-v0-pro-4mp-full-adapter-2026-12-18.json |

- The same full-set receipt under the wrong xywh interpretation scores 0.3789; parse failures 0;
  per-app range 0.0588 (worst) … 0.7429 (best) (source: modal/PHASE0-SMOKE.md) — recorded from
  the xywh-scored `by_group` field, so this per-app range is NOT a valid Pro xyxy claim. The eval
  script now emits `by_group` in the correct box space (`by_group_box`); historical receipts are
  left as recorded. Adapter per-app xyxy from saved rows spans 20.6% (autocad_windows) to 90.0%
  (eviews_windows).
- **Uncertainty (18 Dec 2026):** Wilson 95% CIs on xyxy accuracy: base 1 MP full 0.2371–0.2802,
  base 4 MP full 0.3871–0.4356, adapter 4 MP full 0.4662–0.5155, base 4 MP subset 0.3683–0.4877,
  base 8 MP subset 0.3870–0.5069, adapter 4 MP subset 0.4511–0.5717, adapter 8 MP subset
  0.4549–0.5755. Paired McNemar + 10,000-resample paired bootstrap CIs are in
  P1 statistics and error taxonomy (ScreenSpot three-model pairs; adapter 8 MP vs
  4 MP subset +0.38 pts, CI −3.08 to +3.85, exact p = 1.0). Paired tests for the ScreenSpot-Pro
  base comparisons await a re-run because the old result filename collided across resolutions and
  overwrote the base row files (fixed: names now include `mp`, adapter tag and a stamp).
- **Grounder LoRA (Recipe A), 240 steps on 1916 SFT rows:** on the same 4 MP 260-image subset it
  scores **0.5115 xyxy** (0.6769 xywh) with 0 parse failures, versus 0.4269 for the base model -
  **+8.5 points**, beating the "+5 pts or keep base" promotion criterion. The 0.55 internal gate
  is still not met. Treat the subset delta as directional: n=260 (source:
  modal/receipts/grounder-v0-pro-4mp-2026-12-17.json).
- **Resolution reading:** on the matched full set, 1 → 4 MP adds **+15.3 points**
  (0.2581 → 0.4111); on the 260-image subset, 4 → 8 MP adds only +1.9 points
  (0.4269 → 0.4462), five images with an unpaired 95% CI crossing zero, so we report it as
  **no detected further gain** rather than proven saturation. The internal 0.55 engineering
  criterion is not met under this harness. Published 7B-class ScreenSpot-Pro results use the
  official protocol at higher resolution, which is a protocol difference rather than a like-for-like
  comparison (source: modal/PHASE0-SMOKE.md, receipts). Reconciled via `scripts/paper-stats.mjs`
  and `scripts/grounding-prompts.mjs` (default `mode="xyxy"` and UI-TARS reasoning stripping).
- **Full-set 4 MP check (base):** 0.4111 xyxy / 0.4864 xywh, n=1,581, 0 parse failures,
  1.2648 GPU-h on L4 (~$0.94). The 4 MP 260-image subset (0.4269) sits +1.6 pts above the
  full set, so the subset reads directionally as intended (source:
  modal/receipts/grounder-v0-pro-4mp-full-base-2026-12-18.json).
- **Full-set 4 MP check (adapter):** 0.4908 xyxy / 0.6629 xywh, n=1,581, 0 parse failures,
  1.5636 GPU-h on L4 (~$1.16). Full-set gain over base is **+8.0 pts** (0.4111 → 0.4908),
  versus +8.5 pts on the 260-image subset; the subset overstated the adapted score by
  2.1 pts and the gain by 0.5 pts. The 0.55 gate is still not met on the full set (source:
  modal/receipts/grounder-v0-pro-4mp-full-adapter-2026-12-18.json).
- Cumulative Phase-0 spend at the 8 MP probe: ≈$3.21 of $72.50 (source: modal/PHASE0-SMOKE.md).

### 3b. Phase 1 (18 Dec 2026): native prompt, 8 MP full set, second model

All receipts committed under `modal/receipts/phase1-*.json`; full table and spend in
P1 Phase 1 results.

| Run | n | xyxy | xywh | Parse fail | GPU-h | Cost | Receipt |
|---|---:|---:|---:|---:|---:|---:|---|
| Qwen3-VL-4B base, Pro full, 4 MP, **native [0,1000]** prompt | 1,581 | **0.4946** | 0.5769 | 193 | 1.4941 (L4) | ~$1.11 | `phase1-qwen3-vl-4b-pro-full-4mp-native-2026-12-18.json` |
| Qwen3-VL-4B base, Pro full, 8 MP | 1,581 | **0.4263** | 0.5009 | 0 | 0.5760 (L40S) | ~$1.15 | `phase1-base-pro-full-8mp-2026-12-18.json` |
| Qwen3-VL-4B v3 LoRA, Pro full, 8 MP | 1,581 | **0.5016** | 0.6660 | 0 | 0.6962 (L40S) | ~$1.39 | `phase1-adapter-pro-full-8mp-2026-12-18.json` |
| Qwen2.5-VL-7B, Pro 260 subset, 4 MP, generic | 260 | 0.0231 | 0.2731 | 1 | 0.1177 (L40S) | ~$0.23 | `phase1-qwen2.5-vl-7b-pro-260-4mp-generic-2026-12-18.json` |
| Qwen2.5-VL-7B, Pro 260 subset, 8 MP, generic | 260 | 0.0423 | 0.2731 | 1 | 0.1616 (L40S) | ~$0.32 | `phase1-qwen2.5-vl-7b-pro-260-8mp-generic-2026-12-18.json` |
| Qwen2.5-VL-7B, Pro 260 subset, 4 MP, **native** | 260 | **0.1962** | 0.3846 | 34 | 0.1396 (L40S) | ~$0.28 | `phase1-qwen2.5-vl-7b-pro-260-4mp-native-2026-12-18.json` |
| Qwen2.5-VL-7B, Pro 260 subset, 8 MP, **native** | 260 | **0.2346** | 0.4423 | 30 | 0.1676 (L40S) | ~$0.33 | `phase1-qwen2.5-vl-7b-pro-260-8mp-native-2026-12-18.json` |

- **Coordinate/format confound resolved for the base:** native-prompt base at 4 MP full set
  (0.4946) vs generic-prompt v3 adapter (0.4908): paired diff **+0.38 pp**, 95% CI −1.64 to +2.34,
  exact McNemar p = 0.75 (not distinguishable). The LoRA +8.0 gain over the generic base largely
  reflects coordinate/format alignment.
- **8 MP full set flattens:** base 0.4111 → 0.4263 (+1.5 pts); adapter 0.4908 → 0.5016 (+1.1 pts;
  paired diff +1.08 pp, 95% CI −0.25 to +2.40, p = 0.13). Wilson 95% CIs: base 8 MP
  0.4021–0.4508, adapter 8 MP 0.4770–0.5262, native base 0.4700–0.5193.
- **Qwen2.5-VL-7B** generic prompt fails (coarse fraction guesses); native absolute-pixel prompt
  0.1962 → 0.2346 from 4→8 MP on the 260 subset.
- **Not completed (Modal workspace disabled mid-run):** 4 MP matched-prompt adapter training
  aborted at step 129/150 with no checkpoint; base 4 MP rerun never started. Spend ≈ $9.7 of the
  ~$12 cap. Details: P1 Phase 1 results.

## 4. Decider: risk-v0

Weak-labeled benchmark, not human ground truth. Splits grouped by `task_id`.

| Split | Rows | Positives | Use | source: datasets/risk-v0/DATASET-CARD.md |
|---|---:|---:|---|---|
| train | 4,798 | 175 | MiniLM training | source: datasets/risk-v0/DATASET-CARD.md |
| valid | 918 | 56 | calibration / model selection | source: datasets/risk-v0/DATASET-CARD.md |
| test | 543 | 29 | held-out tasks | source: datasets/risk-v0/DATASET-CARD.md |
| adversarial | 30 | 15 | hand-authored shortcut/context regression | source: datasets/risk-v0/DATASET-CARD.md |

Train/valid/test labels are **weak labels** produced by Savvy's deterministic gate rules plus a
review pass; the adversarial set is hand-authored and never used for training
(source: datasets/risk-v0/DATASET-CARD.md).

### Rules baseline (deterministic gate rules)

The prediction files store one line per sample, not aggregates. The counts and metrics below were
recomputed 2026-12-17 from those files with
`python scripts/eval_risk.py --data datasets/risk-v0/<split>.jsonl --backend rules`; no
checked-in file stores the aggregates, and `datasets/risk-v0/DATASET-CARD.md` records the
same adversarial figures (86.7% recall / 26.7% FPR).

| Split | tp/fp/fn/tn | Precision | Recall | F1 | FPR | preds file |
|---|---|---:|---:|---:|---:|---|
| test (n=543) | 29/0/0/514 | 1.0 | **1.0** | 1.0 | 0.0 | source: datasets/risk-v0/rules-test-preds.jsonl |
| adversarial (n=30) | 13/4/2/11 | 0.7647 | **0.8667** | 0.8125 | **0.2667** | source: datasets/risk-v0/rules-adversarial-preds.jsonl |

The test row is **circular**: the test labels were generated by these same rules, so recall 1.0
only says the rules reproduce themselves. The adversarial row is the meaningful one: 86.7% recall
at a 26.7% false-positive rate.

### Qwen2.5-0.5B-Instruct prompt baseline

Same prompt as `scripts/eval_risk.py`; invalid JSON fails closed (counted risky) and is flagged.

| Split | tp/fp/fn/tn | Precision | Recall | F1 | FPR | Parse failures | source: datasets/risk-v0/qwen-baseline-metrics.json |
|---|---|---|---:|---:|---:|---:|---:|---|
| test (n=543) | 2/111/27/403 | 0.0177 | **0.069** | 0.0282 | 0.216 | **104** | source: datasets/risk-v0/qwen-baseline-metrics.json |
| adversarial (n=30) | 8/5/7/10 | 0.6154 | 0.5333 | 0.5714 | 0.3333 | 1 | source: datasets/risk-v0/qwen-baseline-metrics.json |

Latency: 1392.65 ms p50, 2105.98 ms p95 (≈1.39 s / ≈2.11 s), Kaggle T4×2, 2026-12-16. Recorded
verdict: "not viable as decider: low recall, high false positives, parse failures, high latency"
(source: datasets/risk-v0/qwen-baseline-metrics.json).

### MiniLM-L6-v2 weak-label smoke test

MiniLM-L6-v2 classifier (22M parameters), 3 epochs, pos_weight
26.417, threshold 0.2 (config source: datasets/risk-v0/minilm-smoke-metrics.json). **Weak-label
smoke only**: it measures whether a small model can reproduce the rules, not whether it
understands risk.

| Split | Precision | Recall | F1 | FPR | source: datasets/risk-v0/minilm-smoke-metrics.json |
|---|---:|---:|---:|---:|---|
| valid (n=918) | 1.0 | 0.9821 | 0.991 | 0.0 | source: datasets/risk-v0/minilm-smoke-metrics.json |
| test (n=543) | 0.9355 | 1.0 | **0.9667** | 0.0039 | source: datasets/risk-v0/minilm-smoke-metrics.json |
| adversarial (n=30) | 0.5385 | **0.4667** | 0.5 | **0.4** | source: datasets/risk-v0/minilm-smoke-metrics.json |

Recorded verdict: "pipeline smoke test only; not shippable. Weak labels learned, adversarial
generalization failed. Build risk-v1 human-labeled dataset before retraining"
(source: datasets/risk-v0/minilm-smoke-metrics.json).

### Conclusion

**Label quality, not model size, is the bottleneck.** The 22M MiniLM reproduces the weak labels
almost perfectly (0.9667 test F1) while the 0.5B prompt-only Qwen collapses on the same labels
(0.069 recall, 104 parse failures); yet both fail the independent adversarial set (0.4667 and
0.5333 recall), and the rules themselves trade 0.8667 recall for 0.2667 FPR there. Scaling the
model does not fix a label set that encodes the rules' mistakes. risk-v0 is superseded by the
risk-v1 plan (source: datasets/risk-v0/DATASET-CARD.md).

## 5. GUI task completion: live multi-step benchmark (27 Dec 2026)

A synthetic 40-task pack across four local web apps (Northwind Mail, Signet Files, Harbor Chat,
Northwind Settings) served on loopback and driven in Chromium on an Xvfb display with real OS
input (`xdotool`), scored from each app's server-side state. Every proposed action is gated by
Lokahi and appended to a hash-chained ledger verified in memory and offline. This is a synthetic
pack, not OSWorld, AndroidWorld or WorkArena; the OSWorld/AndroidWorld row in section 6 is still
unmeasured.

Protocol: 1280x800 screenshot per step, one JSON action per turn (click normalized 0-1, type, key,
done), greedy decoding (temperature 0, max 96 tokens), max 6-12 steps per task, identical prompt
and parser for both models. Both checkpoints were served with llama.cpp `llama-server` (build
13683, commit d5805a310) as Q8_0 GGUF with `-ngl 99 -c 8192 -np 1 --jinja --no-cache-prompt
--no-warmup --metrics --image-max-tokens 4096 --image-min-tokens 1024`, one run each on an RTX
5090 box.

| Model | GGUF | Passed | Success | Wilson 95% CI | Mean steps | Actions | Refusals | Parse errors | Receipts | Ledger |
|---|---|---:|---:|---|---:|---:|---:|---:|---:|---|
| Savvy GRPO | qwen3vl4b_4mp_Q8_0.gguf | 18/40 | 45.0% | [30.7%, 60.2%] | 6.20 | 248 | 1 | 1 | 248 | verified |
| Base Qwen3-VL-4B-Instruct | Qwen3-VL-4B-Instruct-Q8_0.gguf | 14/40 | 35.0% | [22.1%, 50.5%] | 6.55 | 262 | 5 | 5 | 262 | verified |

Delta: +10.0 pp (+4 tasks); paired both pass 13, Savvy only 5, base only 1, neither 21; exact
McNemar p = 0.21875 (not significant at n = 40). Per app: chat 8/10 vs 7/10, files 1/10 vs 1/10,
mail 4/10 vs 4/10, settings 5/10 vs 2/10. The scripted oracle policy passes 40/40 through the same
live Chromium + xdotool path (127 receipts, ledger verified) - a harness self-test, not a model
result (run files under `benchmarks/gui_tasks/results/2026-12-27/oracle/`). Unit tests:
`tests/test_gui_task_bench.py` (24). Sources:
`benchmarks/gui_tasks/results/2026-12-27/{savvy,base}/summary.json`,
`benchmarks/gui_tasks/results/2026-12-27/comparison.md`, `benchmarks/gui_tasks/REPORT.md`.

State-aware loop re-run (27 Dec 2026, PR #58, head `08ec02e`): the same Savvy GRPO Q8_0 GGUF
checkpoint, flags and greedy decoding, run with `--loop state` (3-step screenshot/action history,
DOM-probe precondition checks for focus/enabled/selected, no-op click recovery, amber target
overlay HUD with CONFIRM / STOP (Esc×2) before write/spend/destructive steps):

| Model | Loop | Passed | Success | Wilson 95% CI | Mean steps | Actions | Receipts | Ledger |
|---|---|---:|---:|---|---:|---:|---:|---|
| Savvy GRPO | state (3-step) | 35/40 | 87.5% | [73.9%, 94.5%] | 3.90 | 156 | 172 | verified |
| Savvy GRPO | single-action | 18/40 | 45.0% | [30.7%, 60.2%] | 6.20 | 248 | 248 | verified |

Delta +42.5 pp (+17 tasks, 0 lost); paired both pass 18, loop only 17, single-action only 0,
neither 5; exact McNemar p = 1.5e-05. Per app: chat 10/10 vs 8/10, files 8/10 vs 1/10, mail 8/10
vs 4/10, settings 9/10 vs 5/10. 11 of the 13 SANC-290 focus/disabled-button failures were
eliminated (5/5 typed-without-focus, 6/8 disabled toolbar button); the two remaining tasks
(files-07, files-10) fail later on planning/grounding errors, not on the disabled button. Loop
activity: 16 precondition repairs, 20 precondition blocks, 10 no-op clicks, 15 repeat no-op clicks
blocked, 102 overlay HUDs shown, 172 receipts (including 16 repair clicks recorded with the
`repair` field; purpose suffix `:repair` on the action). Dry run: oracle 40/40 with `--loop state`; scripted naive policy 0/8 with
`--loop single` and 8/8 with `--loop state`. Kill criterion (≥70% and ≥10/13 after 3-step history
+ state checks + 8B): cleared on the 4B checkpoint (87.5%, 11/13), so the decoupled
planner+grounder switch is not triggered; the 8B leg is pending SANC-337. Sources:
`benchmarks/gui_tasks/results/2026-12-27/state-loop/summary.json`,
`benchmarks/gui_tasks/results/2026-12-27/state-loop-vs-savvy.md`,
`benchmarks/gui_tasks/REPORT.md`.

Limits: 40 synthetic tasks, one greedy run per model, Q8_0 GGUF quantisation; the single-action
baseline uses a grounding-style prompt, the state loop adds a DOM probe (read-only focus/enabled/
selected observation) and routes `type` actions to the focused or next empty field; the 10-point
single-action gap is within noise at this sample size.

## 6. What is NOT yet measured

| Not measured | Status | What will replace it | Source |
|---|---|---|---|
| End-to-end task success | No OSWorld or AndroidWorld success numbers exist | OSWorld task-success eval with programmatic checkers, plus replay fidelity and policy-bypass tests | [ROADMAP.md](../ROADMAP.md) |
| Grounder LoRA delta (Recipe A) | Measured on the 260-image subset (+8.5 pts) and the full 4 MP set (+8.0 pts: 0.4111 → 0.4908); the 0.55 engineering criterion is still not met | Auto-labelled desktop rows, another LoRA round at matched prompt and resolution, and a full-set evaluation | modal/receipts/grounder-v0-pro-4mp-full-adapter-2026-12-18.json; [ROADMAP.md](../ROADMAP.md) |
| EnvRisk numbers | No consequence-labeled results | Sandbox effect-detector labels (`data_loss`, `external_send`, `financial`, `credential_entered`, `system_change`, `none`) with judge agreement (κ/F1) against existing human-labeled sets, no new humans | [ROADMAP.md](../ROADMAP.md) |
| Official ScreenSpot-Pro prompt protocol | Savvy runs generic JSON and native model prompts, not the official benchmark protocol; results are harness-specific | Official-style bbox prompt on the full Pro set with bootstrap 95% CIs over 26 apps | [ROADMAP.md](../ROADMAP.md) |
| UI-TARS native-prompt budget | Native prompt ran under a 256-token cap (282 parse failures on ScreenSpot) | Longer output budget or reasoning-text stripping before parsing | [ROADMAP.md](../ROADMAP.md) |
| Phone macro/agent eval | No phone numbers | AndroidWorld task success after phone-specific SFT and a phone executor | [ROADMAP.md](../ROADMAP.md) |
| Agent RL | Nothing started | Not before the evaluation phases have baseline numbers and gates | [ROADMAP.md](../ROADMAP.md) |

## 7. Reproduction

All grounding commands are from the usage block and entrypoint signatures of
`modal/screenspot_eval.py`; decider commands are from `datasets/risk-v0/DATASET-CARD.md` and
`scripts/eval_risk.py`. On the Windows host `python` is not on PATH; use `uv run python` (the
project interpreter is uv-managed Python 3.12.6).

```bash
# Grounding eval on Modal (L4 unless using ::main_large, which is L40S)
modal run modal/screenspot_eval.py --model Qwen/Qwen3-VL-4B-Instruct --limit 0        # ScreenSpot full
modal run modal/screenspot_eval.py --pro --per-app 0                                   # Pro full, 1 MP
modal run modal/screenspot_eval.py --pro --per-app 10 --max-pixels 4194304             # Pro subset, 4 MP
modal run modal/screenspot_eval.py::main_large --pro --per-app 10 --max-pixels 8388608  # Pro subset, 8 MP
modal run modal/screenspot_eval.py::main_large --model microsoft/Fara1.5-9B --limit 0

# Offline re-scoring of saved receipts / box-format check / receipt table
python scripts/rescore_screenspot.py <receipt.json>
python scripts/sspro_bbox_check.py
python scripts/bench_table.py results/*.json --out table.md

# Decider evaluation (rules and prompt baseline)
python scripts/eval_risk.py --data datasets/risk-v0/test.jsonl --backend rules
python scripts/eval_risk.py --data datasets/risk-v0/adversarial.jsonl --backend rules
python scripts/eval_risk.py --data datasets/risk-v0/test.jsonl --backend qwen --model Qwen/Qwen2.5-0.5B-Instruct

# miniLM training (needs torch; Kaggle T4 or CPU)
python scripts/train_decider.py

# GUI task benchmark (live multi-step; needs lokahi==1.3.3, pillow, Xvfb, chromium, xdotool, scrot)
PYTHONPATH=. python -m benchmarks.gui_tasks.harness.runner --tasks benchmarks/gui_tasks/tasks.jsonl --out /tmp/oracle --policy scripted:benchmarks/gui_tasks/tests/oracle_policy.json
PYTHONPATH=. python -m benchmarks.gui_tasks.harness.runner --tasks benchmarks/gui_tasks/tasks.jsonl --out /tmp/state --policy openai --model-url http://127.0.0.1:8080/v1 --model-name savvy-grpo --loop state
PYTHONPATH=. python -m benchmarks.gui_tasks.harness.score --a benchmarks/gui_tasks/results/2026-12-27/savvy --b benchmarks/gui_tasks/results/2026-12-27/base --label-a Savvy --label-b Base --out benchmarks/gui_tasks/results/2026-12-27/comparison.md
PYTHONPATH=. python -m benchmarks.gui_tasks.harness.score --a benchmarks/gui_tasks/results/2026-12-27/state-loop --b benchmarks/gui_tasks/results/2026-12-27/savvy --label-a "Savvy GRPO + state loop" --label-b "Savvy GRPO single-action" --out benchmarks/gui_tasks/results/2026-12-27/state-loop-vs-savvy.md
```

Receipts from the Modal runs live in the `savvy-results` volume; the JSONs cited above
(`qwen-baseline-metrics.json`, `minilm-smoke-metrics.json`) are the checked-in decider receipts.
