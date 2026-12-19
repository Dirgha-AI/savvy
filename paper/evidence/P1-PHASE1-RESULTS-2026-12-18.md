# Savvy P1 Phase 1 results (2026-12-18) — receipts and spend

**Status:** batch executed under the ~$12 cap; compute stopped when Modal returned
`ConflictError: workspace ac-BYmf9tv12Tm2xuPVZMWp3S is disabled` during the matched 4 MP training
(step 129/150) and the base 4 MP rerun (before any GPU work). Completed runs are receipted below;
the incomplete items are reported honestly, not claimed.

## Completed runs (all receipts in `modal/receipts/`)

| # | Run | Prompt | n | xyxy | xywh | Parse fail | GPU-h | Cost | Receipt |
|---|---|---|---:|---:|---:|---:|---:|---:|---|
| 1 | Qwen2.5-VL-7B Pro, 4 MP subset | generic JSON 0-1 | 260 | 0.0231 | 0.2731 | 1 | 0.1177 (L40S) | $0.23 | `phase1-qwen2.5-vl-7b-pro-260-4mp-generic-2026-12-18.json` |
| 2 | Qwen2.5-VL-7B Pro, 8 MP subset | generic JSON 0-1 | 260 | 0.0423 | 0.2731 | 1 | 0.1616 (L40S) | $0.32 | `phase1-qwen2.5-vl-7b-pro-260-8mp-generic-2026-12-18.json` |
| 3 | Qwen2.5-VL-7B Pro, 4 MP subset | native abs-pixel point_2d | 260 | 0.1962 | 0.3846 | 34 | 0.1396 (L40S) | $0.28 | `phase1-qwen2.5-vl-7b-pro-260-4mp-native-2026-12-18.json` |
| 4 | Qwen2.5-VL-7B Pro, 8 MP subset | native abs-pixel point_2d | 260 | 0.2346 | 0.4423 | 30 | 0.1676 (L40S) | $0.33 | `phase1-qwen2.5-vl-7b-pro-260-8mp-native-2026-12-18.json` |
| 5 | Qwen3-VL-4B base Pro full, 8 MP | generic JSON 0-1 | 1,581 | 0.4263 | 0.5009 | 0 | 0.5760 (L40S) | $1.15 | `phase1-base-pro-full-8mp-2026-12-18.json` |
| 6 | Qwen3-VL-4B v3 adapter Pro full, 8 MP | generic JSON 0-1 | 1,581 | 0.5016 | 0.6660 | 0 | 0.6962 (L40S) | $1.39 | `phase1-adapter-pro-full-8mp-2026-12-18.json` |
| 7 | Fara1.5-9B ScreenSpot (original split) | native tool_call left_click | 1,272 | 0.8876 | 0.9127 | 0 | 0.6467 (L40S) | $1.29 | `phase1-fara15-9b-screenspot-native-2026-12-18.json` |
| 8 | UI-TARS-1.5-7B ScreenSpot (original split) | native COMPUTER_USE click | 1,272 | 0.0755 | 0.2484 | 282 | 0.6833 (L40S) | $1.36 | `phase1-ui-tars-15-7b-screenspot-native-2026-12-18.json` |
| 9 | Qwen3-VL-4B base Pro full, 4 MP | native [0,1000] point JSON | 1,581 | 0.4946 | 0.5769 | 193 | 1.4941 (L4) | $1.11 | `phase1-qwen3-vl-4b-pro-full-4mp-native-2026-12-18.json` |

Completed-run spend: **$7.46** (L40S at $1.991/GPU-h, L4 at $0.742/GPU-h; derived from recorded
GPU-hours, not a metered bill). Plus the aborted 4 MP training (~1.11 L40S GPU-h ≈ $2.21) and a
small CPU prepare container (~1,190 images at 4 MP) → **≈ $9.7 total of the ~$12 cap**.

## Key findings (with exact stats)

1. **Prompt protocol dominates (corrected xyxy scoring; see `P1-SCREENSPOT-SCORING-FIX-2026-12-18.md`).** Fara1.5-9B on ScreenSpot: generic JSON 0.1895 (38 parse failures)
   → native 0.8876 (0 parse failures; corrected xyxy): **+69.8 points**. UI-TARS: generic 0.0417 (30
   failures) → native 0.0755 (282 parse failures — 256-token cap truncates long Thought/action
   outputs; treat as a lower bound). Qwen3-VL on ScreenSpot-Pro full set 4 MP: generic 0.4111 →
   native 0.4946 (**+8.35 pts**, 193 parse failures).
