# P1 Phase 0 - paired statistics and error taxonomy (2026-12-18)

> **Superseded section.** Section 1 below is a historical pre-correction snapshot from the first statistics pass: it used xywh on normalized ScreenSpot boxes and labelled the split `ScreenSpot-v2`. Do not use its numbers. The corrected ScreenSpot (original test split) xyxy values and paired tests are in `P1-SCREENSPOT-SCORING-FIX-2026-12-18.md` (strict 0.6242 / 0.1895 / 0.0417; paired +43.47 / +58.25 / +14.78 points). ScreenSpot-Pro sections below are unaffected.

Reproduce (historical): `python scripts/paper_stats.py` (stdlib only; seed 20261218, 10,000 paired bootstrap resamples). Full numbers: `p1-stats-2026-12-18.json`. Inputs: `savvy-results-dump/` (5 row files) + ScreenSpot-Pro annotations cached from `likaixin/ScreenSpot-Pro` (26 files, 1,581 rows). Every number below states its n and method; tests: `tests/test_paper_stats.py` (22 green).

## 1. ScreenSpot (original test split) - historical pre-correction xywh comparisons (superseded; n = 1,272)

Per-sample correctness was recomputed from the saved `raw` replies with `scripts/rescore_screenspot.py` (`candidates` -> `to_px(1920,1080)` -> `inside(..., mode="xywh")`; strict = first candidate, lenient = any candidate), exactly as Table 1. Per-model counts strict/lenient: **Qwen3-VL-4B 817/817 = 64.23%/64.23%**, **Fara1.5-9B 244/246 = 19.18%/19.34%**, **UI-TARS-1.5-7B 201/203 = 15.80%/15.96%** - all six round to the paper's Table 1 values; unparseable replies 0 / 38 / 30 match receipt `parse_failures`.

Saved row flags were **not** used: they disagree with the re-scored paper values (saved `ok_xywh` true: 801 / 98 / 170; `ok_xyxy`: 778 / 93 / 128; `lenient_ok`: 0 / 0 / 175 - lenient is false for every Qwen and Fara row, so it is clearly stale runner output). Receipt first-pass accuracies (0.6297 / 0.0770 / 0.1336) are also superseded by the documented re-score.

| Mode | Pair (A - B) | Diff pp (paired bootstrap 95% CI) | b (A only) | c (B only) | Exact McNemar p | chi2-cc p |
|---|---|---:|---:|---:|---:|---:|
| strict | Qwen - Fara | **+45.05** [+41.98, +48.19] | 628 | 55 | 3.60e-124 | 3.46e-106 |
| strict | Qwen - UI-TARS | **+48.43** [+45.13, +51.65] | 679 | 63 | 2.19e-131 | 7.23e-113 |
| strict | Fara - UI-TARS | **+3.38** [+0.94, +5.82] | 146 | 103 | 7.65e-03 | 7.78e-03 |
| lenient | Qwen - Fara | **+44.89** [+41.82, +48.03] | 627 | 56 | 4.04e-123 | 1.85e-105 |
| lenient | Qwen - UI-TARS | **+48.27** [+44.97, +51.49] | 678 | 64 | 2.33e-130 | 3.80e-112 |
| lenient | Fara - UI-TARS | **+3.38** [+0.86, +5.82] | 147 | 104 | 7.90e-03 | 8.03e-03 |

Method: exact two-sided McNemar p = 2*P(X <= min(b,c)) for X~Binomial(b+c, 0.5) (exact integer arithmetic); chi-square with continuity correction (|b-c|-1)^2/(b+c), p = erfc(sqrt(stat/2)); paired percentile bootstrap over per-sample differences in {-1,0,+1}, 10,000 resamples, fresh seeded `random.Random(20261218)` per comparison.

## 2. ScreenSpot-Pro accuracies - Wilson 95% CIs (xyxy, correct box space)

