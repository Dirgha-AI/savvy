"""Regression gate.

Compares a run against a recorded baseline and refuses the merge when a model
gets worse, when coverage shrinks, when the dataset changes underneath the
numbers, or when the run itself looks untrustworthy (serving drift, parse
failures, empty usage).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

SCHEMA = "twinsight.gate/1"


def dataset_digest(root: Path) -> str:
    """Stable digest over the task rows and the pixels they point at."""
    root = Path(root)
    h = hashlib.sha256()
    h.update((root / "tasks.jsonl").read_bytes())
    images = sorted(p for p in (root / "images").glob("*.png"))
    for p in images:
        h.update(p.name.encode())
        h.update(hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()[:32]


def _model_slug(name) -> str:
    """Serving providers echo the model back with optional routing decorations such as
    ':free' or ':nitro'. Compare the model identifier itself — vendor and model — with
    only those decorations stripped, so a substituted model is caught even when it
    shares a name tail with the one that was requested."""
    return str(name).strip().lower().split(":")[0]


def _engine_key(p: dict) -> str | None:
    for field in ("engine", "tier", "served_model", "requested_model"):
        value = p.get(field)
        if value:
            return str(value)
    return None


def _is_control_engine(key: str) -> bool:
    return key == "control" or key.startswith("control_")


def _per_engine_rates(predictions: list[dict]) -> dict:
    """Worst-case rates per served, non-control engine.

    The pooled ``unparseable_rate``/``error_rate`` over every prediction (controls
    included) dilute a live model's failures: 2 failures in 10 served calls are
    20% for that engine but 2% pooled over 90 clean control rows. This groups by
    engine/tier (falling back to the served/requested model), drops control arms,
    and -- when any row records a ``served_model`` -- keeps only engines that were
    actually served. When no row records a served model (the synthetic demo and
    minimal records), labelled non-control engines are used instead, so the demo
    still gets a per-engine rate rather than silently losing the signal. Engines
    with no usable label fall back to the pooled rate in :func:`compare`.
    """
    groups: dict[str, list[dict]] = {}
    for p in predictions:
        key = _engine_key(p)
        if key is None or _is_control_engine(key):
            continue
        groups.setdefault(key, []).append(p)
    if not groups:
        return {}
    served = {k for k, rows in groups.items()
              if any(r.get("served_model") for r in rows)}
    eligible = served or set(groups)
    rates = {}
    for key in sorted(eligible):
        rows = groups[key]
        rates[key] = {
            "n": len(rows),
            "unparseable_rate": round(
                sum(1 for r in rows if r.get("pred") == "unparseable") / len(rows), 4),
            "error_rate": round(
                sum(1 for r in rows if r.get("finish_reason") == "error") / len(rows), 4),
        }
    return rates


def _worst(per_engine: dict, field: str) -> tuple[float | None, str | None]:
    worst_rate, worst_engine = None, None
    for engine in sorted(per_engine):          # sorted: deterministic tie-break
        rate = per_engine[engine][field]
        if worst_rate is None or rate > worst_rate:
            worst_rate, worst_engine = rate, engine
    return worst_rate, worst_engine


def integrity(predictions: list[dict]) -> dict:
    n = len(predictions)
    if not n:
        return {"n": 0, "unparseable_rate": 0.0, "error_rate": 0.0, "served_calls": 0,
                "served_drift": 0, "missing_usage": 0, "cache_hit_rate": 0.0,
                "per_engine": {}, "worst_unparseable_rate": None,
                "worst_unparseable_engine": None, "worst_error_rate": None,
                "worst_error_engine": None}
    unparseable = sum(1 for p in predictions if p.get("pred") == "unparseable")
    errors = sum(1 for p in predictions if p.get("finish_reason") == "error")
    real = [p for p in predictions if p.get("served_model")]
    drifted = [
        p for p in real
        if p.get("requested_model")
        and _model_slug(p["served_model"]) != _model_slug(p["requested_model"])
    ]
    no_usage = sum(1 for p in real if not p.get("usage"))
    per_engine = _per_engine_rates(predictions)
    worst_unparseable, worst_unparseable_engine = _worst(per_engine, "unparseable_rate")
    worst_error, worst_error_engine = _worst(per_engine, "error_rate")
    return {
        "n": n,
        "unparseable_rate": round(unparseable / n, 4),
        "error_rate": round(errors / n, 4),
        "served_calls": len(real),
        "served_drift": len(drifted),
        "missing_usage": no_usage,
        "cache_hit_rate": round(sum(1 for p in predictions if p.get("cached")) / n, 4),
        "per_engine": per_engine,
        "worst_unparseable_rate": worst_unparseable,
        "worst_unparseable_engine": worst_unparseable_engine,
        "worst_error_rate": worst_error,
        "worst_error_engine": worst_error_engine,
    }


def build_baseline(results: dict, meta: dict, integ: dict) -> dict:
    models = {}
    for name, res in results.items():
        overall = res["overall"]
        models[name] = {
            "pair_accuracy": round(overall.pair_accuracy, 4),
            "base_accuracy": round(overall.base_correct / max(overall.n_pairs, 1), 4),
            "twin_accuracy": round(overall.twin_correct / max(overall.n_pairs, 1), 4),
            "n_pairs": overall.n_pairs,
            "per_property": {
                p: {"pair_accuracy": round(c.pair_accuracy, 4), "n_pairs": c.n_pairs}
                for p, c in res["per_property"].items()
            },
        }
    return {
        "schema": SCHEMA,
        "run": meta.get("run_name"),
        "synthetic": bool(meta.get("synthetic")),
        "dataset": {
            "name": meta.get("name"),
            "n_pairs": meta.get("n_pairs"),
            "digest": meta.get("digest"),
        },
        "models": models,
        "integrity": integ,
    }


def compare(results: dict, baseline: dict, meta: dict, integ: dict,
            tolerance: float = 0.03, integrity_rules: bool = True) -> dict:
    checks: list[dict] = []

    def add(ok: bool, scope: str, detail: str, before=None, after=None, delta=None):
        checks.append({"ok": ok, "scope": scope, "detail": detail,
                       "before": before, "after": after, "delta": delta})

    if baseline.get("synthetic") != bool(meta.get("synthetic")):
        add(False, "run", "baseline and current run disagree on synthetic/real provenance")
    if baseline.get("dataset", {}).get("digest") != meta.get("digest"):
        add(False, "dataset", "dataset digest changed: numbers are not comparable")

    for name, base in baseline["models"].items():
        cur = results.get(name)
        if cur is None:
            add(False, name, "model missing from this run")
            continue
        overall = cur["overall"]
        if overall.n_pairs < base["n_pairs"]:
            add(False, name, f"coverage shrank {base['n_pairs']} -> {overall.n_pairs} pairs")
        delta = overall.pair_accuracy - base["pair_accuracy"]
        add(delta >= -tolerance, f"{name}/overall",
            f"pair accuracy {base['pair_accuracy']:.3f} -> {overall.pair_accuracy:.3f}",
            base["pair_accuracy"], round(overall.pair_accuracy, 4), round(delta, 4))

        for prop, pb in base.get("per_property", {}).items():
            cell = cur["per_property"].get(prop)
            if cell is None:
                add(False, f"{name}/{prop}", "property missing from this run")
                continue
            d = cell.pair_accuracy - pb["pair_accuracy"]
            add(d >= -tolerance, f"{name}/{prop}",
                f"{pb['pair_accuracy']:.3f} -> {cell.pair_accuracy:.3f}",
                pb["pair_accuracy"], round(cell.pair_accuracy, 4), round(d, 4))

        for prop in cur["per_property"]:
            if prop not in base.get("per_property", {}):
                add(True, f"{name}/{prop}", "new property (not in baseline)")

    if integrity_rules:
        b = baseline.get("integrity", {})
        if integ.get("served_drift", 0) > 0:
            add(False, "integrity", f"{integ['served_drift']} calls served by an unexpected model")

        def _effective(source: dict, worst_key: str, pooled_key: str) -> float:
            # Worst per-engine rate when available; pooled rate otherwise. The
            # worst/pooled split keeps old baselines (pooled only) comparable.
            value = source.get(worst_key)
            if value is None:
                value = source.get(pooled_key)
            return float(value) if value is not None else 0.0

        # Gate error_rate under this same single integrity check: no extra check
        # entry, so the check count (37 on the demo) is unchanged.
        limit = max(0.05, _effective(b, "worst_unparseable_rate", "unparseable_rate") + 0.05)
        error_limit = max(0.05, _effective(b, "worst_error_rate", "error_rate") + 0.05)
        unparseable_rate = _effective(integ, "worst_unparseable_rate", "unparseable_rate")
        error_rate = _effective(integ, "worst_error_rate", "error_rate")
        # Hoisted suffixes keep this module importable on Python 3.11: nested
        # same-quote f-strings are PEP 701 (3.12+) only.
        worst_unparseable = (
            f", worst engine {integ.get('worst_unparseable_engine')}"
            if integ.get("worst_unparseable_engine") else ""
        )
        worst_error = (
            f", worst engine {integ.get('worst_error_engine')}"
            if integ.get("worst_error_engine") else ""
        )
        detail = (
            f"unparseable rate {unparseable_rate:.3f} "
            f"(limit {limit:.3f}{worst_unparseable}, "
            f"pooled {float(integ.get('unparseable_rate') or 0.0):.3f}); "
            f"error rate {error_rate:.3f} "
            f"(limit {error_limit:.3f}{worst_error}, "
            f"pooled {float(integ.get('error_rate') or 0.0):.3f})"
        )
        add(unparseable_rate <= limit and error_rate <= error_limit, "integrity", detail)
        if integ.get("served_calls") and integ.get("missing_usage"):
            add(False, "integrity", f"{integ['missing_usage']} served calls returned no usage")

    failing = [c for c in checks if not c["ok"]]
    return {
        "schema": SCHEMA,
        "status": "fail" if failing else "pass",
        "tolerance": tolerance,
        "run": meta.get("run_name"),
        "dataset": baseline.get("dataset"),
        "integrity": integ,
        "counts": {"checks": len(checks), "failing": len(failing)},
        "checks": checks,
        "failing": failing,
    }


def load_baseline(path: Path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("schema") != SCHEMA:
        raise ValueError(f"unexpected baseline schema {data.get('schema')!r}, want {SCHEMA}")
    return data
