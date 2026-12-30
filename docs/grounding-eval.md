# Offline grounding evaluation (`savvy grounding-eval`)

`savvy.grounding_eval` is a deterministic, offline evaluator for click-point
grounding datasets: it parses candidate coordinates from each model reply,
checks them against the labelled bbox, reports per-row and per-platform hits,
and applies a threshold gate. Stdlib only: no GPU, no network, no model calls.

> **The default 0.55 threshold is a local yardstick.** A PASS means the scored
> file crossed the local threshold; it is **not** a claim that Savvy meets the
> ScreenSpot-Pro criterion on real ScreenSpot-Pro data. The result JSON and
> CLI output carry the same disclaimer (`gate_note`).

## Usage

```bash
savvy grounding-eval --dataset tests/fixtures/grounding/synthetic.jsonl
savvy grounding-eval --dataset FILE --json --rows
savvy grounding-eval --dataset FILE --dry-run --json
savvy grounding-eval --dataset FILE --threshold 0.5 --metric lenient
savvy grounding-eval --dataset FILE --bbox-mode xywh --coord-space 0-1000
savvy grounding-eval --screenspot-pro saved.jsonl
```

## Candidate parsing and coordinates

Candidates are extracted the way `scripts/rescore_screenspot.py` does:
`{"x": .., "y": ..}` JSON objects in the reply first (in order), otherwise raw
number pairs. `normalise_point` converts each candidate to pixels:

- **auto** (default, matching the rescore script): `0..1` pairs are normalised
  `0-1`; pairs in `0..1000` that exceed the image width or height are `0-1000`;
  anything else is already pixels. Replies containing `box_start`/`start_box`
  (UI-TARS) are read as `0-1000`.
- **explicit** `coord_space` (per row or `--coord-space`): `0-1`/`normalized`,
  `0-1000`/`1000`, or `pixel`/`px`; out-of-range values are rejected (fail
  closed) rather than guessed.

A **strict hit** is the *first* parsed candidate inside the bbox (inclusive
edges); a **lenient hit** is *any* candidate inside it. Rows with no parsable
candidate count as misses and as `parse_failures`.

## Dataset row schema

JSON: a list of row objects, or an object with a `rows` / `data` /
`annotations` / `images` list. JSONL: one row object per non-blank line.

| Field | Required | Meaning |
|---|---|---|
| `instruction` | yes | text (aliases: `text`, `prompt`, `desc`, `question`) |
| `image_size` | yes | `[width, height]`, `{"width": .., "height": ..}`, or top-level `width` + `height` |
| `bbox` | yes | four numbers; `xyxy` by default, `xywh` with `--bbox-mode xywh`; values in `0..1` are normalised and scaled by `image_size` |
| `response` | yes | raw model reply (aliases: `raw`, `output`, `model_output`, `prediction`) |
| `platform` | no | grouping label, default `unknown` (aliases: `app`, `group`) |
| `coord_space` | no | per-row override of `--coord-space` |

`--screenspot-pro` (or `evaluate_screenspot_pro(path)`) scores a saved
ScreenSpot-Pro-schema file: same rows with the aliases above accepted,
including `bbox_abs` / `position` / `bbox_xyxy` for the bbox. A file with no
valid rows fails closed (exit 2).

## Validation, output and exit codes

Malformed rows (non-object, missing instruction/size/bbox/response, non-numeric
or inverted bbox, unknown `coord_space`) are **skipped** and listed under
`skipped` with a reason; `--fail-on-skipped` fails the gate when any were
skipped. Unreadable files, invalid JSON and zero valid rows fail closed
(exit 2).

The result JSON (`savvy.grounding_eval.v1`) has `rows`, `skipped_rows`,
`skipped`, `parse_failures`, `strict_hits`, `lenient_hits`, `strict_accuracy`,
`lenient_accuracy`, `by_platform` (rows, hits and accuracies per platform),
`box_mode`, `coord_space`, `input_sha256`, and `gate` (`metric`, `threshold`,
`value`, `passed`, `reason`, `note`). `--rows` adds per-row `results` with
pixel candidates and hit flags. Exit codes: `0` gate passed (or dry run), `1`
gate failed, `2` invalid input or arguments.

Fixtures: `tests/fixtures/grounding/synthetic.jsonl` (eight rows across four
platforms: strict `0.5`, lenient `0.625`) and `screenspot_pro_sample.json`.
Tests: `tests/test_grounding_eval.py`.