| Config | k / n | Accuracy | Wilson 95% CI | GPU-h / est. cost | Source |
|---|---:|---:|---|---:|---|
| base 1 MP, full | 408 / 1581 | 0.2581 | [0.2371, 0.2802] | 0.7016 / $0.52 | PHASE0-SMOKE.md (aggregate only) |
| base 4 MP, full | 650 / 1581 | 0.4111 | [0.3871, 0.4356] | 1.2648 / $0.94 | receipts/grounder-v0-pro-4mp-full-base-2026-12-18.json |
| adapter 4 MP, full | 776 / 1581 | 0.4908 | [0.4662, 0.5155] | 1.5636 / $1.16 | receipts/grounder-v0-pro-4mp-full-adapter-2026-12-18.json |
| base 4 MP, 260 subset | 111 / 260 | 0.4269 | [0.3683, 0.4877] | 0.2125 / $0.16 | PHASE0-SMOKE.md (aggregate only) |
| base 8 MP, 260 subset | 116 / 260 | 0.4462 | [0.3870, 0.5069] | 0.1173 / $0.23 | PHASE0-SMOKE.md (aggregate only) |
| adapter 4 MP, 260 subset | 133 / 260 | 0.5115 | [0.4511, 0.5717] | 0.2645 / $0.20 | receipts/grounder-v0-pro-4mp-2026-12-17.json |
| adapter 8 MP, 260 subset | 134 / 260 | 0.5154 | [0.4549, 0.5755] | 0.1171 / $0.23 | receipts/grounder-v0-pro-8mp-2026-12-18.json |

Method: Wilson score interval from k = round(accuracy * n) and n, z = 1.95996. All four surviving receipts were read and checked against n and accuracy; the three base configs have no surviving receipt file, only the PHASE0-SMOKE aggregate.

## 3. Adapter - base per-app deltas, full set 4 MP (receipt `by_group`)

**Discrepancy (important):** `modal/screenspot_eval.py` builds `by_group` from `ok_xywh`, but Pro boxes are xyxy (proven in `scripts/sspro_bbox_check.py`). So receipt `by_group` is in the **wrong box space**: weighted it gives base 48.64% -> adapter 66.29% (**+17.65 pp**), not the headline xyxy 41.11% -> 49.08% (**+7.97 pp**). Because the base@4MP full row file was overwritten, **per-app xyxy deltas are NOT computable**; the table below is the requested receipt-by_group delta (xywh) plus adapter per-app xyxy computed from the saved adapter rows (for context only, not a delta). Do not present the xywh delta column as Pro xyxy accuracy.

Receipt `by_group` summary (xywh, 26 apps, n = 1,581): **26 improved / 0 declined / 0 equal**; unweighted mean +18.49 pp, median +16.75 pp, range +3.75 to +37.80 pp; Pearson r(base, adapter) = 0.837, Spearman rho = 0.752; sign-test two-sided p = 2.98e-08. Adapter per-app xywh vs adapter per-app xyxy correlate at r = 0.862 across apps (ranking broadly similar, magnitudes inflated by xywh).

