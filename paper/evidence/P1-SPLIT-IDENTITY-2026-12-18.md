# P1 Split Identity: `bevaya/ScreenSpot` vs `OS-Copilot/ScreenSpot-v2` (2026-12-18)

**Verdict: PARTIAL OVERLAP — NOT identical.** Do not label the existing `bevaya/ScreenSpot`
receipt (n=1,272) as ScreenSpot-v2.

## Datasets inspected (test splits only, pinned revisions)
- **bevaya/ScreenSpot** — https://huggingface.co/datasets/bevaya/ScreenSpot
  - revision `0be08781e2e188582f6131625ae1598d443b4d5d` (uploaded 2024-04-10)
  - config `default`, split `test`, 3 parquet shards; **n = 1,272** rows, 610 unique image filenames; fields: `file_name`, `instruction`, `bbox` (**normalized xyxy, 0..1**), `data_type`, `data_source`, `image` (read via HF datasets-server `/rows` API)
- **OS-Copilot/ScreenSpot-v2** — https://huggingface.co/datasets/OS-Copilot/ScreenSpot-v2
  - revision `5efbb1f1b5463a575f2eb7bc30fe29e49c15f93c`
  - `screenspot_desktop_v2.json` (334) + `screenspot_mobile_v2.json` (501) + `screenspot_web_v2.json` (437); **n = 1,272** rows, 730 unique image filenames
  - fields: `img_filename`, `instruction`, `bbox` (**pixel xywh**), `data_type`, `data_source`; images in `screenspotv2_image.zip`; coordinates reconciled: `bbox_v2_norm = (x/W, y/H, (x+w)/W, (y+h)/H)`.

## Hash / comparison method
- Key = `(normalize_instruction(text), round4(normalized_xyxy_bbox))`
  - instruction: NFKC + whitespace collapse + strip
  - bbox: both sides normalized xyxy 0..1, rounded to 4 decimals
  - hash = SHA-256 of canonical JSON `[instruction, bbox]`
- Multiset (Counter) comparison + ordered/ordered-set comparison of split order.

## Exact numbers
- n: bevaya **1,272** vs ScreenSpot-v2 **1,272**
- Multiset exact matches: **830 / 1,272 (65.25%)**
- Unmatched: **442** bevaya-only and **442** v2-only (34.75% each side); unique keys 1,272 vs 1,271
- Ordered positions identical: **56 / 1,272**; ordered_identical = **false**;
  ordered-set identical = **false**
- Filenames: 610 unique (bevaya) vs 730 unique (v2); **586 common**, 24 bevaya-only, 144 v2-only;
  ordered filenames identical = false (181 same positions)
- Image identity: image dimensions agree on **586/586** common filenames (0 mismatches);
  image bytes were **not** sha256-hashed (only headers read via Range).
- Same-filename pairs: instruction equal 840, bbox equal 1,112, both equal 831.
- First mismatches (position-aligned, same image):
  1. idx 0 `pc_ede36f9b…png`: bevaya `"close"` [0.9479,0.1444,0.9938,0.2074] vs v2
     `"close this window"` [0.9479,0.1444,0.9938,0.2074] (same box, reworded instruction)
  2. idx 2 `pc_2c6dc6ea…png`: bevaya `"play the solitaire collection"` vs v2
     `"view solitaire daily challenges"` (different box and target)
  3. idx 3 `pc_b072d03a…png`: bevaya `"open the gallery"` vs v2 `"open the Microsoft store"`
- Provenance corroboration: bevaya/ScreenSpot is byte-for-byte the **original ScreenSpot v1**
  annotations (matches `benwiesel/ScreenSpot` `ScreenSpot_combined.json`: 1,272/1,272
  instructions and 1,272/1,272 boxes, same 610 images). ScreenSpot-v2 is a later correction
  release (Nov 2024–Jan 2025) with reworded/reboxed samples and 144 added shop images.

## Recommended paper wording (2 sentences)
> Our primary evaluation uses the `bevaya/ScreenSpot` test split (n = 1,272), which reproduces
> the original ScreenSpot v1 (SeeClick) annotations and overlaps the canonical ScreenSpot-v2
> test split on only 830 of 1,272 exact (instruction, bounding-box) pairs.
> Accordingly we report these numbers as ScreenSpot-v1 (via `bevaya/ScreenSpot`) and do not
> claim ScreenSpot-v2 comparability; a ScreenSpot-v2 result requires re-running evaluation on
> `OS-Copilot/ScreenSpot-v2`.

## Caveats
- Image bytes were not hashed; identity evidence is filename + matching image dimensions
  (PNG/JPEG headers only) on the 586 shared filenames. The 144 v2-only images are absent from bevaya.
- `bevaya/ScreenSpot` is a re-packed mirror (normalized xyxy) of v1, not the original
  `OS-Copilot` repo or `HongxinLi/ScreenSpot_v2` dataset; do not conflate mirrors.
- Repro: `scripts/check_screenspot_split.py` (stdlib only; pinned revisions; `--cache-dir`
  holds fetched rows/dims JSON; `--output` writes the full summary JSON).
- Tests: `tests/test_check_screenspot_split.py` (13 offline unittest cases, all pass).
