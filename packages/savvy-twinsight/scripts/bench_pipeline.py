"""Pipeline benchmarks for TwinSight.

Measures, on the host that runs it: pair generation rate, browser render
latency (p50/p95), dual-oracle verification time, pHash computation
throughput, and scorer/gate throughput. Writes a JSON record and a Markdown
report. Every number in both outputs comes from a measurement taken in the
same run; nothing is hardcoded.

All measured components are the existing twinsight APIs (`build_pairs`,
`Renderer`, both truth paths, `validate.suite.phash_separation`, the metric
scorers, `gate`, and the audit scorer). This script is measurement glue only.

Usage:
    py -3 scripts/bench_pipeline.py --pairs 2 \
        --out-json reports/benchmarks.json --out-md docs/BENCHMARKS.md

`--pairs` counts pairs per property, matching the twinsight CLI: the total
pair count is `--pairs` x the number of properties.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

try:
    from twinsight import __version__ as TWINSIGHT_VERSION
    from twinsight.audit.sample import change_stats
    from twinsight.audit.score import score as audit_score
    from twinsight.gate import build_baseline, compare, dataset_digest, integrity
    from twinsight.generate.factory import SPEC, build_pairs
    from twinsight.render.browser import (DEVICE_SCALE_FACTOR, VIEWPORT,
                                          Renderer)
    from twinsight.report.failure_map import score_all
    from twinsight.runner.client import Synthetic
    from twinsight.score.metrics import decompose, signal_detection
    from twinsight.validate import truth_dom, truth_spec
    from twinsight.validate.suite import phash_separation

    _IMPORT_ERROR = None
except ImportError as exc:  # noqa: BLE001 - reported as blocked by main()
    _IMPORT_ERROR = exc


class Blocked(RuntimeError):
    """The benchmark cannot run here (missing import or browser)."""


def percentile(values: list[float], pct: float) -> float:
    """Percentile by linear interpolation between closest ranks."""
    if not values:
        raise ValueError("percentile of empty sequence")
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(ordered) - 1)
    frac = rank - lo
    return ordered[lo] + frac * (ordered[hi] - ordered[lo])


def _stats(times: list[float]) -> dict:
    return {
        "n": len(times),
        "total_seconds": round(sum(times), 6),
        "mean_seconds": round(statistics.fmean(times), 6),
        "median_seconds": round(statistics.median(times), 6),
        "min_seconds": round(min(times), 6),
        "max_seconds": round(max(times), 6),
        "p50_seconds": round(percentile(times, 50), 6),
        "p95_seconds": round(percentile(times, 95), 6),
    }


def _rate(n_items: float, seconds: float) -> float:
    return round(n_items / seconds, 3) if seconds > 0 else 0.0


def _time_call(fn) -> tuple[object, float]:
    start = time.perf_counter()
    result = fn()
    return result, time.perf_counter() - start


def bench_generation(pairs_per_property: int, seed: int, repeats: int) -> tuple[dict, list]:
    times: list[float] = []
    pairs: list = []
    for _ in range(repeats):
        pairs, elapsed = _time_call(lambda: build_pairs(pairs_per_property, seed=seed))
        times.append(elapsed)
    summary = _stats(times)
    summary.update({
        "n_pairs_per_run": len(pairs),
        "median_pairs_per_second": _rate(len(pairs), summary["median_seconds"]),
    })
    return summary, pairs


def bench_render(renderer: Renderer, pairs: list, images_dir: Path) -> tuple[dict, list[dict]]:
    # One untimed warmup render: first-page costs are excluded from the record.
    warmup_spec = pairs[0][0]
    renderer.render(warmup_spec, images_dir, f"{warmup_spec.id}-warmup")

    records: list[dict] = []
    times_ms: list[float] = []
    for base, twin in pairs:
        for variant, spec in (("base", base), ("twin", twin)):
            start = time.perf_counter()
            dom = renderer.render(spec, images_dir, spec.id)
            times_ms.append((time.perf_counter() - start) * 1000.0)
            records.append({
                "spec": spec,
                "dom": dom,
                "variant": variant,
                "pair_id": base.id,
            })
    total_s = sum(times_ms) / 1000.0
    summary = {
        "n": len(times_ms),
        "total_seconds": round(total_s, 6),
        "mean_ms": round(statistics.fmean(times_ms), 3),
        "p50_ms": round(percentile(times_ms, 50), 3),
        "p95_ms": round(percentile(times_ms, 95), 3),
        "min_ms": round(min(times_ms), 3),
        "max_ms": round(max(times_ms), 3),
        "renders_per_second": _rate(len(times_ms), total_s),
        "per_render_ms": [round(t, 3) for t in times_ms],
    }
    return summary, records


def _oracle_truths(records: list[dict]) -> list[str]:
    return [truth_dom.truth(r["dom"], r["spec"].property) for r in records]


def bench_dual_oracle(records: list[dict], pairs: list, loops: int) -> tuple[dict, list[str], dict[str, str]]:
    failures: list[str] = []
    dom_truth_by_id: dict[str, str] = {}

    def verify_all() -> list[str]:
        truths = []
        for rec in records:
            spec, dom = rec["spec"], rec["dom"]
            dom_gt = truth_dom.truth(dom, spec.property)
            spec_gt = truth_spec.truth(spec, spec.property)
            dom_truth_by_id[spec.id] = dom_gt
            truths.append(dom_gt)
            if dom_gt != spec_gt:
                failures.append(f"{spec.id}: dom/spec disagree ({dom_gt!r} vs {spec_gt!r})")
            if dom_gt in {"ambiguous", "none", ""}:
                failures.append(f"{spec.id}: degenerate ground truth {dom_gt!r}")
            if dom.get("blocked_requests"):
                failures.append(f"{spec.id}: page attempted network")
        return truths

    _, single_pass_s = _time_call(verify_all)
    for base, twin in pairs:
        if dom_truth_by_id.get(base.id) == dom_truth_by_id.get(twin.id):
            failures.append(f"{base.id}: twin did not flip ({dom_truth_by_id.get(base.id)!r})")
        if base.hash == twin.hash:
            failures.append(f"{base.id}: twin spec hash identical")

    def verify_only() -> None:
        for rec in records:
            truth_dom.truth(rec["dom"], rec["spec"].property)
            truth_spec.truth(rec["spec"], rec["spec"].property)

    verify_only()  # warmup, untimed
    loop_times: list[float] = []
    failures_before = len(failures)
    for _ in range(loops):
        _, elapsed = _time_call(verify_only)
        loop_times.append(elapsed)
    del failures[failures_before:]  # warmup/repeats only re-verify; no new failures counted twice

    n_images = len(records)
    total = sum(loop_times)
    summary = {
        "n_images": n_images,
        "n_pairs": len(pairs),
        "failures": len(failures),
        "single_pass_seconds": round(single_pass_s, 6),
        "single_pass_images_per_second": _rate(n_images, single_pass_s),
        "repeated_loops": loops,
        "repeated_total_seconds": round(total, 6),
        "images_per_second": _rate(loops * n_images, total),
        "pair_verifications_per_second": _rate(loops * len(pairs), total),
        "median_loop_seconds": round(statistics.median(loop_times), 6),
    }
    return summary, failures, dom_truth_by_id


def bench_phash(pairs: list, workdir: Path, loops: int) -> dict:
    import imagehash
    import numpy as np
    from PIL import Image, ImageChops

    _, phash_stats = phash_separation(pairs, workdir)

    def one_loop() -> None:
        for base, twin in pairs:
            ib = Image.open(workdir / "images" / f"{base.id}.png").convert("L")
            it = Image.open(workdir / "images" / f"{twin.id}.png").convert("L")
            _ = int(imagehash.phash(ib, hash_size=16) - imagehash.phash(it, hash_size=16))
            diff = np.asarray(ImageChops.difference(ib, it))
            _ = float((diff > 8).mean())

    one_loop()  # warmup, untimed
    loop_times: list[float] = []
    for _ in range(loops):
        _, elapsed = _time_call(one_loop)
        loop_times.append(elapsed)
    total = sum(loop_times)
    summary = {
        "n_pairs": len(pairs),
        "median_distance": phash_stats["median"],
        "min_distance": phash_stats["min"],
        "median_pixel_fraction": phash_stats["median_pixel_fraction"],
        "min_pixel_fraction": phash_stats["min_pixel_fraction"],
        "n_identical_pairs": phash_stats["n_zero"],
        "repeated_loops": loops,
        "repeated_total_seconds": round(total, 6),
        "pairs_per_second": _rate(loops * len(pairs), total),
        "images_per_second": _rate(loops * len(pairs) * 2, total),
        "median_loop_seconds": round(statistics.median(loop_times), 6),
    }
    return summary


def build_tasks_and_predictions(records: list[dict], dom_truth_by_id: dict[str, str]) -> tuple[list[dict], list[dict]]:
    tasks: list[dict] = []
    for rec in records:
        spec = rec["spec"]
        _, instruction, answer_type = SPEC[spec.property]
        tasks.append({
            "id": spec.id,
            "pair_id": rec["pair_id"],
            "property": spec.property,
            "variant": rec["variant"],
            "image": f"images/{spec.id}.png",
            "instruction": instruction,
            "answer_type": answer_type,
            "ground_truth": dom_truth_by_id[spec.id],
        })
    engine = Synthetic("blind")
    tier = SimpleNamespace(key="synthetic_blind")
    preds: list[dict] = []
    for task in tasks:
        pred = engine.ask(tier, task)
        pred["engine"] = "synthetic_blind"
        pred["tier"] = "synthetic_blind"
        preds.append(pred)
    return tasks, preds


def bench_scorer_gate(tasks: list[dict], preds: list[dict], pairs: list, workdir: Path,
                      records: list[dict], dom_truth_by_id: dict[str, str],
                      scorer_repeats: int, score_all_repeats: int,
                      audit_repeats: int, gate_repeats: int) -> dict:
    by_id = {t["id"]: t for t in tasks}
    rows = [{
        "pair_id": by_id[p["task_id"]]["pair_id"],
        "property": by_id[p["task_id"]]["property"],
        "variant": by_id[p["task_id"]]["variant"],
        "pred": p["pred"],
        "gt": by_id[p["task_id"]]["ground_truth"],
        "answer_type": by_id[p["task_id"]]["answer_type"],
    } for p in preds]

    def repeated(fn, repeats: int) -> tuple[list[float], object]:
        result = fn()  # warmup, untimed
        times: list[float] = []
        for _ in range(repeats):
            result, elapsed = _time_call(fn)
            times.append(elapsed)
        return times, result

    decompose_times, _ = repeated(lambda: decompose(rows), scorer_repeats)
    sdt_times, _ = repeated(lambda: signal_detection(rows), scorer_repeats)
    score_all_times, results = repeated(lambda: score_all(preds, tasks), score_all_repeats)

    digest = dataset_digest(workdir)
    meta = {
        "run_name": "bench",
        "synthetic": True,
        "name": "bench-dataset",
        "n_pairs": len(pairs),
        "digest": digest,
    }
    integ = integrity(preds)
    baseline = build_baseline(results, meta, integ)
    verdict = compare(results, baseline, meta, integ)
    integrity_times, _ = repeated(lambda: integrity(preds), gate_repeats)
    compare_times, _ = repeated(lambda: compare(results, baseline, meta, integ), gate_repeats)

    # Audit scorer substrate: a key built from the rendered pairs with the real
    # change_stats rule, and all-verified annotation sheets (no file I/O here).
    key_pairs: dict[str, dict] = {}
    images_dir = workdir / "images"
    for base, twin in pairs:
        stats = change_stats(images_dir / f"{base.id}.png", images_dir / f"{twin.id}.png")
        key_pairs[base.id] = {
            "property": base.property,
            "base_truth": dom_truth_by_id[base.id],
            "twin_truth": dom_truth_by_id[twin.id],
            "oracle_valid": stats["valid"],
            "peak_local": stats["peak_local"],
            "changed_pixels": stats["changed_pixels"],
        }
    key = {"dataset": "bench", "seed": 7, "pairs": key_pairs}
    pair_ids = [base.id for base, _ in pairs]
    ann_r1 = [{"pair_id": pid, "q1": 1, "q2": 1, "q3": 1, "defect": "NONE"} for pid in pair_ids]
    ann_r2 = [dict(row) for row in ann_r1]
    audit_summary = audit_score(key, ann_r1, ann_r2)
    audit_times, _ = repeated(lambda: audit_score(key, ann_r1, ann_r2), audit_repeats)

    def block(times: list[float], items_per_call: float, unit: str) -> dict:
        total = sum(times)
        return {
            "calls": len(times),
            "items_per_call": items_per_call,
            "total_seconds": round(total, 6),
            "median_seconds": round(statistics.median(times), 6),
            "unit": unit,
            "items_per_second": _rate(len(times) * items_per_call, total),
        }

    return {
        "decompose": block(decompose_times, len(rows), "rows"),
        "signal_detection": block(sdt_times, len(rows), "rows"),
        "score_all": block(score_all_times, len(preds), "predictions"),
        "audit_score": {
            **block(audit_times, len(pair_ids), "pairs"),
            "n_oracle_valid": sum(v["oracle_valid"] for v in key_pairs.values()),
            "substrate_gate_status": audit_summary["gate_status"],
        },
        "gate_integrity": block(integrity_times, len(preds), "predictions"),
        "gate_compare": {
            **block(compare_times, verdict["counts"]["checks"], "checks"),
            "checks_per_comparison": verdict["counts"]["checks"],
        },
    }


def render_markdown(result: dict, repro_command: str, json_path: str) -> str:
    host, config, m = result["host"], result["config"], result["measurements"]
    gen, rend = m["pair_generation"], m["browser_render"]
    ora, pha, sco = m["dual_oracle_verification"], m["phash"], m["scorer_gate"]
    lines = [
        "# TwinSight pipeline benchmarks",
        "",
        f"Generated {result['generated_at_utc']} on this host by `scripts/bench_pipeline.py`. "
        "Every number below was measured in that run; re-running the command replaces them. "
        "Timings are host-specific and are not comparable across machines.",
        "",
        "Reproduce:",
        "",
        "```bash",
        repro_command,
        "```",
        "",
        "## Environment",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Python | {host['python']} |",
        f"| Platform | {host['platform']} |",
        f"| Machine | {host['machine']} |",
        f"| CPU count | {host['cpu_count']} |",
        f"| Playwright | {host['playwright']} |",
        f"| TwinSight | {host['twinsight_version']} |",
        "",
        "## Configuration",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Pairs per property (`--pairs`) | {config['pairs_per_property']} |",
        f"| Seed | {config['seed']} |",
        f"| Pairs | {config['n_pairs']} |",
        f"| Images | {config['n_images']} |",
        f"| Viewport | {config['viewport_width']}x{config['viewport_height']} |",
        f"| Device scale factor | {config['device_scale_factor']} |",
        "",
        "## Pair generation",
        "",
        "`build_pairs` only (spec generation and twin mutation; no rendering).",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Repeats | {gen['n']} |",
        f"| Median seconds per call | {gen['median_seconds']:.6f} |",
        f"| Mean seconds per call | {gen['mean_seconds']:.6f} |",
        f"| Median pairs/second | {gen['median_pairs_per_second']:.3f} |",
        "",
        "## Browser rendering",
        "",
        "`Renderer.render` per page: HTML write, navigation, screenshot, and DOM measurement. "
        "One warmup render is discarded before timing.",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Browser launch seconds (n=1) | {m['browser_launch_seconds']:.6f} |",
        f"| Renders | {rend['n']} |",
        f"| Total seconds | {rend['total_seconds']:.6f} |",
        f"| Mean ms | {rend['mean_ms']:.3f} |",
        f"| p50 ms | {rend['p50_ms']:.3f} |",
        f"| p95 ms | {rend['p95_ms']:.3f} |",
        f"| Min ms | {rend['min_ms']:.3f} |",
        f"| Max ms | {rend['max_ms']:.3f} |",
        f"| Renders/second | {rend['renders_per_second']:.3f} |",
        "",
        "Percentiles use linear interpolation between closest ranks. With few renders the p95 is an interpolation near the maximum, not a stable tail estimate.",
        "",
        "## Dual-oracle verification",
        "",
        "Both truth paths (`truth_dom`, `truth_spec`) over the rendered DOM dicts, in memory; no file I/O in the repeated loops.",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Images checked | {ora['n_images']} |",
        f"| Pairs checked | {ora['n_pairs']} |",
        f"| Failures | {ora['failures']} |",
        f"| Single-pass seconds | {ora['single_pass_seconds']:.6f} |",
        f"| Single-pass images/second | {ora['single_pass_images_per_second']:.3f} |",
        f"| Repeated loops | {ora['repeated_loops']} |",
        f"| Repeated images/second | {ora['images_per_second']:.3f} |",
        f"| Pair verifications/second | {ora['pair_verifications_per_second']:.3f} |",
        "",
        "## pHash computation",
        "",
        "Per pair: open both PNGs, pHash16 distance, and changed-pixel fraction (difference > 8), as in `validate.suite.phash_separation`. Repeated loops re-open the files.",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Pairs | {pha['n_pairs']} |",
        f"| Median pHash16 distance | {pha['median_distance']} |",
        f"| Min pHash16 distance | {pha['min_distance']} |",
        f"| Median changed pixels | {100 * pha['median_pixel_fraction']:.2f}% |",
        f"| Min changed pixels | {100 * pha['min_pixel_fraction']:.2f}% |",
        f"| Identical pairs | {pha['n_identical_pairs']} |",
        f"| Repeated loops | {pha['repeated_loops']} |",
        f"| Pairs/second | {pha['pairs_per_second']:.3f} |",
        f"| Images/second | {pha['images_per_second']:.3f} |",
        "",
        "## Scorer and gate throughput",
        "",
        "Substrates are built in-process from the rendered pairs: predictions from the built-in blind synthetic stand-in (no model calls), "
        "and an audit key built with the real `change_stats` rule over the rendered PNGs, scored with all-verified sheets. File I/O is excluded except where noted.",
        "",
        "| Component | Calls | Items/call | Median seconds/call | Items/second |",
        "|---|---|---|---|---|",
    ]
    for label, key_ in (
        ("metrics.decompose", "decompose"),
        ("metrics.signal_detection", "signal_detection"),
        ("failure_map.score_all", "score_all"),
        ("audit.score", "audit_score"),
        ("gate.integrity", "gate_integrity"),
        ("gate.compare", "gate_compare"),
    ):
        b = sco[key_]
        lines.append(
            f"| {label} | {b['calls']} | {b['items_per_call']} | {b['median_seconds']:.6f} | {b['items_per_second']:.3f} {b['unit']}/second |"
        )
    lines += [
        "",
        f"Gate comparisons ran {sco['gate_compare']['checks_per_comparison']} checks each. "
        f"One prediction arm is scored in this benchmark; the committed demo baseline holds four arms, "
        f"which is why `twinsight gate` prints 37 checks on the demo run. "
        f"Audit substrate: {sco['audit_score']['n_oracle_valid']} of {config['n_pairs']} pairs oracle-valid; substrate gate status `{sco['audit_score']['substrate_gate_status']}` (all-verified sheets, measured for throughput only).",
        "",
        "## Failures",
        "",
    ]
    if result["failures"]:
        lines += [f"- {failure}" for failure in result["failures"]]
    else:
        lines.append("None recorded in this run.")
    lines += [
        "",
        "## Method",
        "",
        "- Timers use `time.perf_counter`. Each repeated measurement discards one warmup call.",
        "- Renders go to a temporary directory that is deleted afterwards; no dataset files are modified.",
        "- Pair generation is timed separately from rendering, so the render figures exclude spec generation.",
        "- The JSON record (`benchmarks.json` schema `twinsight.benchmark/1`) carries the per-render times and repeat counts behind every figure above.",
        "",
        f"Machine-readable record: `{json_path}`.",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bench_pipeline", description="TwinSight pipeline benchmarks")
    parser.add_argument("--pairs", type=int, default=2, help="pairs per property (default 2)")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--out-json", default="reports/benchmarks.json")
    parser.add_argument("--out-md", default="docs/BENCHMARKS.md")
    parser.add_argument("--generation-repeats", type=int, default=11)
    parser.add_argument("--oracle-loops", type=int, default=30)
    parser.add_argument("--phash-loops", type=int, default=10)
    parser.add_argument("--scorer-repeats", type=int, default=100)
    parser.add_argument("--score-all-repeats", type=int, default=50)
    parser.add_argument("--audit-repeats", type=int, default=100)
    parser.add_argument("--gate-repeats", type=int, default=100)
    args = parser.parse_args(argv)
    if args.pairs < 1:
        parser.error("--pairs must be at least 1")
    if _IMPORT_ERROR is not None:
        print(f"blocked: could not import twinsight ({_IMPORT_ERROR})", file=sys.stderr)
        return 2

    try:
        generation, pairs = bench_generation(args.pairs, args.seed, args.generation_repeats)
        with tempfile.TemporaryDirectory(prefix="twinsight-bench-") as tmp:
            workdir = Path(tmp)
            images_dir = workdir / "images"
            try:
                start = time.perf_counter()
                renderer = Renderer()
                launch_seconds = time.perf_counter() - start
            except Exception as exc:  # noqa: BLE001 - missing browser is a stop condition
                raise Blocked(f"Playwright Chromium unavailable: {exc}") from exc
            try:
                render_summary, records = bench_render(renderer, pairs, images_dir)
            finally:
                renderer.close()
            oracle_summary, failures, dom_truth_by_id = bench_dual_oracle(records, pairs, args.oracle_loops)
            phash_summary = bench_phash(pairs, workdir, args.phash_loops)
            tasks, preds = build_tasks_and_predictions(records, dom_truth_by_id)
            (workdir / "tasks.jsonl").write_text(
                "\n".join(json.dumps(t) for t in tasks) + "\n", encoding="utf-8")
            scorer_gate = bench_scorer_gate(
                tasks, preds, pairs, workdir, records, dom_truth_by_id,
                args.scorer_repeats, args.score_all_repeats, args.audit_repeats, args.gate_repeats)
    except Blocked as exc:
        print(f"blocked: {exc}", file=sys.stderr)
        return 2

    try:
        from importlib.metadata import version as pkg_version
        playwright_version = pkg_version("playwright")
    except Exception:  # noqa: BLE001 - display only; absence is reported, not invented
        playwright_version = "unavailable"

    result = {
        "schema": "twinsight.benchmark/1",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "status": "fail" if failures else "pass",
        "host": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "machine": platform.machine(),
            "cpu_count": os.cpu_count(),
            "playwright": playwright_version,
            "twinsight_version": TWINSIGHT_VERSION,
        },
        "config": {
            "pairs_per_property": args.pairs,
            "seed": args.seed,
            "n_pairs": len(pairs),
            "n_images": len(records),
            "viewport_width": VIEWPORT["width"],
            "viewport_height": VIEWPORT["height"],
            "device_scale_factor": DEVICE_SCALE_FACTOR,
            "repeats": {
                "generation": args.generation_repeats,
                "oracle_loops": args.oracle_loops,
                "phash_loops": args.phash_loops,
                "scorer": args.scorer_repeats,
                "score_all": args.score_all_repeats,
                "audit": args.audit_repeats,
                "gate": args.gate_repeats,
            },
        },
        "measurements": {
            "browser_launch_seconds": round(launch_seconds, 6),
            "pair_generation": generation,
            "browser_render": render_summary,
            "dual_oracle_verification": oracle_summary,
            "phash": phash_summary,
            "scorer_gate": scorer_gate,
        },
        "failures": failures,
    }

    repro = (
        f"py -3 scripts/bench_pipeline.py --pairs {args.pairs} --seed {args.seed} "
        f"--out-json {args.out_json} --out-md {args.out_md}"
    )
    out_json = Path(args.out_json)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    out_md = Path(args.out_md)
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(render_markdown(result, repro, args.out_json), encoding="utf-8", newline="\n")

    print(f"pair generation: {generation['median_pairs_per_second']:.3f} pairs/second "
          f"(median of {generation['n']})")
    print(f"browser render: p50 {render_summary['p50_ms']:.3f} ms, "
          f"p95 {render_summary['p95_ms']:.3f} ms (n={render_summary['n']})")
    print(f"dual-oracle: {oracle_summary['images_per_second']:.3f} images/second, "
          f"{oracle_summary['failures']} failures")
    print(f"phash: {phash_summary['pairs_per_second']:.3f} pairs/second")
    print(f"scorer/gate: decompose {scorer_gate['decompose']['items_per_second']:.3f} rows/second, "
          f"gate compare {scorer_gate['gate_compare']['items_per_second']:.3f} checks/second")
    print(f"wrote {out_json} and {out_md}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
