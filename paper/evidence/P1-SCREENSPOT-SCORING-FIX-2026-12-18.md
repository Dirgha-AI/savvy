# Correction: ScreenSpot (original split) box convention and re-scored numbers (2026-12-18)

**Caught by Gemini's final audit** (Part 2, Finding #1) after our Phase 1 integration.

## What was wrong

`bevaya/ScreenSpot` stores boxes as **normalized xyxy** (0-1 corners; verified in
`P1-SPLIT-IDENTITY-2026-12-18.md`). However `scripts/rescore_screenspot.py` defaults to
`inside(..., mode="xywh")`, and our Table 1 "strict/lenient" columns were produced with that default.
With normalized corners `[x1,y1,x2,y2]`, the xywh branch interprets the box as `x1..x1+x2`,
`y1..y1+y2`, inflating the acceptance region — the same convention error the paper documents for
ScreenSpot-Pro. The native-prompt runs in Phase 1 also used `accuracy_xywh` as the headline
"strict" column for ScreenSpot.

## Corrected numbers (re-scored from saved rows, `mode="xyxy"`, same candidates/to_px(1920,1080))

| Config | Old (xywh-inflated) strict / lenient | **Corrected xyxy strict / lenient** | Parse fails |
|---|---|---|---:|
| Qwen3-VL-4B-Instruct, generic | 0.6423 / 0.6423 | **0.6242 / 0.6242** | 0 |
| Fara1.5-9B, generic | 0.1918 / 0.1934 | **0.1895 / 0.1903** | 38 |
| UI-TARS-1.5-7B, generic | 0.1580 / 0.1596 | **0.0417 / 0.0425** | 30 |
| Fara1.5-9B, native prompt | 0.9127 / 0.9127 | **0.8876** (receipt `accuracy_xyxy`) | 0 |
| UI-TARS-1.5-7B, native prompt | 0.2484 / 0.2484 | **0.0755** (receipt `accuracy_xyxy`) | 282 |

Paired tests (strict xyxy, n = 1,272, exact McNemar + 10,000-resample paired bootstrap, seed 20261218):
- Qwen − Fara: **+43.47 pp**, 95% CI +40.33 to +46.62, b=609, c=56, exact p = 2.23e-118
- Qwen − UI-TARS: **+58.25 pp**, 95% CI +55.42 to +60.93, b=748, c=7, exact p = 2.87e-211
- Fara − UI-TARS: **+14.78 pp**, 95% CI +12.58 to +16.98, b=212, c=24, exact p = 8.73e-39

Per-group xyxy (Qwen3-VL-4B, worst first): android/icon 0.385, ios/icon 0.430, android/text 0.520,
macos/icon 0.526 … macos/text 0.823, gitlab/text 0.846, shop/text 0.915.

## Effect on claims

- Fara native gain: **+69.8 points** (0.1895 → 0.8876), still a dramatic prompt-protocol swing.
- UI-TARS native gain: **+3.4 points** (0.0417 → 0.0755), parse-limited — no longer the "+9.0" claim.
- Qwen3-VL ScreenSpot generic: 0.6242 (was 0.6423). ScreenSpot-Pro numbers are unaffected (they
  were already scored in xyxy; `box_mode` for Pro was already xyxy).
- The document ranking and every qualitative conclusion are unchanged.

## Code fix

`modal/screenspot_eval.py`: `box_mode` is now always `"xyxy"` for both benchmarks (ScreenSpot boxes
are normalized xyxy; Pro boxes are pixel xyxy), so future receipts' `accuracy_lenient`,
`by_group` and `by_group_box` use the correct convention. `scripts/rescore_screenspot.py` default
remains `mode="xywh"` for reproducing the old receipts; pass `mode="xyxy"` for ScreenSpot.

## Files updated

- `savvy/paper/savvy-paper.md`, `savvy/paper/main.tex` (Table 1, §2.x/§3.3/§4.1/§4.3/§5.3/§7/§9, abstract, contributions)
- `savvy/docs/BENCHMARKS.md` (§2 ScreenSpot table + native paragraph + per-group)
- `P1-PHASE1-RESULTS-2026-12-18.md` note (Fara/UI-TARS native xyxy values already in receipts)
- Rebuilt `savvy/paper/savvy-paper.pdf` / `.html`
