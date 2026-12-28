# Data card — TwinSight v0.3

## What this is

240 counterfactual screenshot pairs (480 images) for evaluating whether a vision
language model reads *state* from a UI, rather than guessing from what UIs usually
look like. Each pair is the same page rendered twice with exactly one semantic
property flipped, and the correct answer is guaranteed to change.

Every image is synthetic. No customer data, no scraped screenshots, no personal
information, no real product UI.

## Construction

- Rendered with Playwright 1.65.3 / Chromium at 1280x720, `device_scale_factor=1`.
- One bundled font (Liberation Sans, SIL OFL 1.1) embedded as a `file://` face, so
  no system font substitution can occur. Pages load from `file://` with every
  HTTP(S) route aborted; each page is asserted to make zero network requests.
- Eight properties x 30 pairs: `affordance_state`, `modal_occlusion`,
  `duplicate_label`, `scroll_dependence`, `density_counting`, `focus_state`,
  `selection_state`, `label_swap`.
- Ground truth is derived twice, by independent code paths: once from measured DOM
  geometry and computed style, once from the spec alone. A pair ships only if both
  agree, the twin's answer differs from the base's, and no answer is degenerate.
- `dataset.json` carries a sha256 digest over the task rows and every PNG.
- `MANIFEST.json` pins every file in the dataset directory individually (SHA-256) with provenance: source commit, git commit, Chromium/Playwright image digest, OS, Python and bundled font hashes. Verify with `python -m twinsight verify-manifest --dataset datasets/twinsight-v0.3`.

## Known limitations

- One viewport, one locale, LTR only. Mobile, high-DPI and i18n are not covered, and
  `device_scale_factor` must stay 1 or CSS-pixel boxes stop matching image pixels.
- Four synthetic archetypes, not real products. Coverage of real-world UI variety is
  therefore limited by construction.
- At 30 pairs per property a Wilson interval is roughly ±11pp at the extremes and
  ±18pp at 50%. Do not read differences smaller than that as signal.
- Text-dependent properties: `label_swap` and `density_counting` are answerable from
  readable text alone. The OCR control scores 100% on both, which is why they are
  classified as text-variant rather than text-blind.
- The text layer given to text-only controls is visibility-filtered (rows and
  actions below a visibility threshold are excluded, by the same rule the DOM
  truth path uses). Absence from that layer is therefore also informative for
  `scroll_dependence` (the clipped button is absent) and dialog buttons appear
  in the layer only when the dialog is open (`modal_occlusion`). The shipped
  OCR control deliberately refuses those two properties, so its fingerprint is
  by construction there; readers should treat those two properties as
  pixel-decided for vision models, with the text-layer caveat stated here.
- Legacy default `--seed-mode offset` reuses per-pair seed offsets across nearby
  master seeds, so the committed v0.3 dataset uses fixed seed `7`. Use
  `--seed-mode hashed` (Issue #1 closure, SHA-256 `(master_seed, property, index)`)
  for disjoint template splits with zero template overlap across master seeds.
- The accessibility tree is authoritative for state but carries no geometry, so the
  a11y control refuses occlusion and clipping by design. For `focus_state` it also
  supplements Playwright's `aria_snapshot` — which omits the active element — with
  `document.activeElement` (`focus_name`), so focus answers come from the live DOM
  focus, not the snapshot alone.
- Spec-side truth (`truth_spec`) assumes `scroll_spacer_px >= 720` always clips the
  primary action, and that all table rows fit in the viewport without computing
  layout height. The shipped dataset is verified by DOM/spec agreement on every
  pair, but a new spec with extreme row counts or spacers needs that geometry
  agreement exercised before its labels are trusted.

## Validation status

Reproduce all of it offline with one command, no key:
`python -m twinsight all --pairs 30 --synthetic blind --run-name demo` (writes
`reports/demo/`, labelled synthetic). `--pairs 30` is 30 pairs per property ×
8 properties = 240 pairs.

- Eight automated gates pass: determinism (byte-identical re-render), zero network,
  perceptual separation, and five injected-defect mutants.
- All three control arms hit their pre-registered fingerprints: blank canvas 0% pair
  accuracy; OCR-only 0% on state properties and 100% on the two text-variant ones;
  accessibility-tree 62.5% overall (100% on the five state properties) and an
  explicit `unable` on the three geometry properties, which the tree cannot answer.
- **Human audit: not yet performed.** The harness exists (`twinsight audit sample`,
  then `twinsight audit score`) and gates on `clean_render_rate >= 0.9875` and
  rater-versus-oracle agreement, but no sheets have been returned. Treat label
  validity as machine-verified only. The planned audit path is model raters
  (no human raters; 28 Dec 2026 decision).

### Live comparative subset (`reports/live-benchmark/`, 3 free VLMs, 40 pairs/model)

Separate from the synthetic bundle above and strictly labelled `synthetic: false`: on 6 December 2026, a 40-pair stratified subset (`--limit 5`, seed 7, digest `17a22379`) was evaluated across three serving OpenRouter `:free` vision models (`--max-tokens 1024`). `240/240` calls served cleanly (80/80 Nvidia Super VL, 80/80 Nvidia Nano Omni, 80/80 Particle AI; zero fallback drift, zero missing usage, `$0.0000` spend). Briefed `google/gemma-4-31b-it:free` and `google/gemma-4-26b-a4b-it:free` hit persistent upstream HTTP `429` rate limits during smoke runs and are disclosed as excluded in `reports/live-benchmark/README.md`. Earlier single-model smoke sample (`78/80` served) remains preserved in `reports/live-sample-nemotron/`.

| Model (`reports/live-benchmark/`) | Base acc | Twin acc | Grounded (pair) | Prior-guess | Single-frame overstatement |
|---|---:|---:|---:|---:|---:|
| `nvidia/nemotron-3.5-super-vl:free` | 100% | 85% | **85%** (71%–93%) | 15% | +15pp (`affordance_state` 0% twin) |
| `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free` | 100% | 88% | **88%** (74%–95%) | 12% | +12pp (`scroll_dependence` 40% twin) |
| `particle-ai/particle-1:free` | 98% | 100% | **98%** (87%–100%) | 0% | 0pp (`focus_state` 80% base) |

Read this as a stratified `n=40` comparative live baseline (`baselines/live.json`, 28/28 gate checks PASS): per-property Wilson intervals (`n=5`) are wide (`0%–43%` / `57%–100%`), while the aggregate contrast proves different real VLMs fail on different grounded state/geometry traps that single-frame evaluation hides. Full 240-pair paid frontier sweeps remain gated on OpenRouter billing.

## Intended use

Evaluating and regression-testing UI agents and GUI-grounding models. Not suitable as
a training corpus without checking for leakage, and not a substitute for
task-success evaluation on a live application.

## Licence

Apache-2.0. Bundled font under SIL OFL 1.1 — see `NOTICE`.
