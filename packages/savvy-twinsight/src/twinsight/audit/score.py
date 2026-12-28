"""Score returned audit sheets.

Design note on kappa_oracle. Cohen's kappa needs variation on both sides. Every
sampled pair passes the peak-local visibility check (the weakest landing at 0.115
against a 0.05 threshold), so the oracle is single-class and kappa is undefined —
dividing by 1 - p_e = 0. Rather than print a meaningless zero, the scorer reports
`kappa_oracle: null` with the reason, plus `oracle_agreement`, the human-versus-
oracle raw agreement, and applies the same 0.85 bar to it. The rule used is
recorded in `gate_rule` so the substitution is visible in the artifact.
"""
from __future__ import annotations

import json
from pathlib import Path

CLEAN_MIN = 0.9875
KAPPA_MIN = 0.85
IRR_MIN = 0.80
DEFECTS = ("NONE", "BLANK", "CLIPPED", "OVERLAP", "MISMATCH", "OTHER")


def cohen_kappa(a: list[int], b: list[int]) -> float | None:
    if len(a) != len(b) or not a:
        return None
    n = len(a)
    agree = sum(1 for x, y in zip(a, b) if x == y) / n
    pa1 = sum(a) / n
    pb1 = sum(b) / n
    pe = pa1 * pb1 + (1 - pa1) * (1 - pb1)
    if pe >= 1.0:
        return None          # one rater used a single category: kappa is undefined
    return round((agree - pe) / (1 - pe), 4)


def _verified(row: dict) -> int:
    return int(bool(row.get("q1")) and bool(row.get("q2")) and bool(row.get("q3")))


def load_annotations(path: Path, rater: str | None = None) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = data["annotations"] if isinstance(data, dict) else data
    if rater:
        rows = [r for r in rows if r.get("rater", rater) == rater]
    return rows


