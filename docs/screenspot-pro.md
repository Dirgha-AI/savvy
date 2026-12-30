# ScreenSpot-Pro grounding evaluation (B-03)

## Status: harness implemented; internal criterion not met

The retained, full-recorded-baseline runs have not met the internal **0.55 strict grounded-point
accuracy** criterion. The 4 MP LoRA run records 0.4908
(`modal/receipts/grounder-v0-pro-4mp-full-adapter-2026-12-18.json`), and the 8 MP run records
0.5016 (`modal/receipts/phase1-adapter-pro-full-8mp-2026-12-18.json`). These are existing
model-specific measurements, not a result of this harness change. These scores do **not**
prove that Dirgha's complete GUI or enterprise/production route passes a readiness gate.
Do not train or launch another leaderboard attempt without a separately approved resource
and model route.

This change completes the model-independent slice: generate complete per-image evidence on the
approved Modal route, replay that evidence offline with explicit geometry and prompt protocol,
and emit a deterministic criterion receipt. It is an evaluation harness, not a screen-control
approval or deployment route. Offline scoring uses no GPU, network, model, credentials,
screen access or driver. Tests use synthetic images/model calls and the retained public summary
receipt; executing `modal/screenspot_eval.py` can create cloud jobs, datasets and provider
writes and therefore requires the user's approved cloud run and budget.

## Generate auditable predictions

`PYTHONPATH=src` makes the local prompt package available to the Modal image. Use the existing
entrypoint with a pinned model/dataset/reference and authorized provider credentials. For
example, the Pro native-Qwen route is selected by:

```sh
PYTHONPATH=src modal run modal/screenspot_eval.py --pro --per-app 0 \
  --model Qwen/Qwen3-VL-4B-Instruct --prompt-mode native --max-pixels 8388608
```

The relevant adapter reference, checkpoint, dataset and image per evaluation must be pinned and
reviewed before a run. `--per-app 0` requests all rows known to that loader; it does not by
itself certify dataset coverage. The default ScreenSpot loader is not Pro. No GPU run was
launched by this change.

Every generated `/results/<config>.json` now carries:

- the Pro `savvy.screenspot-pro-predictions/v1` schema (or the separately named
  standard-ScreenSpot schema), `protocol`, `bbox_mode`, `bbox_normalized`, expected sample
  count, and the original run receipt;
- for every image, `image_size_px` from the original RGB screenshot before processor resizing;
- the full selected model response (not the previous 200/600-character preview), the retained
  target, parser outcome and group.

Incomplete old artifacts remain incomplete. Do not infer their truncated response, source
resolution, or annotation membership. `raw` is an untrusted model string for parsing, never
Python or shell to execute. The scorer copies no responses to its report.

## Offline row scoring

The command uses only the Python standard library and takes one complete row-level prediction
file. New Modal artifacts declare their grammar, `bbox_mode` and normalized-target flag;
scoring reads those declarations by default and rejects a contradictory override. For older
artifacts, choose the output grammar with `--protocol`:

- `generic`: the historical generic `x`/`y` point and coordinate heuristic used for the
  retained generic-prompt comparisons;
- `qwen3-native`: the exact `src/savvy/grounding_prompts.py` native parser used by the Modal
  scorer, with each retained row's dimensions;
- `savvy-trained`: an explicit adapter for separately evidenced artifacts that declare this
  protocol and contain one JSON object of the form `{"point":"[x,y]"}`, where x/y are finite
  normalized [0, 1] coordinates; out-of-range or trailing data is a parse miss. It is not
  inferred from a model adapter path: an adapter on Modal's Qwen3-native parser stays
  `qwen3-native`. Other grammars need a tested adapter; a bbox is not a point prediction.

```sh
OUTPUT_DIR="$(mktemp -d)"
python3 scripts/rescore_screenspot.py /path/to/generic-pro-predictions.json \
  --out "$OUTPUT_DIR/generic-score.json"
python3 scripts/rescore_screenspot.py /path/to/qwen3-pro-predictions.json \
  --out "$OUTPUT_DIR/native-score.json"
python3 scripts/rescore_screenspot.py /path/to/trained-predictions.json \
  --protocol savvy-trained --bbox-mode xyxy --out "$OUTPUT_DIR/trained-score.json"
```

