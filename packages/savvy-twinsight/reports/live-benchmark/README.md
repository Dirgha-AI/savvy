# Live free-VLM benchmark — live-benchmark

Real OpenRouter free-tier calls, 2026-12-06. `synthetic: false` in
`manifest.json` and in `baselines/live.json`; no synthetic predictions are
mixed into this run, and `baselines/main.json` / `reports/demo/` are
untouched. Generated scores are in `failure_map.md` (with `.csv`/`.json`);
raw per-call records are in `predictions.jsonl`. The header lines of
`failure_map.md` describe the full source dataset; the subset actually
evaluated here is stated below.

## What was run

- Dataset: `datasets/twinsight-v0.3`, digest
  `17a22379557792549c010551a00eb363` (240 pairs / 480 images in full).
- Selection: stratified `--limit 5` (seed 7) — 5 pairs per property × 8
  properties = **40 pairs / 80 tasks per model**, both frames of every
  selected pair kept together, identical selection for all models.
- Budget: `--max-tokens 1024` per call.
- Calls: 240 predictions; 160 new API calls in the final sweep plus the 80
  `nvidia/nemotron-3.5-super-vl:free` calls served from the on-disk cache of
  an earlier same-day sweep at the identical prompt/budget/pin configuration
  (the cache key covers model, provider pin, max_tokens, prompt and pixels).
  Estimated spend $0.0000 (all three models are `:free`).

| Requested model | Provider pin sent | Served provider (all rows) | Finish reasons | Unparseable |
|---|---|---|---|---|
| `nvidia/nemotron-3.5-super-vl:free` | `nvidia` only, no fallbacks | Nvidia (80/80) | stop 76, length 4 | 4 |
| `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free` | none (custom `--models`) | Nvidia (80/80) | stop 78, length 2 | 2 |
| `particle-ai/particle-1:free` | none (custom `--models`) | Particle AI (80/80) | stop 80 | 1 |

Custom models are sent without a provider pin and without temperature/seed
(endpoint support unknown); every row records the serving provider, and each
custom model was in fact served by a single provider for all 80 calls. The
pinned tier sent temperature 0 / seed 7. Served model IDs matched the
requested IDs on all 240 calls: `served_drift 0`, `missing_usage 0`,
`error_rate 0.0`, worst per-engine unparseable rate 0.05
(`baselines/live.json` integrity block). Median latency: 2.05 s (Super VL),
1.41 s (Nano Omni), 4.46 s (Particle 1).

## Headline results (from `failure_map.md`, Wilson 95% CIs)

| Model | Base acc | Twin acc | Grounded (pair) | n pairs |
|---|---|---|---|---|
| `free_nemotron_3_5_super_vl` | 100% (91%–100%) | 85% (71%–93%) | 85% (71%–93%) | 40 |
| `nvidia_nemotron_3_nano_omni_30b_a3b_reasoning_free` | 100% (91%–100%) | 88% (74%–95%) | 88% (74%–95%) | 40 |
| `particle_ai_particle_1_free` | 98% (87%–100%) | 100% (91%–100%) | 98% (87%–100%) | 40 |

Weakest cells at this sample size: Super VL `affordance_state` pair accuracy
0% (0/5; base 100%, twin 0%, McNemar p=0.062) and Nano Omni
`scroll_dependence` 40% (2/5, p=0.250). Particle 1's only missed pairs are
`focus_state` 80% (4/5).

## Gemma free models: attempted, upstream not serving

The briefed `google/gemma-4-31b-it:free` and
`google/gemma-4-26b-a4b-it:free` were smoke-tested first (1 pair/property,
same day): each served 2 of 16 calls, then returned persistent upstream 429s
(`Provider returned error` / `free-models-per-min`) — including on a later
single-task probe with backoff. Their sole verified endpoints are
`google-ai-studio` (checked 2026-12-06), so the failures are upstream
capacity/quota, not routing. They are therefore **excluded** from this
benchmark rather than reported with mostly-error rows; the three models
above were substituted after a live probe showed they serve cleanly, which
this sweep confirms (80/80 served each, no error records). Re-running the
Gemma pair once Google AI Studio free capacity returns needs no code change:
`--preset free-vlm` already pins and prices them.

## Caveats

- n=5 pairs/property: CIs are wide (a 5/5 cell reads 57%–100%) and no
  McNemar comparison reaches significance (smallest p=0.062). Treat
  per-property cells as directional, headline pairs (n=40) as the estimate.
- Length truncation persists for the reasoning models at 1024 tokens
  (4 + 2 calls ended `length` mid-answer and score unparseable). Raising
  `--max-tokens` changes the cache key, so it cannot silently reuse these.
- This is a 40-of-240-pair stratified subset, not the full dataset.
- Free endpoints change without notice; per-row `served_model` /
  `served_provider` in `predictions.jsonl` are the audit trail.

## Reproduce

```
py -3 -m twinsight run --run-name live-benchmark --models nvidia/nemotron-3.5-super-vl:free,nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free,particle-ai/particle-1:free --limit 5 --max-tokens 1024 --retry-sleep 3
py -3 -m twinsight gate --run-name live-benchmark --dataset datasets/twinsight-v0.3 --write-baseline baselines/live.json
py -3 -m pytest tests/test_runner_chaos.py -q && py -3 -m twinsight report --run-name live-benchmark && py -3 -m twinsight gate --run-name live-benchmark --dataset datasets/twinsight-v0.3 --baseline baselines/live.json
```

The API key is resolved in-process only (`$OPENROUTER_API_KEY` or configured local credentials) and appears in no committed file.
