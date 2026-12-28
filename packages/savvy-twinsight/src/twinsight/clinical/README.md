# Clinical counterfactual strips (T4 spike)

Synthetic medicine-strip cards for exercising TwinSight's paired
counterfactual method outside UI screenshots. A pair is a base strip and a
twin that flips **exactly one** semantic property — the printed strength
(`500mg` <-> `850mg`) — while the medicine name and every other drawn
element stay fixed. Ground truth is the strength from the declarative
`StripSpec` (`twinsight/clinical/generator.py`), never OCR, never a model's
reading of the pixels.

```python
from pathlib import Path
from twinsight.clinical import build_dataset

ds = build_dataset(4, Path("clinical-out"))   # images/*.png + tasks.jsonl
assert ds.failures == []
```

This is independent of the Playwright UI pipeline: it writes nothing to
`datasets/twinsight-v0.3` and shares no code with it beyond conventions
(relative `images/...` paths, `tasks.jsonl` rows, spec-derived truth).

## Fold-in: TwinSight as certification harness for Sancho vision

Sancho's vision stack needs a way to certify that a model *reads* a label
rather than guessing one from priors — "paracetamol is usually 500mg" is
exactly the kind of prior that passes a base strip and silently fails a
twin. TwinSight is that certification harness, unchanged in logic: generate
paired inputs differing in one semantic property, invert the ground truth,
and score whether the model's answer follows the pixels or the prior.

- **Generator**: `twinsight/clinical/generator.py` draws strips with PIL
  using the bundled Liberation Sans fonts. Base/twin pairs differ only in
  the strength glyphs.
- **Extractor under test**: `twinsight/runner/medgemma.py` is an env-gated
  MedGemma provider returning **UNCONFIRMED** candidates
  `{name, strength, confidence, status, confirmed: False}`. Its output is
  never auto-accepted — TwinSight scores candidates against spec ground
  truth, and a human confirms any real-world reading.
- **Certification shape**: for each pair, a grounded reader agrees with
  both strengths; a prior-driven reader flips neither or guesses. That
  base/twin decomposition is the certificate, and it works the same way
  here as it does for UI affordance, focus, and selection state.

## Limitations

- **Synthetic strips only.** Drawn cards with clean typeset text — no
  photographed packs, blister foil glare, handwriting, occlusion, rotation,
  low light, or regional label layouts. Passing here certifies reading of
  clean printed strengths, nothing broader.
- **No clinical claims.** Nothing in this package validates a medicine, a
  dose, or a diagnosis, and strip output must never be used to identify,
  select, dose, dispense, or purchase medication. Candidate readings are
  UNCONFIRMED until a human verifies them against the physical pack.
- **Two strengths, three names.** The spike flips only `500mg` <-> `850mg`
  across a small name list; wider strength sets and adversarial layouts are
  future work, not covered by these tests.
- **Model licensing.** MedGemma use requires a HAI-DEF license check before
  commercial use (see the module docstring in
  `twinsight/runner/medgemma.py`); the spike's tests use a fake transport
  and download no models.
