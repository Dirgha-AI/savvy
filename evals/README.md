# Checkpoint and native-prompt evaluation (Ralph B1.9)

This directory contains offline evidence checks, not a training or binary-distribution
surface. It does not start a compute job or publish a model score.

## Status

**Resource-blocked; no new full-split acceptance claim.** See
[`reports/B1.9-STATUS.json`](reports/B1.9-STATUS.json) for the machine-readable status
and [`reports/B1.9-REPORT.md`](reports/B1.9-REPORT.md) for the resource and provenance
record. Existing repository receipts are baseline protocol evidence, not missing
GRPO checkpoint measurements.

The newly added scorer is standard-library-only and GPU-independent. Neither
the scorer nor its synthetic regression fixtures validate a trained checkpoint
or execute an actual ScreenSpot-Pro run. There is no checkpoint oracle or reward
implementation.

## Why an explicit audit is necessary

The existing `modal/screenspot_eval.py` has generic Savvy-trained and native-model
prompts, optional leniency, and both screen-coordinate interpretations. Prior
receipts show that generic and trained prompts, datasets with a train split, and
preprocessing/coordinate choices can produce very different ranking results.
Consequently, a number copied from a differently configured run cannot evidence
this task.

For example, the module convention `--grounder Qwen/Qwen3-VL-4B-Instruct --adapter
/path/to/adapter --pixels 4194304` selects image preprocessing and a structured
prompt. A native decoder prompt is a separate protocol with a separately frozen,
pinned decoding grammar. `--adapter $RUN_SLOT` or a partially uploaded mutable
artifact slot must not be silently substituted for the verified identity.

## Prediction artifact

Use `savvy.grounding-predictions/v1`, a JSON object containing `rows`. Fidelity
is more important than compatibility with an existing shortened receipt. Keep the
full selected raw model response under 2 MiB per annotation and retain the
original response separately in the source run.

Required run-level fields are:

```json
{
  "schema": "savvy.grounding-predictions/v1",
  "model": "published-model-identifier",
  "checkpoint": "immutable-checkpoint-reference",
  "checkpoint_sha256": "64-lowercase-hex-sha256-of-the-checkpoint",
  "prompt_mode": "savvy_structured_v1",
  "prompt_sha256": "64-lowercase-hex-sha256-of-the-exact-prompt-bytes",
  "pixel_budget": 4194304,
  "decoder": {"temperature": 0, "max_tokens": 64},
  "rows": []
}
```

The digest is part of recognition-evaluation provenance, not shell-confirmed
permission to execute an adapter. Broadcasting the interchange artifact remains
subject to the module's event budget. Do not include tokens, private endpoints,
raw user screenshots, or credentials in this repository record.

Each row requires:

```json
{
  "annotation_id": "source-dataset-stable-id",
  "split": "screen_spot_pro_app_os",
  "app": "application-name",
  "os": "linux|macos|windows",
  "image_size_px": [1920, 1080],
  "image_sha256": "64-lowercase-hex-sha256-of-source-image",
  "instruction_sha256": "64-lowercase-hex-sha256-of-UTF-8-instruction",
  "bbox_space": "xyxy_pixels",
  "bbox": [100, 200, 180, 240],
  "prediction_space": "normalized_0_1000",
  "output_parser": "json_point_v1",
  "raw_prediction": "{\"point\":\"[447,215]\"}"
}
```

ScreenSpot-Pro source boxes are absolute-pixel `xyxy` (left, top, right,
bottom). The artifact may explicitly retain that source form or declare
`xywh_pixels` (left, top, width, height). The scorer converts either to one
inclusive `xywh` comparison space without guessing: source `[x0,y0,x1,y1]`
becomes `[x0,y0,x1-x0,y1-y0]`, and hit-testing includes both target edges.
`image_size_px` must
enclose the target box. Hash source image bytes before any resizing and
instruction text as UTF-8; the same input hashes must occur in matched
checkpoint/native runs. Untrusted retained model responses are never executed
or parsed as Python.

`prediction_space` explicitly selects normalized `[0, 1000]` or absolute `pixels`.
The geometry conversion is dimension-preserving: `x * image_width / 1000` and
`y * image_height / 1000`. Do not infer a coordinate convention from whether the
coordinates happen to lie under the image width or under 1,000.

Loaded key/value pairs in one JSON object must be unique; duplicate keys are
ambiguous evidence, not an opportunity to choose a winning representation.

The two manifest-declared parsers are first-declared-point JSON types:

- `json_point_v1`: `{"point":"[x,y]"}` for the Savvy trained prompt.
- `qwen_native_v1`: `{"point_2d":[x,y],"label":"target text"}` for Qwen native.

The structured protocol follows the raw-response contract consumed by the
existing training harness. Native numeric vectors do not use the old stringly
`"[x,y]"` representation. Strings and arrays are deliberately not
interchangeable. Native `label` is retained as response grammar but is not
spatial ground truth.

Both parsers strictly consume a JSON object with finite JSON numbers. The
trained point uses a bracketed string constrained by a JSON-number regex;
native points are a two-number JSON array. Neither accepts exponent overflow,
NaN/Infinity, incomplete decimals, or leading integers with a redundant zero.
Missing keys, extra fields, non-JSON replies, bboxes, and additional coordinate
candidates are misses. Never exclude them from the denominator or choose a
later leniency-winning point. A native row explicitly containing the structured
`point` contract invalidates the protocol identity rather than being relabelled
as a native run. Other native syntax failures remain counted parse misses. Use
only the first point; never score a checkpoint's bboxes through its point
parser. The native parser may transform point/json decoding specifically, not
bounding-box grammar. Rooted, stable sample IDs come from the frozen source dataset, not from
the provider's live application ID or an unverified server-normalized project ID.