| App | n | Base xywh% | Adapter xywh% | Delta xywh pp | Adapter xyxy% |
|---|---:|---:|---:|---:|---:|
| powerpoint_windows | 82 | 39.0 | 76.8 | +37.8 | 68.3 |
| photoshop_windows | 51 | 29.4 | 62.8 | +33.3 | 47.1 |
| stata_windows | 49 | 30.6 | 63.3 | +32.6 | 49.0 |
| quartus_windows | 45 | 31.1 | 62.2 | +31.1 | 40.0 |
| illustrator_windows | 31 | 45.2 | 74.2 | +29.0 | 35.5 |
| davinci_macos | 44 | 38.6 | 63.6 | +25.0 | 47.7 |
| vmware_macos | 41 | 68.3 | 90.2 | +21.9 | 70.7 |
| inventor_windows | 70 | 41.4 | 62.9 | +21.4 | 50.0 |
| autocad_windows | 34 | 29.4 | 50.0 | +20.6 | 20.6 |
| pycharm_macos | 78 | 42.3 | 62.8 | +20.5 | 48.7 |
| blender_windows | 71 | 52.1 | 71.8 | +19.7 | 42.2 |
| excel_macos | 64 | 48.4 | 67.2 | +18.8 | 35.9 |
| unreal_engine_windows | 35 | 57.1 | 74.3 | +17.1 | 51.4 |
| vscode_macos | 55 | 50.9 | 67.3 | +16.4 | 50.9 |
| matlab_macos | 93 | 57.0 | 73.1 | +16.1 | 59.1 |
| linux_common_linux | 50 | 60.0 | 76.0 | +16.0 | 58.0 |
| solidworks_windows | 77 | 29.9 | 44.2 | +14.3 | 31.2 |
| eviews_windows | 50 | 84.0 | 98.0 | +14.0 | 90.0 |
| android_studio_macos | 80 | 48.8 | 62.5 | +13.8 | 35.0 |
| origin_windows | 62 | 21.0 | 32.3 | +11.3 | 27.4 |
| macos_common_macos | 65 | 60.0 | 70.8 | +10.8 | 46.1 |
| windows_common_windows | 81 | 45.7 | 55.6 | +9.9 | 42.0 |
| premiere_windows | 52 | 40.4 | 50.0 | +9.6 | 34.6 |
| fruitloops_windows | 57 | 45.6 | 54.4 | +8.8 | 31.6 |
| word_macos | 84 | 81.0 | 88.1 | +7.1 | 81.0 |
| vivado_windows | 80 | 68.8 | 72.5 | +3.8 | 60.0 |

## 4. Error taxonomy - adapter@4MP full-set rows (n = 1,581, xyxy)

Annotation mapping: all **1,581/1,581** rows matched on instruction + bbox + app in sorted-app-file order; 0 rows lack a point; saved `ok_xyxy` agrees with point-in-bbox recomputation on all rows (776 correct = 0.4908 = receipt). `ui_type` has exactly two values: text 977, icon 604. Target area = bbox w*h in original screenshot pixels (img sizes vary, e.g. 2560x1440 x514, 3840x2160 x270); relative area = area/(W*H).

**Target area (px^2):**

| Target area | n | correct | accuracy |
|---|---:|---:|---:|
| <1,000 | 539 | 135 | 25.05% |
| 1k-5k | 764 | 445 | 58.25% |
| 5k-25k | 257 | 183 | 71.21% |
| 25k-100k | 18 | 11 | 61.11% |
| >=100k | 3 | 2 | 66.67% |

Relative-area buckets agree: <0.05% of image 329/929 = 35.41%; 0.05-0.2% 405/597 = 67.84%; >=0.2% 42/55 = 76.36%. Targets are tiny: median 1,936 px^2 (~44x44 px), 82.4% <5,000 px^2 and 34.1% <1,000 px^2; the 25k+ cells are small (n = 21 total).

**ui_type:** text **603/977 = 61.72%** (Wilson 95% [58.63, 64.72]) vs icon **173/604 = 28.64%** ([25.18, 32.37]); gap **+33.08 pp**. Size and type are confounded (71.0% of icons vs 11.3% of text are <1,000 px^2), but text still beats icon within size bins (<1,000 px^2: 30.0% vs 23.8%; 1k-5k: 63.7% vs 37.2%).

**Failures (n = 805) - distance from predicted point to bbox (px; dx,dy gaps to nearest edge, 0 = inside/on edge):** distance buckets: 0 inside/on edge = 0; <=5 px = 32 (4.0% of failures / 2.0% of all rows); 6-15 px = 62 (7.7% / 3.9%); 16-50 px = 157 (19.5% / 9.9%); >50 px = 554 (68.8% / 35.0%). **Near-miss (<=15 px) = 94/805 = 11.68% of failures = 5.95% of all 1,581 rows.** Median miss = 164.76 px (IQR 35.20-691.26; p10 12.22; p90 1,701.05; mean 508.64; max 4,909.27). Misses are mostly single-axis (dx-only 204, dy-only 189, both 412; median nonzero dx 166.84 px, dy 72.00 px). Text failures are nearer (59/374 = 15.8% within 15 px, median 86.70 px) than icon failures (35/431 = 8.1%, median 296.53 px). If every <=15 px miss were recovered, accuracy would be 870/1,581 = 55.03% (illustrative ceiling, just above the 0.55 gate). Accuracy by distance does not apply to successes: successes are inside the box (distance 0) by definition.

