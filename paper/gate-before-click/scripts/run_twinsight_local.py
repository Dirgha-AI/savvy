#!/usr/bin/env python3
"""Run TwinSight paired-render evaluation against local OpenAI-compatible models.

The OpenRouter runner (``twinsight run``) needs an API key; the Gate Before
Click GPU experiment serves local BF16 checkpoints with vLLM and evaluates them
through the same prompt, parser, cache and scoring code.

Two steps:

  run      evaluate one served model over the dataset (or a stratified subset),
           writing predictions-<key>.jsonl and meta-<key>.json in the run dir
  assemble merge every model's predictions, score with twinsight's
           failure_map.score_all, write the failure map and export a
           savvy.paper_receipt/1 JSON receipt

Usage (on the GPU box, with vLLM serving on port 8000):

  python run_twinsight_local.py run --endpoint http://127.0.0.1:8000/v1 \
      --model-key qwen3_vl_4b_instruct --served-name qwen3-vl-4b \
      --dataset packages/savvy-twinsight/datasets/twinsight-v0.3 \
      --run-dir /data/paper/twinsight-local
  python run_twinsight_local.py assemble \
      --dataset packages/savvy-twinsight/datasets/twinsight-v0.3 \
      --run-dir /data/paper/twinsight-local \
      --out paper/gate-before-click/receipts/twinsight-local.json
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import platform
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def find_repo(start: Path) -> Path:
    for p in [start, *start.parents]:
        if (p / "packages" / "savvy-twinsight" / "src" / "twinsight").is_dir():
            return p
    raise SystemExit("repo root not found (looked for packages/savvy-twinsight)")


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def git_head(root: Path) -> str:
    p = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                       text=True, capture_output=True)
    return p.stdout.strip()


def cpu_model() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor()


def host_info() -> dict:
    return {
        "cpu_count": __import__("os").cpu_count(),
        "cpu_model": cpu_model(),
        "platform": platform.platform(),
        "python": platform.python_version(),
    }


class LocalHTTPError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class _Response:
    def __init__(self, payload: dict):
        self._payload = payload

    def model_dump(self) -> dict:
        return self._payload


class _Completions:
    def __init__(self, endpoint: str, api_key: str, timeout: float):
        self.endpoint = endpoint.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def create(self, **body):
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"{self.endpoint}/chat/completions", data=data,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.api_key}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return _Response(json.loads(resp.read().decode("utf-8")))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            raise LocalHTTPError(f"HTTP {exc.code}: {detail}", exc.code) from exc
        except Exception as exc:  # noqa: BLE001
            raise LocalHTTPError(f"transport error: {exc}") from exc


class _Chat:
    def __init__(self, completions: _Completions):
        self.completions = completions


class LocalClient:
    """Minimal shim exposing the OpenAI client surface Runner._post uses."""

    def __init__(self, endpoint: str, api_key: str = "local", timeout: float = 180.0):
        self.chat = _Chat(_Completions(endpoint, api_key, timeout))


def list_models(endpoint: str, timeout: float = 15.0) -> list[str]:
    url = endpoint.rstrip("/") + "/models"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return [m.get("id") for m in data.get("data", []) if m.get("id")]


def load_tasks(ds_dir: Path) -> list[dict]:
    path = ds_dir / "tasks.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def prompt_digest(tasks: list[dict]) -> str:
    from twinsight.runner.prompts import build_prompt

    h = hashlib.sha256()
    for task in tasks:
        h.update(task["id"].encode("utf-8"))
        h.update(b"\0")
        h.update(build_prompt(task).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def cmd_run(args) -> int:
    repo = find_repo(Path(__file__).resolve())
    ts_src = repo / "packages" / "savvy-twinsight" / "src"
    if str(ts_src) not in sys.path:
        sys.path.insert(0, str(ts_src))
    from twinsight.runner.client import (DEFAULT_MAX_TOKENS, Runner, Tier,
                                         error_record, stratified_limit)

    ds_dir = Path(args.dataset).resolve()
    run_dir = Path(args.run_dir).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    tasks = load_tasks(ds_dir)
    selected = stratified_limit(tasks, args.limit, seed=args.seed)
    served = args.served_name
    if not served:
        models = list_models(args.endpoint, timeout=args.timeout)
        if not models:
            raise SystemExit(f"no models reported by {args.endpoint}/models")
        served = models[0]
    tier = Tier(
        key=args.model_key,
        model=served,
        provider_tag="local",
        provider_slug="",
        supports_temperature=True,
        note=args.note or f"local OpenAI-compatible endpoint {args.endpoint}",
    )
    runner = Runner(
        cache_dir=run_dir / "cache",
        api_key="local",
        timeout=args.timeout,
        retries=args.retries,
        client_factory=lambda: LocalClient(args.endpoint, timeout=args.timeout),
        dataset_dir=ds_dir,
        max_tokens=args.max_tokens or DEFAULT_MAX_TOKENS,
        retry_sleep=args.retry_sleep,
    )
    started = utc_now()
    t0 = time.time()
    preds: list[dict] = []
    n_errors = 0
    latencies: list[int] = []
    finish_reasons: dict[str, int] = {}
    for i, task in enumerate(selected, 1):
        try:
            rec = runner.ask(tier, task)
        except Exception as exc:  # noqa: BLE001
            n_errors += 1
            rec = error_record(tier, task, exc, args.max_tokens or DEFAULT_MAX_TOKENS)
            print(f"  ERROR {args.model_key} {task['id']}: {exc}", flush=True)
        rec["engine"] = args.model_key
        rec["tier"] = args.model_key
        preds.append(rec)
        if rec.get("latency_ms"):
            latencies.append(int(rec["latency_ms"]))
        fr = str(rec.get("finish_reason"))
        finish_reasons[fr] = finish_reasons.get(fr, 0) + 1
        if i % 25 == 0 or i == len(selected):
            print(f"  {args.model_key}: {i}/{len(selected)}", flush=True)

    pred_path = run_dir / f"predictions-{args.model_key}.jsonl"
    pred_path.write_text("\n".join(json.dumps(p) for p in preds) + "\n", encoding="utf-8")
    lat_sorted = sorted(latencies)

    def pct(values: list[int], q: float) -> int:
        if not values:
            return 0
        idx = min(len(values) - 1, max(0, int(round(q * (len(values) - 1)))))
        return int(values[idx])

    meta = {
        "schema": "savvy.twinsight_local_run/1",
        "model_key": args.model_key,
        "served_name": served,
        "endpoint": args.endpoint,
        "dataset": str(ds_dir),
        "n_tasks": len(selected),
        "limit_pairs_per_property": args.limit,
        "seed": args.seed,
        "max_tokens": args.max_tokens or DEFAULT_MAX_TOKENS,
        "temperature": 0,
        "sampling_seed": 7,
        "prompt_sha256": prompt_digest(selected),
        "started_utc": started,
        "finished_utc": utc_now(),
        "wall_s": round(time.time() - t0, 1),
        "n_calls_this_process": runner.calls,
        "n_errors": n_errors,
        "cache_hits": sum(1 for p in preds if p.get("cached")),
        "unparseable": sum(1 for p in preds if p.get("pred") == "unparseable"),
        "finish_reasons": finish_reasons,
        "latency_ms": {
            "mean": round(sum(lat_sorted) / len(lat_sorted), 1) if lat_sorted else 0,
            "p50": pct(lat_sorted, 0.5),
            "p95": pct(lat_sorted, 0.95),
            "max": lat_sorted[-1] if lat_sorted else 0,
        },
        "host": host_info(),
        "git_head": git_head(repo),
    }
    (run_dir / f"meta-{args.model_key}.json").write_text(
        json.dumps(meta, indent=2, sort_keys=True), encoding="utf-8")
    print(f"{len(preds)} predictions -> {pred_path}")
    print(json.dumps({k: meta[k] for k in ("model_key", "served_name", "n_tasks",
                                           "n_errors", "unparseable", "latency_ms",
                                           "wall_s")}, indent=2))
    return 0


def mcnemar_exact(b: int, c: int) -> float:
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(__import__("math").comb(n, i) for i in range(k + 1)) / (2 ** n)
    return min(1.0, 2 * tail)


def cmd_assemble(args) -> int:
    repo = find_repo(Path(__file__).resolve())
    ts_src = repo / "packages" / "savvy-twinsight" / "src"
    if str(ts_src) not in sys.path:
        sys.path.insert(0, str(ts_src))
    from twinsight.report import failure_map
    from twinsight.score.metrics import is_correct

    ds_dir = Path(args.dataset).resolve()
    run_dir = Path(args.run_dir).resolve()
    tasks = load_tasks(ds_dir)
    task_meta = {t["id"]: t for t in tasks}
    ds_meta = json.loads((ds_dir / "dataset.json").read_text(encoding="utf-8"))

    pred_files = sorted(run_dir.glob("predictions-*.jsonl"))
    if not pred_files:
        raise SystemExit(f"no predictions-*.jsonl in {run_dir}")
    keys: list[str] = []
    preds: list[dict] = []
    metas: dict[str, dict] = {}
    for path in pred_files:
        key = path.stem[len("predictions-"):]
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
        for row in rows:
            row["engine"] = key
            row["tier"] = key
        preds.extend(rows)
        keys.append(key)
        meta_path = run_dir / f"meta-{key}.json"
        metas[key] = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}

    # Predictions in canonical task order then model order.
    order = {t["id"]: i for i, t in enumerate(tasks)}
    preds.sort(key=lambda p: (keys.index(p["tier"]), order.get(p["task_id"], 10**9)))
    (run_dir / "predictions.jsonl").write_text(
        "\n".join(json.dumps(p) for p in preds) + "\n", encoding="utf-8")

    results = failure_map.score_all(preds, tasks)
    report_meta = dict(ds_meta)
    report_meta.update({
        "run_name": run_dir.name,
        "synthetic": False,
        "models": keys,
        "properties": ds_meta.get("properties", []),
        "n_images": ds_meta.get("n_images", len(tasks)),
        "n_pairs": ds_meta.get("n_pairs", len(tasks) // 2),
    })
    report_dir = run_dir / "report"
    failure_map.write(results, report_dir, report_meta)

    # Paired comparison between model pair accuracies (grounded on both frames).
    grounded: dict[str, dict[str, bool]] = {}
    by_pair: dict[str, dict[str, dict[str, bool]]] = {}
    for p in preds:
        t = task_meta[p["task_id"]]
        ok = is_correct(p["pred"], t["ground_truth"], t["answer_type"])
        by_pair.setdefault(p["tier"], {}).setdefault(t["pair_id"], {})[t["variant"]] = ok
    for key in keys:
        grounded[key] = {pid: bool(v.get("base")) and bool(v.get("twin"))
                         for pid, v in by_pair.get(key, {}).items()}
    paired = {}
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            both = only_a = only_b = neither = 0
            for pid in sorted(set(grounded[a]) & set(grounded[b])):
                ga, gb = grounded[a][pid], grounded[b][pid]
                if ga and gb:
                    both += 1
                elif ga:
                    only_a += 1
                elif gb:
                    only_b += 1
                else:
                    neither += 1
            paired[f"{a}__vs__{b}"] = {
                "pairs": both + only_a + only_b + neither,
                "both": both, "a_only": only_a, "b_only": only_b, "neither": neither,
                "mcnemar_exact_p": mcnemar_exact(only_a, only_b),
            }

    def cell_dict(cell) -> dict:
        return {
            "n_pairs": cell.n_pairs,
            "grounded": cell.grounded,
            "pair_accuracy": round(cell.pair_accuracy, 4),
            "pair_ci": [round(cell.pair_ci[0], 4), round(cell.pair_ci[1], 4)],
            "base_correct": cell.base_correct,
            "base_accuracy": round(cell.base_correct / cell.n_pairs, 4) if cell.n_pairs else 0.0,
            "base_ci": [round(cell.base_ci[0], 4), round(cell.base_ci[1], 4)],
            "twin_correct": cell.twin_correct,
            "twin_accuracy": round(cell.twin_correct / cell.n_pairs, 4) if cell.n_pairs else 0.0,
            "twin_ci": [round(cell.twin_ci[0], 4), round(cell.twin_ci[1], 4)],
            "prior_guess": cell.prior_guess,
            "anti_prior": cell.anti_prior,
            "blind_fail": cell.blind_fail,
            "mcnemar_p": round(cell.mcnemar_p, 6),
        }

    models_out: dict[str, dict] = {}
    all_unparseable = 0
    all_preds = 0
    for key in keys:
        res = results[key]
        rows = [p for p in preds if p["tier"] == key]
        n = len(rows)
        unp = sum(1 for p in rows if p.get("pred") == "unparseable")
        errs = sum(1 for p in rows if p.get("finish_reason") == "error")
        all_unparseable += unp
        all_preds += n
        lat = sorted(int(p["latency_ms"]) for p in rows if p.get("latency_ms"))

        def pct(values: list[int], q: float) -> int:
            if not values:
                return 0
            idx = min(len(values) - 1, max(0, int(round(q * (len(values) - 1)))))
            return values[idx]

        fr: dict[str, int] = {}
        for p in rows:
            k = str(p.get("finish_reason"))
            fr[k] = fr.get(k, 0) + 1
        overall = res["overall"]
        models_out[key] = {
            "served_model": metas.get(key, {}).get("served_name"),
            "endpoint": metas.get(key, {}).get("endpoint"),
            "overall": cell_dict(overall),
            "per_property": {prop: cell_dict(c) for prop, c in res["per_property"].items()},
            "ablation": res["ablation"],
            "sdt": res.get("sdt"),
            "guardrails": res["guardrails"],
            "unable": res.get("unable"),
            "integrity": {
                "n_predictions": n,
                "unparseable": unp,
                "unparseable_rate": round(unp / n, 4) if n else 0.0,
                "errors": errs,
                "error_rate": round(errs / n, 4) if n else 0.0,
                "finish_reasons": fr,
                "served_models": sorted({str(p.get("served_model")) for p in rows}),
                "latency_ms": {
                    "mean": round(sum(lat) / len(lat), 1) if lat else 0,
                    "p50": pct(lat, 0.5),
                    "p95": pct(lat, 0.95),
                    "max": lat[-1] if lat else 0,
                },
            },
        }

    receipt = {
        "schema": "savvy.paper_receipt/1",
        "experiment": "twinsight-local",
        "generated_at": utc_now(),
        "commit": git_head(repo),
        "host": host_info(),
        "commands": [
            "python paper/gate-before-click/scripts/run_twinsight_local.py run "
            "--endpoint <vllm-url>/v1 --model-key <key> --served-name <served> "
            "--dataset packages/savvy-twinsight/datasets/twinsight-v0.3 --run-dir <run-dir>",
            "python paper/gate-before-click/scripts/run_twinsight_local.py assemble "
            "--dataset packages/savvy-twinsight/datasets/twinsight-v0.3 "
            "--run-dir <run-dir> --out paper/gate-before-click/receipts/twinsight-local.json",
        ],
        "data": {
            "dataset": {
                "name": ds_meta.get("name"),
                "digest": ds_meta.get("digest"),
                "n_pairs": ds_meta.get("n_pairs"),
                "n_images": ds_meta.get("n_images"),
                "properties": ds_meta.get("properties"),
                "viewport": ds_meta.get("viewport"),
                "licence": ds_meta.get("licence"),
            },
            "protocol": {
                "prompt": "twinsight.runner.prompts.build_prompt",
                "answer_parser": "twinsight.runner.prompts.parse_answer(answer_type)",
                "scoring": "twinsight.report.failure_map.score_all (pair accuracy requires both frames correct; Wilson 95% CI; exact McNemar)",
                "temperature": 0,
                "sampling_seed": 7,
                "max_tokens": sorted({int(m.get("max_tokens", 0)) for m in metas.values()}),
                "prompt_sha256_by_model": {k: metas.get(k, {}).get("prompt_sha256") for k in keys},
            },
            "models": models_out,
            "paired_comparisons": paired,
            "integrity": {
                "n_predictions": all_preds,
                "expected_predictions": len(keys) * len(tasks),
                "unparseable": all_unparseable,
                "unparseable_rate": round(all_unparseable / all_preds, 4) if all_preds else 0.0,
                "served_calls": all_preds,
                "complete": all_preds == len(keys) * len(tasks),
            },
            "run_dir": str(run_dir),
        },
    }
    out_path = Path(args.out) if args.out else repo / "paper" / "gate-before-click" / "receipts" / "twinsight-local.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"receipt -> {out_path}")
    for key in keys:
        o = models_out[key]["overall"]
        print(f"  {key}: pair {o['pair_accuracy']:.4f} (base {o['base_accuracy']:.4f}, "
              f"twin {o['twin_accuracy']:.4f}, n={o['n_pairs']})")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--endpoint", required=True)
    run.add_argument("--model-key", required=True)
    run.add_argument("--served-name", default=None)
    run.add_argument("--note", default="")
    run.add_argument("--dataset", default="packages/savvy-twinsight/datasets/twinsight-v0.3")
    run.add_argument("--run-dir", required=True)
    run.add_argument("--limit", type=int, default=None,
                     help="pairs per property (stratified, seed 7); omit for all 240 pairs")
    run.add_argument("--seed", type=int, default=7)
    run.add_argument("--max-tokens", type=int, default=1024)
    run.add_argument("--timeout", type=float, default=180.0)
    run.add_argument("--retries", type=int, default=3)
    run.add_argument("--retry-sleep", type=float, default=1.0)
    run.set_defaults(func=cmd_run)
    asm = sub.add_parser("assemble")
    asm.add_argument("--dataset", default="packages/savvy-twinsight/datasets/twinsight-v0.3")
    asm.add_argument("--run-dir", required=True)
    asm.add_argument("--out", default=None)
    asm.set_defaults(func=cmd_assemble)
    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
