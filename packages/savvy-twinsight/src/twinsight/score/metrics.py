from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def _norm(s: str) -> str:
    return " ".join(str(s).strip().lower().split())


def is_correct(pred: str, gt: str, answer_type: str) -> bool:
    p, g = _norm(pred), _norm(gt)
    if answer_type == "count":
        def _exact_int(value: str) -> int | None:
            # Exact integer parsing only. int(float("7.9")) truncated to 7 and
            # int(float("inf")) raised OverflowError (uncaught: only TypeError/
            # ValueError were handled). Accept integer literals and integral
            # floats ("7.0"), reject non-integral/non-finite values outright.
            if "_" in value:
                return None
            try:
                return int(value)
            except (TypeError, ValueError, OverflowError):
                pass
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                return None
            if not math.isfinite(number) or not number.is_integer():
                return None
            return int(number)

        pred_int, gt_int = _exact_int(p), _exact_int(g)
        return pred_int is not None and gt_int is not None and pred_int == gt_int
    if answer_type == "binary" and g in {"yes", "no"}:
        return p in {g, g[0]} or (g == "yes" and p == "true") or (g == "no" and p == "false")
    return p == g


def mcnemar_exact(b: int, c: int) -> float:
    """Two-sided exact McNemar on the discordant cells."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n)
    return min(1.0, 2 * tail)


@dataclass
class Cell:
    property: str
    n_pairs: int
    grounded: int
    prior_guess: int
    anti_prior: int
    blind_fail: int
    base_correct: int
    twin_correct: int
    base_ci: tuple[float, float] = (0.0, 1.0)
    twin_ci: tuple[float, float] = (0.0, 1.0)
    pair_ci: tuple[float, float] = (0.0, 1.0)
    mcnemar_p: float = 1.0

    @property
    def pair_accuracy(self) -> float:
        return self.grounded / self.n_pairs if self.n_pairs else 0.0


def decompose(rows: list[dict]) -> dict:
    """rows: {pair_id, property, variant, pred, gt, answer_type}"""
    by_pair: dict[str, dict] = defaultdict(dict)
    meta: dict[str, str] = {}
    types: dict[str, str] = {}
    for r in rows:
        ok = is_correct(r["pred"], r["gt"], r["answer_type"])
        by_pair[r["pair_id"]][r["variant"]] = ok
        meta[r["pair_id"]] = r["property"]
        types[r["pair_id"]] = r["answer_type"]

    per_prop: dict[str, Cell] = {}
    for pid, v in by_pair.items():
        if "base" not in v or "twin" not in v:
            continue
        prop = meta[pid]
        cell = per_prop.setdefault(prop, Cell(prop, 0, 0, 0, 0, 0, 0, 0))
        cell.n_pairs += 1
        cell.base_correct += int(v["base"])
        cell.twin_correct += int(v["twin"])
        if v["base"] and v["twin"]:
            cell.grounded += 1
        elif v["base"]:
            cell.prior_guess += 1
        elif v["twin"]:
            cell.anti_prior += 1
        else:
            cell.blind_fail += 1

    total_base = total_twin = total_pairs = 0
    for cell in per_prop.values():
        cell.base_ci = wilson(cell.base_correct, cell.n_pairs)
        cell.twin_ci = wilson(cell.twin_correct, cell.n_pairs)
        cell.pair_ci = wilson(cell.grounded, cell.n_pairs)
        cell.mcnemar_p = mcnemar_exact(cell.prior_guess, cell.anti_prior)
        total_base += cell.base_correct
        total_twin += cell.twin_correct
        total_pairs += cell.n_pairs

    overall = Cell("ALL", total_pairs, 0, 0, 0, 0, total_base, total_twin, 0)
    for cell in per_prop.values():
        overall.grounded += cell.grounded
        overall.prior_guess += cell.prior_guess
        overall.anti_prior += cell.anti_prior
        overall.blind_fail += cell.blind_fail
    overall.base_ci = wilson(total_base, total_pairs)
    overall.twin_ci = wilson(total_twin, total_pairs)
    overall.pair_ci = wilson(overall.grounded, total_pairs)
    overall.mcnemar_p = mcnemar_exact(overall.prior_guess, overall.anti_prior)

    return {"per_property": per_prop, "overall": overall}


def _z(p: float) -> float:
    p = min(max(p, 0.0), 1.0)
    if p in (0.0, 1.0):
        p = 0.5 / 100 if p == 0.0 else 1 - 0.5 / 100
    return math.sqrt(2) * _erfinv(2 * p - 1)


def _erfinv(x: float) -> float:
    a = 0.147
    ln = math.log(1 - x * x)
    t = 2 / (math.pi * a) + ln / 2
    return math.copysign(math.sqrt(math.sqrt(t * t - ln / a) - t), x)


def signal_detection(rows: list[dict]) -> dict | None:
    """d' and criterion for the binary yes/no properties: separates 'cannot see'
    (low d') from 'answers from the prior' (large |c|)."""
    hits = hits_n = fa = fa_n = 0
    for r in rows:
        if r["answer_type"] != "binary" or _norm(r["gt"]) not in {"yes", "no"}:
            continue
        if _norm(r["pred"]) in {"unable", "unparseable"}:
            continue
        pred_yes = _norm(r["pred"]) in {"yes", "y", "true"}
        if _norm(r["gt"]) == "yes":
            hits_n += 1
            hits += int(pred_yes)
        else:
            fa_n += 1
            fa += int(pred_yes)
    if not hits_n or not fa_n:
        return None
    h = (hits + 0.5) / (hits_n + 1)
    f = (fa + 0.5) / (fa_n + 1)
    return {
        "d_prime": round(_z(h) - _z(f), 3),
        "criterion": round(-0.5 * (_z(h) + _z(f)), 3),
        "hit_rate": round(h, 3),
        "false_alarm_rate": round(f, 3),
        "n_positive": hits_n,
        "n_negative": fa_n,
    }