## Frozen full-split manifest

The full-split gate requires a separate `--expected-manifest`. The embedded
`manifest` is retained for row provenance but cannot self-certify a full split.
The independent manifest must pin every source annotation ID, an immutable
dataset revision, and exact counts for every declared split. The task calls the laptop local
`grounding_step420_q4km` a step-421 GGUF; that numerics-visible bundle must also
carry a deterministic service profile and checksum. Predictor metadata cannot
silently mix two model revisions.

```json
{
  "schema": "savvy.screenspot-pro-grounding-manifest/v1",
  "dataset": "ScreenSpot-Pro",
  "dataset_revision": "git-sha1:<40-lowercase-hex-immutable-revision>",
  "expected_split_counts": {
    "<frozen-source-split-name>": "<positive-source-count>",
    "<optional-explicit-OCR-slice>": "<positive-source-count>"
  },
  "expected_annotation_ids_sha256": "<64-lowercase-hex-id-set-digest>"
}
```

The expected split names and counts above are placeholders, not a certified
complete manifest. An OCR-focused run is additional or explicitly defined
evidence, never a reason to claim generic full-split completeness. Scores remain
unavailable when there is no independently established expected annotation ID
digest.

The prompt digest commits to the version-concatenated `prompt`, schema,
generation limits and output-parser identity. The generated training prompt
under `modal/train_grounder.py` is not content-identical to the native LCD
prompt bytes; comparing labels alone is not enough. Started-checkpoint metadata
is not accepted as a GRPO full-run surrogate.

Path and schema separation rejects direct prediction-file aliases; it does
not prove which curator or policy authorized a manifest. Full-split publication
must identify that external provenance separately. The scorer verifies covered
IDs/counts but cannot confer dataset trust itself. Without `--expected-manifest`,
the artifact's embedded manifest is treated as source-run coverage evidence
only. When supplied, it must match that embedded manifest field-by-field.

The digest calculation is embedded in `checkpoint_eval.py`. Sort each split and
each of its source annotation IDs, serialize an array of
`[split, annotation_id]` pairs as UTF-8 compact JSON (with `ensure_ascii=True`),
and compute SHA-256. No accidental newline or unsorted dataset enumeration can
join the manifest silently. Checksums do not establish dataset provenance by
themselves; annotate the acquisition log and independently inspect the source.

## Scoring and report

```sh
python3 evals/checkpoint_eval.py \
  --checkpoint checkpoint-predictions.json \
  --native native-prompt-predictions.json \
  --expected-manifest frozen-screenspot-pro-manifest.json \
  --out checkpoint-comparison.json
```

A zero exit status requires a complete checkpoint and a complete, comparable
native-prompt result. Exit 2 is expected for partial, blocked or invalid evidence;
it is not permission to claim a gate. The command writes an audit report before
returning the status.

- Accuracy is `first-point-xywh-hits / retained_rows`.
- Parse-hit rate and parse-miss count use the same retained denominator.
- Parse misses count as grounding misses, not excluded samples.
- `expected_split_counts` is a required assertion, not a target to omit unseen
  splits from.
- An empty native artifact produces a represented denial, never a zero score.
  Include a failed-attempt receipt separately if an earlier origin hostname denied
  an artifact-copy request; that denial is not covered as a zero measurement.
- `checkpoint_native_paired_pp` is percentage points, not percent relative
  improvement, and is null until both full matched results exist. For partial
  native runs, `paired_sample_count`, missing/unexpected row counts and the two
  overlap accuracy fields report explicitly paired observations only. Rows are
  keyed by `(split, annotation_id)`, so repeated annotation IDs in different
  splits cannot collide.
- Decoder settings are compared using SHA-256 of canonical, sorted, compact,
  non-finite-free JSON. `checkpoint`, its SHA-256 and both prompt digests must
  be present; missing metadata is a denial, not an accidental match.
- Native rows use the same images, instructions, bbox targets and dimensions, and
  the same model/checkpoint identity, pixel budget and decoder settings.
- Native-prompt display fields, OCR slice members, service-wall time, resume
  tails, elapsed time, and TTFB come from their named source run receipts; they
  are not inferred from grounding accuracy.
- The offline scorer does not invent coverage/power statistics or barrier
  arrivals. Those values remain explicitly unavailable until measured elsewhere.
  Expert labels and server rejects are not dataset-correct ground truth.

`status=valid` on one checkpoint means its raw predictions match the supplied
manifest contract. `status=complete` on the combined report means the native
comparison also passed. Independent review remains required before publishing a
benchmark number, changing the canonical receipt, or promoting a checkpoint.

## Reusable local postprocessing

Scripts and docs rely only on the Python standard library. Do not commit a
runtime-observation checkpoint, stream, model, credentials, or raw screenshots.
Run prediction generation on the explicitly authorized machine, with pinned
fullscreen bounding-box convention and provenance-manifest information. The
off-the-shelf repository `modal/screenspot_eval.py` receipt alone does not meet
this stricter per-annotation artifact schema; export it from the authorized run,
including all rows rather than a truncated preview.

```sh
python3 -m unittest discover -s tests -v
python3 -m unittest tests.test_checkpoint_eval -v
```

Existing researched protocol debates (including two-pass interpretation,
plt0980-bbox, CSS/textual precision, or UIQ-LCD-trained model provenance) are
not sources for an unmeasured score. OCR/goal R-identifiers such as
`screen_spot_v2_ocr_v2`, per-bucket anonymous model comparisons, and legacy
panel files must not be mapped to this task's full ScreenSpot-Pro claim.