## 5. What could NOT be computed (overwritten row files) + minimal re-run

The dump keeps only the latest file per `(model, kind, n)`: adapter@4MP full (n=1,581) and adapter@8MP subset (n=260, receipt verified) survive; **base 1MP full, base 4MP full, base 4MP subset, base 8MP subset and adapter 4MP subset row files were overwritten**. `modal/screenspot_eval.py::_result_name` now embeds max_pixels/adapter/stamp, so re-runs will not collide.

- **Not computable:** paired base-vs-adapter full-set McNemar/CI for the +7.97 pp headline; per-app xyxy deltas; base error taxonomy; paired base 1MP-vs-4MP; paired base 4MP-vs-8MP subset; paired base-vs-adapter on the 260 subset.
- **Partially recovered (labelled, not a new run):** filtering saved adapter@4MP full rows to the first 10 rows/app reproduces the adapter@4MP subset receipt exactly (133/260 = 0.5115) and aligns 260/260 with the saved adapter@8MP subset rows. Paired adapter 8MP - 4MP on n=260: 134 vs 133, **+0.38 pp, 95% CI [-3.08, +3.85]**, b=10, c=11, exact p=1.0 - no resolution gain (saturated).
- **Minimal re-run list** (receipt GPU-hours x Modal list rates L4 $0.742/h, L40S $1.991/h): base@4MP full 1.2648 GPU-h $0.94; base@1MP full 0.7016 GPU-h $0.52; base@4MP subset 0.2125 GPU-h $0.16; base@8MP subset 0.1173 GPU-h L40S $0.23. **Required total 2.2962 GPU-h ~$1.85.** Optional verification of adapter@4MP subset: 0.2645 GPU-h $0.20 (total ~$2.05). Base@4MP full row file is the highest-value single re-run (unlocks paired full-set test, per-app xyxy deltas, base taxonomy).

## Ready-to-paste paper wording

- **ScreenSpot-v2:** "On the full ScreenSpot test split (n = 1,272), Qwen3-VL-4B-Instruct outperforms Fara1.5-9B and UI-TARS-1.5-7B under a common JSON prompt (strict re-scored accuracy 64.23% vs 19.18% and 15.80%; paired McNemar exact p < 1e-100 for both; paired-bootstrap 95% CIs for the differences +45.05 [+41.98, +48.19] and +48.43 [+45.13, +51.65] pp). Fara1.5-9B edges UI-TARS-1.5-7B by 3.38 pp (95% CI +0.94 to +5.82; exact p = 0.0077), while 38 and 30 replies respectively were unparseable."
- **ScreenSpot-Pro, full set 4 MP:** "On ScreenSpot-Pro (n = 1,581, xyxy boxes), the 4 MP grounder adapter raises accuracy from 41.11% (Wilson 95% CI 38.71-43.56) to 49.08% (46.62-51.55), a +7.97 pp gain; a paired test of this full-set gain awaits re-running the overwritten base row file (~$0.94)." (If only receipts are cited, say +8.0 pts from rounded receipt values.)
- **Error taxonomy:** "At 4 MP the adapted grounder succeeds on 61.72% of text targets (603/977) versus 28.64% of icons (173/604), and on 71.21% of targets sized 5k-25k px^2 versus 25.05% below 1,000 px^2 (539 targets). Of its 805 failures, 94 (11.68%) land within 15 px of the correct box (median miss 164.8 px), a near-miss pool equal to 5.95 pp that would lift accuracy to 55.03%."