The normalized [0, 1] training points are converted independently with source width and height.
Qwen native normalized points follow the shared parser. Pro targets are **absolute-pixel xyxy**
`[left, top, right, bottom]`, inclusive of both edges. The default `rescore()` geometry is
therefore Pro's explicit-pixel xyxy, not the former wrong default `xywh` or implicit 1920×1080
scaling. There is no inverse-corner reordering, normalization inference from small coordinates,
or per-monitor fallback. A legacy artifact with genuinely uniform but missing dimensions can
use `--width N --height N`; a contradictory retained dimension is rejected, never overridden.
`--normalized-bbox` is an explicit opt-in for normalized **ScreenSpot targets**, not Pro's
annotation interpretation. `--bbox-mode xywh` is a diagnostic comparison, not a correction.

Strict accuracy is `first parsed point hits / retained rows`. Wrong coordinates and unparseable
responses are misses and remain in the denominator. Group counts and hits are recomputed from
the same retained rows rather than copied from a possibly different coordinate convention.
Using `--lenient` reports a separately labeled any-candidate comparison; this never changes
the strict score or criterion and is not used to select a correct later point.

An empty artifact, non-finite input, malformed dimensions/target, or row-count mismatch is an
invalid measurement and exits 2. Bad input and an existing output path do not replace existing
files. Valid input writes deterministic JSON (and exits 0), including a SHA-256 of the exact
input bytes, even when the internal criterion is false. The normal output omits raw responses.
`--out` uses exclusive file creation. Use a new temporary directory; do not `rm` an old report
or overwrite a receipt. If a scoreable artifact is unavailable, leave its measurement absent;
do not represent a download failure or truncated result with fabricated rows or a zero accuracy.

## Reproduce the retained internal criterion audit

Aggregate-only receipts are a separate, explicitly labeled path. They retain the original
summary accuracy and cannot recover a per-annotation rescore:

```sh
python3 scripts/rescore_screenspot.py \
  modal/receipts/phase1-adapter-pro-full-8mp-2026-12-18.json \
  --out "$OUTPUT_DIR/retained-8mp-audit.json"
# criterion_met: false; 793 / 1581 = 0.5015812776723593 (recorded 0.5016)

python3 scripts/rescore_screenspot.py /path/to/pro-predictions.json \
  --protocol qwen3-native --require-gate \
  --out "$OUTPUT_DIR/criterion-audit.json"
```

The second command exits 1 for a valid below-threshold measurement, 2 for malformed evidence,
and 0 if the strict internal criterion is met. The default criterion is 0.55. Its meaning is
always recorded in the report and does not become a claim about the produced synthetic test
fixtures. An aggregate receipt re-audit preserves `criterion_met: false`; it never labels that
number as newly measured, row-recomputed, or full-split-ID verified. `input_sha256` pins the
actual source receipt bytes, rather than a GUI or route identity.

## Validation

```sh
python3 -m unittest tests.test_rescore_screenspot tests.test_screenspot_modal_export -v
node --test tests/test_grounding_prompts.mjs tests/test_paper_tools.mjs
python3 -m unittest discover -s tests
python3 scripts/license_audit.py --root .
python3 -m compileall -q src tests scripts/rescore_screenspot.py modal/screenspot_eval.py
```

The tests include retained per-image dimensions, a true xyxy-versus-xywh counterexample, inclusive
xyxy boundaries, asymmetric synthetic screen sizes, default strict first-point scoring,
invalid point/bbox handling, exact parity with Modal generic/native parsing, the retained
legacy coordinate heuristic, output exclusive creation, and the existing 1,581-sample
criterion audit. Mocked runner integration covers default generic, Qwen native, and
normalized legacy ScreenSpot rows without launching a cloud workload. No test asserts a
new real-model score, universal-dispatch accuracy, full dataset membership, or criterion
acceptance.
