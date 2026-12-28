# TwinSight pipeline benchmarks

Generated 2026-12-06T12:33:31Z on this host by `scripts/bench_pipeline.py`. Every number below was measured in that run; re-running the command replaces them. Timings are host-specific and are not comparable across machines.

Reproduce:

```bash
py -3 scripts/bench_pipeline.py --pairs 2 --seed 7 --out-json reports/benchmarks.json --out-md docs/BENCHMARKS.md
```

## Environment

| Field | Value |
|---|---|
| Python | 3.13.0 |
| Platform | Windows-10-10.0.19045-SP0 |
| Machine | AMD64 |
| CPU count | 4 |
| Playwright | 1.65.3 |
| TwinSight | 0.3.0 |

## Configuration

| Field | Value |
|---|---|
| Pairs per property (`--pairs`) | 2 |
| Seed | 7 |
| Pairs | 16 |
| Images | 32 |
| Viewport | 1280x720 |
| Device scale factor | 1 |

## Pair generation

`build_pairs` only (spec generation and twin mutation; no rendering).

| Metric | Value |
|---|---|
| Repeats | 11 |
| Median seconds per call | 0.005483 |
| Mean seconds per call | 0.006486 |
| Median pairs/second | 2918.111 |

## Browser rendering

`Renderer.render` per page: HTML write, navigation, screenshot, and DOM measurement. One warmup render is discarded before timing.

| Metric | Value |
|---|---|
| Browser launch seconds (n=1) | 2.002143 |
| Renders | 32 |
| Total seconds | 42.443782 |
| Mean ms | 1326.368 |
| p50 ms | 1242.672 |
| p95 ms | 1929.968 |
| Min ms | 940.988 |
| Max ms | 1974.649 |
| Renders/second | 0.754 |

Percentiles use linear interpolation between closest ranks. With few renders the p95 is an interpolation near the maximum, not a stable tail estimate.

## Dual-oracle verification

Both truth paths (`truth_dom`, `truth_spec`) over the rendered DOM dicts, in memory; no file I/O in the repeated loops.

| Metric | Value |
|---|---|
| Images checked | 32 |
| Pairs checked | 16 |
| Failures | 0 |
| Single-pass seconds | 0.000746 |
| Single-pass images/second | 42895.444 |
| Repeated loops | 30 |
| Repeated images/second | 86546.523 |
| Pair verifications/second | 43273.262 |

## pHash computation

Per pair: open both PNGs, pHash16 distance, and changed-pixel fraction (difference > 8), as in `validate.suite.phash_separation`. Repeated loops re-open the files.

| Metric | Value |
|---|---|
| Pairs | 16 |
| Median pHash16 distance | 59 |
| Min pHash16 distance | 10 |
| Median changed pixels | 0.77% |
| Min changed pixels | 0.32% |
| Identical pairs | 0 |
| Repeated loops | 10 |
| Pairs/second | 11.855 |
| Images/second | 23.710 |

## Scorer and gate throughput

Substrates are built in-process from the rendered pairs: predictions from the built-in blind synthetic stand-in (no model calls), and an audit key built with the real `change_stats` rule over the rendered PNGs, scored with all-verified sheets. File I/O is excluded except where noted.

| Component | Calls | Items/call | Median seconds/call | Items/second |
|---|---|---|---|---|
| metrics.decompose | 100 | 32 | 0.000460 | 49335.893 rows/second |
| metrics.signal_detection | 100 | 32 | 0.000115 | 217546.487 rows/second |
| failure_map.score_all | 50 | 32 | 0.000898 | 32779.026 predictions/second |
| audit.score | 100 | 16 | 0.000237 | 63512.730 pairs/second |
| gate.integrity | 100 | 32 | 0.000223 | 136906.594 predictions/second |
| gate.compare | 100 | 10 | 0.000125 | 59178.601 checks/second |

Gate comparisons ran 10 checks each. One prediction arm is scored in this benchmark; the committed demo baseline holds four arms, which is why `twinsight gate` prints 37 checks on the demo run. Audit substrate: 16 of 16 pairs oracle-valid; substrate gate status `PASS` (all-verified sheets, measured for throughput only).

## Failures

None recorded in this run.

## Method

- Timers use `time.perf_counter`. Each repeated measurement discards one warmup call.
- Renders go to a temporary directory that is deleted afterwards; no dataset files are modified.
- Pair generation is timed separately from rendering, so the render figures exclude spec generation.
- The JSON record (`benchmarks.json` schema `twinsight.benchmark/1`) carries the per-render times and repeat counts behind every figure above.

Machine-readable record: `reports/benchmarks.json`.