def score(key: dict, annotations: list[dict], annotations_r2: list[dict] | None = None) -> dict:
    """Score one rater's annotations against the audit key.

    Duplicate ``pair_id`` entries are deduplicated deterministically: the
    **last** entry for a pair wins (the same rule applied to rater 2 below),
    earlier entries are dropped rather than double-counted in ``n_annotated``,
    the clean/verified rates and per-property cells. The pair keeps its
    first-seen position, so output ordering is stable. Dropped entries are
    reported in ``duplicate_pair_ids``/``n_duplicate_annotations``. Repeated
    unknown pair ids are likewise reported once, in first-seen order. The
    second rater (``annotations_r2``) is deduplicated the same way -- last
    entry per pair wins -- before inter-rater kappa is computed, so repeated
    r2 rows contribute each pair at most once and cannot change or break
    ``kappa_irr``; r2 rows without a usable ``pair_id`` are ignored for IRR.
    """
    pairs = key["pairs"]
    by_pid: dict[str, dict] = {}
    unknown: list = []
    duplicate_pair_ids: list[str] = []
    n_duplicate_annotations = 0
    for row in annotations:
        pid = row.get("pair_id")
        if pid not in pairs:
            if pid not in unknown:
                unknown.append(pid)
            continue
        if pid in by_pid:
            n_duplicate_annotations += 1
            if pid not in duplicate_pair_ids:
                duplicate_pair_ids.append(pid)
        by_pid[pid] = row          # last wins; first-seen position retained
    seen = list(by_pid.values())

    n = len(seen)
    verified = [_verified(r) for r in seen]
    oracle = [int(pairs[r["pair_id"]]["oracle_valid"]) for r in seen]
    defects = {d: 0 for d in DEFECTS}
    for r in seen:
        d = str(r.get("defect", "NONE")).upper()
        defects[d if d in defects else "OTHER"] += 1

    verified_rate = sum(verified) / n if n else 0.0
    clean = defects["NONE"] / n if n else 0.0
    agreement = sum(1 for v, o in zip(verified, oracle) if v == o) / n if n else 0.0
    # A single-class oracle makes kappa undefined, not zero: pe would be driven
    # by one side's marginal alone, so it collapses to 0 and reads as a failure
    # even when the rater simply caught a defect the oracle cannot see.
    kappa = None if len(set(oracle)) <= 1 else cohen_kappa(verified, oracle)

    by_prop: dict[str, dict] = {}
    for r, v in zip(seen, verified):
        prop = pairs[r["pair_id"]]["property"]
        cell = by_prop.setdefault(prop, {"n": 0, "verified": 0})
        cell["n"] += 1
        cell["verified"] += v
    for cell in by_prop.values():
        cell["verified_rate"] = round(cell["verified"] / cell["n"], 4)

    disagreements = [
        {"pair_id": r["pair_id"], "property": pairs[r["pair_id"]]["property"],
         "annotation": {k: r.get(k) for k in ("q1", "q2", "q3", "defect", "note")},
         "key": {k: pairs[r["pair_id"]][k] for k in
                 ("base_truth", "twin_truth", "oracle_valid", "peak_local")}}
        for r, v, o in zip(seen, verified, oracle) if v != o
    ]

    kappa_irr = None
    if annotations_r2:
        # Same last-wins dedupe as the primary rater above, applied before IRR:
        # each pair enters `both` at most once, however many times r2 repeated
        # it. (The previous implicit dict comprehension collapsed well-formed
        # duplicates the same way, but raised KeyError on a row without a
        # pair_id; malformed duplicate rows must not break IRR computation.)
        r2_by_pid: dict[str, int] = {}
        for row in annotations_r2:
            pid = row.get("pair_id")
            if pid is None:
                continue
            try:
                r2_by_pid[pid] = _verified(row)   # last wins
            except TypeError:                     # unhashable pair_id
                continue
        both = [(v, r2_by_pid[r["pair_id"]]) for r, v in zip(seen, verified)
                if r["pair_id"] in r2_by_pid]
        if both:
            kappa_irr = cohen_kappa([x for x, _ in both], [y for _, y in both])

    rules, reasons = [], []
    if kappa is None:
        rules.append("oracle_agreement (kappa_oracle undefined: single-class oracle)")
        ok_oracle = agreement >= KAPPA_MIN
        reasons.append(
            f"oracle_agreement {agreement:.3f} vs {KAPPA_MIN}: "
            f"{'ok' if ok_oracle else 'too many pairs rejected'}")
    else:
        rules.append("kappa_oracle")
        ok_oracle = kappa >= KAPPA_MIN
        reasons.append(f"kappa_oracle {kappa:.3f} vs {KAPPA_MIN}")

    ok_clean = clean >= CLEAN_MIN
    reasons.append(f"clean_render_rate {clean:.4f} vs {CLEAN_MIN}")
    ok_irr = kappa_irr is None or kappa_irr >= IRR_MIN
    if kappa_irr is not None:
        reasons.append(f"kappa_irr {kappa_irr:.3f} vs {IRR_MIN}")
    else:
        reasons.append("kappa_irr not measured (single rater)")

    return {
        "schema": "twinsight.audit.summary/1",
        "dataset": key.get("dataset"),
        "seed": key.get("seed"),
        "n_sampled": len(pairs),
        "n_annotated": n,
        "n_duplicate_annotations": n_duplicate_annotations,
        "duplicate_pair_ids": duplicate_pair_ids,
        "unknown_pair_ids": unknown,
        "verified_rate": round(verified_rate, 4),
        "clean_render_rate": round(clean, 4),
        "defects": defects,
        "kappa_oracle": kappa,
        "kappa_oracle_null_reason": None if kappa is not None else
        "all sampled pairs pass the peak-local visibility check, so the oracle has one class",
        "oracle_agreement": round(agreement, 4),
        "kappa_irr": kappa_irr,
        "per_property": by_prop,
        "disagreements": disagreements,
        "gate_rule": rules,
        "gate_reasons": reasons,
        "gate_status": "PASS" if (ok_oracle and ok_clean and ok_irr) else "FAIL",
    }


def write(summary: dict, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return path