2. **The LoRA gain is largely coordinate/format alignment.** Native-prompt base Qwen3-VL
   (0.4946 full set 4 MP) vs generic-prompt v3 adapter (0.4908): paired difference **+0.38 pp**
   (95% CI −1.64 to +2.34; b=130, c=124; exact McNemar p = 0.75) — statistically indistinguishable.
   The adapter's +8.0 pts over the generic-prompt base therefore mostly reproduces what a native
   prompt gives the base model for free.
3. **8 MP full set confirms flattening.** Base 0.4111 → 0.4263 (+1.5 pts); adapter 0.4908 → 0.5016
   (+1.1 pts). Paired adapter 8 MP − 4 MP (n=1,581): **+1.08 pp**, 95% CI −0.25 to +2.40, b=64,
   c=47, exact p = 0.13 (not resolved). Wilson 95% CIs: base 8 MP 0.4021–0.4508; adapter 8 MP
   0.4770–0.5262; native base 4 MP 0.4700–0.5193.
4. **Second model family (Qwen2.5-VL-7B-Instruct).** Generic JSON prompt fails (coarse rounded
   guesses): 0.0231 xyxy at 4 MP, 0.0423 at 8 MP. Native absolute-pixel prompt: 0.1962 at 4 MP →
   0.2346 at 8 MP (+3.8 pts; 34 and 30 parse failures; subset n=260). Direction replicates, absolute
   level far below Qwen3-VL-4B under our harness.
5. **8 MP native Qwen3-VL full set was not run** (Modal blocked); second-model curve only on subset.

## Incomplete / blocked

- **4 MP matched-prompt adapter (item 3).** 4 MP data prepared: 1,190 rows (1,000 AMEX-8k + 190
  Grounding-Anything-GUI; `/data/savvy-sft-4mp`, images up to 4 MP, 35-min budget); matched JSON
  dataset built (`train-matched.jsonl`, 1,190 converted). Training launched with ms-swift v4.6.1,
  `--max_pixels 4194304`, `--max_length 5120`, 150 steps total; reached step 129/150 (86%) in 66.7
  min when Modal disabled the workspace (`ConflictError: workspace ac-... is disabled`). Because
  `--save_steps 1000` exceeded the step count, no checkpoint was saved — **no adapter artifact**;
  evaluation not run. Cost incurred ≈ $2.21. Unblock: restore the Modal workspace and rerun with
  `--save_steps 50`; expected remaining cost ≈ $1.0.
- **Base 4 MP full rerun for paired adaptation test** never started (same Modal error). Required
  ≈ $0.94 (1.26 L40S/L4 GPU-h) to enable paired base-vs-adapter full-set McNemar/bootstrap.
- **UI-TARS native** needs a longer generation cap (or Thought stripping) for a fair full parse;
  current 282/1,272 parse failures.

## Reproduce

```
modal run modal/screenspot_eval.py::main_large --model Qwen/Qwen2.5-VL-7B-Instruct --pro --per-app 10 --max-pixels 4194304
modal run modal/screenspot_eval.py::main_large --prompt-mode native --model Qwen/Qwen2.5-VL-7B-Instruct --pro --per-app 10 --max-pixels 4194304
modal run modal/screenspot_eval.py::main_large --model Qwen/Qwen3-VL-4B-Instruct --pro --per-app 0 --max-pixels 8388608
modal run modal/screenspot_eval.py::main_large --pro --per-app 0 --max-pixels 8388608 --adapter /models/grounder-v0/v3-20261217-104335/checkpoint-240
modal run modal/screenspot_eval.py::main_large --prompt-mode native --model microsoft/Fara1.5-9B --limit 0
modal run modal/screenspot_eval.py::main_large --prompt-mode native --model ByteDance-Seed/UI-TARS-1.5-7B --limit 0
modal run modal/screenspot_eval.py::main --prompt-mode native --model Qwen/Qwen3-VL-4B-Instruct --pro --per-app 0 --max-pixels 4194304
```
