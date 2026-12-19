"""Savvy P1 Phase 0: paired statistics + error taxonomy from saved row files.

Reads the saved Modal row-level prediction dump and the ScreenSpot-Pro annotation
cache, computes:
  1. ScreenSpot-v2 (n=1,272) paired McNemar (exact binomial + chi2 continuity
     corrected) and seeded paired-bootstrap 95% CIs for strict/lenient accuracy
     under the re-scored parser (scripts/rescore_screenspot.py, same as Table 1).
  2. Wilson 95% CIs for ScreenSpot-Pro receipt aggregates.
  3. Per-app adapter - base deltas from the two full-set receipts' by_group.
  4. Error taxonomy on the adapter@4MP full-set rows (n=1,581): target area,
     ui_type (text vs icon), failure distance-to-bbox and near-miss shares.
  5. What is NOT computable from saved rows (overwritten row files) and the
     minimal re-run list with receipt-based cost estimates.

Stdlib only (numpy is not required). Deterministic: seed 20261218, 10,000
paired bootstrap resamples.

Usage:
  python scripts/paper_stats.py
  python scripts/paper_stats.py --dump-dir <dir> --annotations-dir <dir> \
      --receipts-dir modal/receipts --out paper/evidence/p1-stats-2026-12-18.json
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
from fractions import Fraction
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from rescore_screenspot import candidates, inside, to_px  # noqa: E402

REPO_ROOT = SCRIPT_DIR.parent
DEFAULT_DUMP_DIR = Path(r"D:\Programs\Cache\temp\opencode\savvy-results-dump")
DEFAULT_ANN_DIR = Path(r"D:\Programs\Cache\temp\opencode\savvy-pro-annotations")
DEFAULT_RECEIPTS_DIR = REPO_ROOT / "modal" / "receipts"
DEFAULT_OUT = REPO_ROOT / "research" / "p1-stats-2026-12-18.json"

SEED = 20261218
RESAMPLES = 10000
Z_95 = 1.959963984540054
SCREENSPOT_W, SCREENSPOT_H = 1920, 1080  # rescore_screenspot.py defaults

# Modal list rates, USD per GPU-hour (scripts/bench_table.py, 2026-12-16).
RATES = {"L4": 0.742, "L40S": 1.991}

V2_MODELS = {
    "Qwen3-VL-4B-Instruct": "Qwen__Qwen3-VL-4B-Instruct__bevaya__ScreenSpot__n1272.json",
    "Fara1.5-9B": "microsoft__Fara1.5-9B__bevaya__ScreenSpot__n1272.json",
    "UI-TARS-1.5-7B": "ByteDance-Seed__UI-TARS-1.5-7B__bevaya__ScreenSpot__n1272.json",
}
V2_PAPER_TABLE1 = {
    "Qwen3-VL-4B-Instruct": {"strict": 0.6423, "lenient": 0.6423},
    "Fara1.5-9B": {"strict": 0.1918, "lenient": 0.1934},
    "UI-TARS-1.5-7B": {"strict": 0.1580, "lenient": 0.1596},
}
V2_PAIRS = [
    ("Qwen3-VL-4B-Instruct", "Fara1.5-9B"),
    ("Qwen3-VL-4B-Instruct", "UI-TARS-1.5-7B"),
    ("Fara1.5-9B", "UI-TARS-1.5-7B"),
]
PRO_ADAPTER_FULL = "Qwen__Qwen3-VL-4B-Instruct__savvy-phase0-screenspot-pro__n1581.json"
PRO_ADAPTER_8MP_SUBSET = "Qwen__Qwen3-VL-4B-Instruct__savvy-phase0-screenspot-pro__n260.json"

AREA_BUCKETS = [
    ("<1000 px2", 0.0, 1000.0),
    ("1k-5k px2", 1000.0, 5000.0),
    ("5k-25k px2", 5000.0, 25000.0),
    ("25k-100k px2", 25000.0, 100000.0),
    (">=100k px2", 100000.0, float("inf")),
]
REL_AREA_BUCKETS = [
    ("<0.05% of image", 0.0, 0.0005),
    ("0.05-0.2% of image", 0.0005, 0.002),
    (">=0.2% of image", 0.002, float("inf")),
]
DISTANCE_BUCKETS = [
    ("<=5 px", 0.0, 5.0),
    ("6-15 px", 5.0, 15.0),
    ("16-50 px", 15.0, 50.0),
    (">50 px", 50.0, float("inf")),
]
NEAR_MISS_PX = 15.0


# ---------------------------------------------------------------------------
# Pure statistical functions (unit-tested in tests/test_paper_stats.py)
# ---------------------------------------------------------------------------

def mcnemar_exact_p(b: int, c: int) -> float:
    """Two-sided exact McNemar p-value (binomial, p=0.5) from discordant counts.

    For b+c discordant pairs the null distribution of b is Binomial(b+c, 0.5).
    The two-sided p is the sum of probabilities of outcomes at least as extreme
    as observed; for p=0.5 this equals 2 * P(X <= min(b, c)), capped at 1.
    """
    b, c = int(b), int(c)
    if b < 0 or c < 0:
        raise ValueError("discordant counts must be non-negative")
    m = b + c
    if m == 0:
        return 1.0
    tail = sum(math.comb(m, k) for k in range(0, min(b, c) + 1))
    p = Fraction(2 * tail, 2 ** m)
    return float(min(Fraction(1), p))


def mcnemar_chi2_cc(b: int, c: int) -> tuple[float, float]:
    """McNemar chi-square statistic with continuity correction and its p-value."""
    b, c = int(b), int(c)
    if b < 0 or c < 0:
        raise ValueError("discordant counts must be non-negative")
    m = b + c
    if m == 0:
        return 0.0, 1.0
    stat = (abs(b - c) - 1) ** 2 / m if abs(b - c) >= 1 else 0.0
    p = math.erfc(math.sqrt(stat / 2.0))
    return stat, p


def wilson_interval(k: int, n: int, z: float = Z_95) -> tuple[float, float]:
    """Wilson score 95% (default) interval for k successes out of n."""
    if n <= 0 or not (0 <= k <= n):
        raise ValueError("require n > 0 and 0 <= k <= n")
    p = k / n
    denom = 1.0 + z * z / n
    center = (p + z * z / (2.0 * n)) / denom
    half = z * math.sqrt(p * (1.0 - p) / n + z * z / (4.0 * n * n)) / denom
    return max(0.0, center - half), min(1.0, center + half)


def bbox_distance(point: tuple[float, float], bbox: list[float]) -> tuple[float, float, float]:
    """Distance from a point to an xyxy bbox: (euclidean, dx, dy).

    dx/dy are gaps to the nearest edge along each axis, 0 when the coordinate
    lies within the box span. The euclidean distance is 0 inside/on the box.
    """
    px, py = float(point[0]), float(point[1])
    x1, y1, x2, y2 = [float(v) for v in bbox[:4]]
    if x2 < x1:
        x1, x2 = x2, x1
    if y2 < y1:
        y1, y2 = y2, y1
    dx = max(x1 - px, 0.0, px - x2)
    dy = max(y1 - py, 0.0, py - y2)
    return math.hypot(dx, dy), dx, dy


def _percentile(sorted_values: list[float], q: float) -> float:
    """Linear-interpolation percentile (same convention as numpy 'linear')."""
    if not sorted_values:
        raise ValueError("empty sample")
    if not 0.0 <= q <= 1.0:
        raise ValueError("q must be in [0, 1]")
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    h = (len(sorted_values) - 1) * q
    lo = int(math.floor(h))
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = h - lo
    return sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo])


def paired_bootstrap_ci(diff: list[int] | tuple[int, ...], seed: int = SEED,
                        resamples: int = RESAMPLES, alpha: float = 0.05) -> tuple[float, float]:
    """Paired bootstrap 95% CI for accuracy difference in percentage points.

    ``diff`` holds per-sample paired differences in {-1, 0, +1}. Resampling
    paired rows with replacement is equivalent to drawing multinomial counts
    over {-1, 0, +1}; we sample those counts exactly via sequential binomials
    with a seeded stdlib Random, so output is deterministic for a given seed.
    """
    n = len(diff)
    if n == 0:
        raise ValueError("empty diff")
    vals = sorted(set(int(v) for v in diff))
    if any(v not in (-1, 0, 1) for v in vals):
        raise ValueError("paired_bootstrap_ci expects differences in {-1, 0, 1}")
    c_plus = sum(1 for v in diff if v == 1)
    c_minus = sum(1 for v in diff if v == -1)
    rng = random.Random(int(seed))
    p_plus = c_plus / n
    p_minus_cond = c_minus / (n - c_plus) if n - c_plus > 0 else 0.0
    boots: list[float] = []
    for _ in range(int(resamples)):
        k_plus = rng.binomialvariate(n, p_plus) if 0.0 < p_plus < 1.0 else (n if p_plus >= 1.0 else 0)
        rem = n - k_plus
        k_minus = (rng.binomialvariate(rem, p_minus_cond) if rem > 0 and 0.0 < p_minus_cond < 1.0
                   else (rem if p_minus_cond >= 1.0 else 0))
        boots.append((k_plus - k_minus) / n * 100.0)
    boots.sort()
    return round(_percentile(boots, alpha / 2.0), 4), round(_percentile(boots, 1.0 - alpha / 2.0), 4)


def area_bucket(area_px2: float) -> str:
    for label, lo, hi in AREA_BUCKETS:
        if lo <= area_px2 < hi:
            return label
    return AREA_BUCKETS[-1][0]


def rel_area_bucket(rel: float) -> str:
    for label, lo, hi in REL_AREA_BUCKETS:
        if lo <= rel < hi:
            return label
    return REL_AREA_BUCKETS[-1][0]


def distance_bucket(dist: float) -> str:
    if dist <= 0.0:
        return "0 px (inside)"
    if dist <= 5.0:
        return "<=5 px"
    if dist <= 15.0:
        return "6-15 px"
    if dist <= 50.0:
        return "16-50 px"
    return ">50 px"


# ---------------------------------------------------------------------------
# Data loading / computation
# ---------------------------------------------------------------------------

def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def compute_screenspot_v2(dump_dir: Path, seed: int, resamples: int) -> dict:
    per_model_rows: dict[str, list[dict]] = {}
    receipts: dict[str, dict] = {}
    for model, fname in V2_MODELS.items():
        payload = _read_json(dump_dir / fname)
        per_model_rows[model] = payload["rows"]
        receipts[model] = payload["receipt"]

    models = list(V2_MODELS)
    n = len(per_model_rows[models[0]])
    # Verify all three models saw the same samples in the same order.
    aligned = 0
    for i in range(n):
        ref = per_model_rows[models[0]][i]
        if all(per_model_rows[m][i]["instruction"] == ref["instruction"]
               and per_model_rows[m][i]["bbox"] == ref["bbox"]
               for m in models[1:]):
            aligned += 1
    if aligned != n:
        raise ValueError(f"ScreenSpot-v2 rows not aligned across models: {aligned}/{n}")

    flags: dict[str, dict[str, list[bool]]] = {}
    model_stats: dict[str, dict] = {}
    for model in models:
        rows = per_model_rows[model]
        strict: list[bool] = []
        lenient: list[bool] = []
        no_cand = 0
        for r in rows:
            pts = [to_px(p, SCREENSPOT_W, SCREENSPOT_H) for p in candidates(r.get("raw", ""))]
            if not pts:
                no_cand += 1
                strict.append(False)
                lenient.append(False)
                continue
            strict.append(bool(r.get("bbox")) and inside(pts[0], r.get("bbox"), SCREENSPOT_W, SCREENSPOT_H))
            lenient.append(bool(r.get("bbox")) and any(
                inside(p, r.get("bbox"), SCREENSPOT_W, SCREENSPOT_H) for p in pts))
        flags[model] = {"strict": strict, "lenient": lenient}
        s_count, l_count = sum(strict), sum(lenient)
        rec = receipts[model]
        model_stats[model] = {
            "n": n,
            "strict_count": s_count,
            "strict_acc": round(s_count / n, 4),
            "strict_exact": s_count / n,
            "lenient_count": l_count,
            "lenient_acc": round(l_count / n, 4),
            "lenient_exact": l_count / n,
            "no_candidate": no_cand,
            "receipt_parse_failures": rec.get("parse_failures"),
            "receipt_recorded_accuracy_xywh": rec.get("accuracy_xywh"),
            "receipt_recorded_accuracy_lenient": rec.get("accuracy_lenient"),
            "saved_row_flags": {
                "ok_xywh_true": sum(bool(r.get("ok_xywh")) for r in rows),
                "ok_xyxy_true": sum(bool(r.get("ok_xyxy")) for r in rows),
                "lenient_ok_true": sum(bool(r.get("lenient_ok")) for r in rows),
            },
            "paper_table1": V2_PAPER_TABLE1[model],
            "reproduces_paper_table1": {
                "strict": round(s_count / n, 4) == V2_PAPER_TABLE1[model]["strict"],
                "lenient": round(l_count / n, 4) == V2_PAPER_TABLE1[model]["lenient"],
            },
        }

    paired: dict[str, dict] = {}
    for mode in ("strict", "lenient"):
        paired[mode] = {}
        for a, b in V2_PAIRS:
            fa, fb = flags[a][mode], flags[b][mode]
            b_cnt = sum(1 for x, y in zip(fa, fb) if x and not y)
            c_cnt = sum(1 for x, y in zip(fa, fb) if y and not x)
            both = sum(1 for x, y in zip(fa, fb) if x and y)
            neither = n - both - b_cnt - c_cnt
            diff_pp = (sum(fa) - sum(fb)) / n * 100.0
            ci_lo, ci_hi = paired_bootstrap_ci(
                [int(x) - int(y) for x, y in zip(fa, fb)], seed=seed, resamples=resamples)
            p_exact = mcnemar_exact_p(b_cnt, c_cnt)
            chi_stat, p_chi = mcnemar_chi2_cc(b_cnt, c_cnt)
            paired[mode][f"{a}_minus_{b}"] = {
                "diff_pp": round(diff_pp, 4),
                "bootstrap_ci95_pp": [ci_lo, ci_hi],
                "b_first_correct_second_wrong": b_cnt,
                "c_first_wrong_second_correct": c_cnt,
                "discordant_pairs": b_cnt + c_cnt,
                "concordant_both_correct": both,
                "concordant_both_wrong": neither,
                "p_exact_two_sided": p_exact,
                "p_exact_sci": f"{p_exact:.3e}",
                "chi2_continuity_corrected": round(chi_stat, 4),
                "p_chi2_continuity_corrected": round(p_chi, 6),
                "p_chi2_sci": f"{p_chi:.3e}",
            }

    return {
        "n": n,
        "width_for_rescore": SCREENSPOT_W,
        "height_for_rescore": SCREENSPOT_H,
        "alignment_all_three_models": aligned,
        "bbox_mode": "xywh (normalized bevaya/ScreenSpot boxes; same as rescore_screenspot.py)",
        "definition": (
            "Per-sample correctness recomputed from saved raw replies with "
            "scripts/rescore_screenspot.py candidates/to_px/inside(..., mode='xywh'): "
            "strict = first candidate point; lenient = any candidate point. "
            "Saved row flags ok_xywh/ok_xyxy/lenient_ok are from the original runner "
            "and are NOT used because they disagree with the re-scored Table 1 "
            "(e.g. lenient_ok is false for every Qwen and Fara row)."
        ),
        "models": model_stats,
        "paired": paired,
    }


def compute_pro_accuracies(receipts_dir: Path) -> dict:
    """Wilson 95% CIs for the seven ScreenSpot-Pro configs (receipt aggregates)."""
    # Constants from modal/PHASE0-SMOKE.md where the row file + receipt were
    # overwritten; receipt files supply the four surviving configs.
    specs = [
        {"key": "base_1mp_full", "n": 1581, "acc": 0.2581, "gpu": "L4", "gpu_hours": 0.7016,
         "receipt_file": None, "source": "modal/PHASE0-SMOKE.md"},
        {"key": "base_4mp_full", "n": 1581, "acc": 0.4111, "gpu": "L4", "gpu_hours": 1.2648,
         "receipt_file": "grounder-v0-pro-4mp-full-base-2026-12-18.json",
         "source": "modal/receipts/grounder-v0-pro-4mp-full-base-2026-12-18.json"},
        {"key": "adapter_4mp_full", "n": 1581, "acc": 0.4908, "gpu": "L4", "gpu_hours": 1.5636,
         "receipt_file": "grounder-v0-pro-4mp-full-adapter-2026-12-18.json",
         "source": "modal/receipts/grounder-v0-pro-4mp-full-adapter-2026-12-18.json"},
        {"key": "base_4mp_subset", "n": 260, "acc": 0.4269, "gpu": "L4", "gpu_hours": 0.2125,
         "receipt_file": None, "source": "modal/PHASE0-SMOKE.md"},
        {"key": "base_8mp_subset", "n": 260, "acc": 0.4462, "gpu": "L40S", "gpu_hours": 0.1173,
         "receipt_file": None, "source": "modal/PHASE0-SMOKE.md"},
        {"key": "adapter_4mp_subset", "n": 260, "acc": 0.5115, "gpu": "L4", "gpu_hours": 0.2645,
         "receipt_file": "grounder-v0-pro-4mp-2026-12-17.json",
         "source": "modal/receipts/grounder-v0-pro-4mp-2026-12-17.json"},
        {"key": "adapter_8mp_subset", "n": 260, "acc": 0.5154, "gpu": "L40S", "gpu_hours": 0.1171,
         "receipt_file": "grounder-v0-pro-8mp-2026-12-18.json",
         "source": "modal/receipts/grounder-v0-pro-8mp-2026-12-18.json"},
    ]
    out: dict[str, dict] = {}
    for spec in specs:
        n, acc = spec["n"], spec["acc"]
        rec_checked = False
        if spec["receipt_file"]:
            rec_path = receipts_dir / spec["receipt_file"]
            if rec_path.exists():
                rec = _read_json(rec_path)
                rec = rec.get("receipt", rec) if isinstance(rec, dict) and "receipt" in rec else rec
                # Receipt is authoritative where it exists; verify matches spec.
                if (rec.get("samples") != n or abs(float(rec.get("accuracy_xyxy", -1)) - acc) > 1e-9):
                    raise ValueError(f"receipt mismatch for {spec['key']}: {rec_path}")
                n, acc = rec["samples"], float(rec["accuracy_xyxy"])
                rec_checked = True
        k = round(acc * n)
        lo, hi = wilson_interval(k, n)
        rate = RATES.get(spec["gpu"])
        out[spec["key"]] = {
            "n": n,
            "accuracy_xyxy": acc,
            "k_correct": k,
            "accuracy_from_k": round(k / n, 6),
            "wilson95": [round(lo, 4), round(hi, 4)],
            "wilson95_pp": [round(lo * 100, 2), round(hi * 100, 2)],
            "gpu": spec["gpu"],
            "gpu_hours": spec["gpu_hours"],
            "rate_usd_per_h": rate,
            "est_cost_usd": round(spec["gpu_hours"] * rate, 2) if rate else None,
            "source": spec["source"],
            "receipt_checked": rec_checked,
        }
    return out


def compute_per_app_full(receipts_dir: Path, dump_dir: Path) -> dict:
    """Per-app delta adapter - base from the full-set receipts' by_group.

    IMPORTANT: modal/screenspot_eval.py builds by_group from ok_xywh. For
    ScreenSpot-Pro the correct interpretation is xyxy (proven in
    scripts/sspro_bbox_check.py), so by_group is in the WRONG box space
    (weighted 0.4864 -> 0.6629, not the headline xyxy 0.4111 -> 0.4908).
    Base per-app xyxy rows are missing, so per-app xyxy deltas are not
    computable; adapter per-app xyxy is computed from the saved rows for
    context. The xywh deltas are reported clearly labelled.
    """
    base_path = receipts_dir / "grounder-v0-pro-4mp-full-base-2026-12-18.json"
    adapter_path = receipts_dir / "grounder-v0-pro-4mp-full-adapter-2026-12-18.json"
    base = _read_json(base_path)
    base = base.get("receipt", base) if "receipt" in base else base
    adapter = _read_json(adapter_path)
    adapter = adapter.get("receipt", adapter) if "receipt" in adapter else adapter
    ad_rows = _read_json(dump_dir / PRO_ADAPTER_FULL)["rows"]
    ad_groups: dict[str, dict[str, int]] = {}
    for r in ad_rows:
        g = ad_groups.setdefault(r["group"], {"n": 0, "xywh": 0, "xyxy": 0})
        g["n"] += 1
        g["xywh"] += int(bool(r.get("ok_xywh")))
        g["xyxy"] += int(bool(r.get("ok_xyxy")))
    apps: list[dict] = []
    for app in sorted(base["by_group"]):
        nb = base["by_group"][app]["n"]
        na = adapter["by_group"][app]["n"]
        if nb != na:
            raise ValueError(f"group n mismatch for {app}: {nb} vs {na}")
        cb = round(base["by_group"][app]["accuracy"] * nb)
        ca = round(adapter["by_group"][app]["accuracy"] * na)
        if round(cb / nb, 4) != round(base["by_group"][app]["accuracy"], 4):
            raise ValueError(f"base count reconstruction mismatch for {app}")
        if round(ca / na, 4) != round(adapter["by_group"][app]["accuracy"], 4):
            raise ValueError(f"adapter count reconstruction mismatch for {app}")
        ag = ad_groups[app]
        if ag["n"] != na or ag["xywh"] != ca:
            raise ValueError(f"adapter rows do not reproduce by_group xywh for {app}")
        base_acc, adapter_acc = cb / nb, ca / na
        adapter_xyxy_acc = ag["xyxy"] / ag["n"]
        apps.append({
            "app": app,
            "n": nb,
            "base_xywh_k": cb,
            "base_xywh_acc": round(base_acc, 4),
            "base_xywh_pp": round(base_acc * 100, 2),
            "adapter_xywh_k": ca,
            "adapter_xywh_acc": round(adapter_acc, 4),
            "adapter_xywh_pp": round(adapter_acc * 100, 2),
            "delta_xywh_pp": round((adapter_acc - base_acc) * 100, 2),
            "delta_xywh_pp_exact": (adapter_acc - base_acc) * 100,
            "adapter_xyxy_k": ag["xyxy"],
            "adapter_xyxy_acc": round(adapter_xyxy_acc, 4),
            "adapter_xyxy_pp": round(adapter_xyxy_acc * 100, 2),
            "base_xyxy_pp": None,
        })
    deltas = [a["delta_xywh_pp_exact"] for a in apps]
    base_accs = [a["base_xywh_k"] / a["n"] for a in apps]
    adapter_accs = [a["adapter_xywh_k"] / a["n"] for a in apps]
    adapter_xyxy_accs = [a["adapter_xyxy_k"] / a["n"] for a in apps]
    adapter_xywh_accs = [a["adapter_xywh_k"] / a["n"] for a in apps]
    mean_base = sum(base_accs) / len(apps)
    mean_adapter = sum(adapter_accs) / len(apps)
    cov = sum((x - mean_base) * (y - mean_adapter) for x, y in zip(base_accs, adapter_accs))
    pearson_r = cov / math.sqrt(
        sum((x - mean_base) ** 2 for x in base_accs) * sum((y - mean_adapter) ** 2 for y in adapter_accs))

    def _pearson(xs: list[float], ys: list[float]) -> float:
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        return (sum((x - mx) * (y - my) for x, y in zip(xs, ys))
                / math.sqrt(sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys)))

    adapter_space_r = _pearson(adapter_xywh_accs, adapter_xyxy_accs)

    def _ranks(vals: list[float]) -> list[float]:
        order = sorted(range(len(vals)), key=lambda i: vals[i])
        ranks = [0.0] * len(vals)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and vals[order[j + 1]] == vals[order[i]]:
                j += 1
            avg = (i + j) / 2.0 + 1.0
            for k in range(i, j + 1):
                ranks[order[k]] = avg
            i = j + 1
        return ranks

    rb, ra = _ranks(base_accs), _ranks(adapter_accs)
    mrb, mra = sum(rb) / len(rb), sum(ra) / len(ra)
    spearman_r = (sum((x - mrb) * (y - mra) for x, y in zip(rb, ra))
                  / math.sqrt(sum((x - mrb) ** 2 for x in rb) * sum((y - mra) ** 2 for y in ra)))
    improved = sum(1 for d in deltas if d > 0)
    declined = sum(1 for d in deltas if d < 0)
    equal = sum(1 for d in deltas if d == 0)
    n_apps = len(apps)
    # Exact two-sided sign test against symmetric +/- changes (ties excluded).
    n_non_tie = improved + declined
    sign_p = mcnemar_exact_p(improved, declined) if n_non_tie else 1.0
    sorted_apps = sorted(apps, key=lambda a: (-a["delta_xywh_pp_exact"], a["app"]))
    total_n = sum(a["n"] for a in apps)
    total_base_k = sum(a["base_xywh_k"] for a in apps)
    total_adapter_k = sum(a["adapter_xywh_k"] for a in apps)
    total_adapter_xyxy_k = sum(a["adapter_xyxy_k"] for a in apps)
    return {
        "accuracy_space": "xywh",
        "caveat": (
            "Receipt by_group accuracy is computed from ok_xywh in modal/screenspot_eval.py. "
            "ScreenSpot-Pro boxes are xyxy (scripts/sspro_bbox_check.py), so these per-app "
            "deltas are in the WRONG box space: they reproduce receipt accuracy_xywh "
            "(base 0.4864 -> adapter 0.6629) and NOT the headline xyxy values "
            "(base 0.4111 -> adapter 0.4908, +7.97 pp). Because base@4MP full rows were "
            "overwritten, per-app xyxy deltas for base->adapter are NOT computable from "
            "saved rows. Adapter per-app xyxy is computed from the saved adapter rows and "
            "listed alongside for context; its across-app Pearson r with adapter by_group "
            "xywh is %.4f." % adapter_space_r
        ),
        "n_apps": n_apps,
        "total_n": total_n,
        "by_group_weighted_xywh_base_pp": round(total_base_k / total_n * 100, 2),
        "by_group_weighted_xywh_adapter_pp": round(total_adapter_k / total_n * 100, 2),
        "by_group_weighted_xywh_delta_pp": round((total_adapter_k - total_base_k) / total_n * 100, 2),
        "receipt_accuracy_xywh": {"base": base.get("accuracy_xywh"), "adapter": adapter.get("accuracy_xywh")},
        "receipt_accuracy_xyxy": {"base": base.get("accuracy_xyxy"), "adapter": adapter.get("accuracy_xyxy")},
        "headline_xyxy_delta_pp": round((adapter["accuracy_xyxy"] - base["accuracy_xyxy"]) * 100, 2),
        "adapter_xyxy_overall_from_rows_pp": round(total_adapter_xyxy_k / total_n * 100, 2),
        "unweighted_mean_delta_xywh_pp": round(sum(deltas) / n_apps, 2),
        "median_delta_xywh_pp": round(_percentile(sorted(deltas), 0.5), 2),
        "min_delta_xywh_pp": round(min(deltas), 2),
        "max_delta_xywh_pp": round(max(deltas), 2),
        "improved_xywh": improved,
        "declined_xywh": declined,
        "equal_xywh": equal,
        "sign_test_two_sided_p_xywh": sign_p,
        "pearson_r_base_xywh_vs_adapter_xywh": round(pearson_r, 4),
        "spearman_rho_base_xywh_vs_adapter_xywh": round(spearman_r, 4),
        "adapter_per_app_xywh_vs_xyxy_pearson_r": round(adapter_space_r, 4),
        "biggest_gains_xywh": [
            {k: a[k] for k in ("app", "n", "base_xywh_pp", "adapter_xywh_pp", "delta_xywh_pp")}
            for a in sorted_apps[:5]
        ],
        "smallest_gains_xywh": [
            {k: a[k] for k in ("app", "n", "base_xywh_pp", "adapter_xywh_pp", "delta_xywh_pp")}
            for a in sorted_apps[-5:][::-1]
        ],
        "apps_sorted_by_delta_xywh": [
            {k: a[k] for k in ("app", "n", "base_xywh_pp", "adapter_xywh_pp", "delta_xywh_pp",
                               "adapter_xyxy_pp")}
            for a in sorted_apps
        ],
        "apps_alphabetical": [
            {k: a[k] for k in ("app", "n", "base_xywh_k", "adapter_xywh_k", "base_xywh_pp",
                               "adapter_xywh_pp", "delta_xywh_pp", "adapter_xyxy_k",
                               "adapter_xyxy_pp")}
            for a in apps
        ],
        "sources": {
            "base": "modal/receipts/grounder-v0-pro-4mp-full-base-2026-12-18.json",
            "adapter": "modal/receipts/grounder-v0-pro-4mp-full-adapter-2026-12-18.json",
            "adapter_rows": f"savvy-results-dump/{PRO_ADAPTER_FULL}",
        },
    }


def load_pro_annotations(ann_dir: Path) -> list[tuple[str, dict]]:
    anns: list[tuple[str, dict]] = []
    for p in sorted(ann_dir.glob("*.json")):
        rows = _read_json(p)
        if isinstance(rows, dict):
            rows = rows.get("data") or rows.get("annotations") or []
        for a in rows:
            anns.append((p.stem, a))
    return anns


def _summarize_accuracy(items: list[tuple[bool, float]]) -> dict:
    n = len(items)
    k = sum(1 for ok, _ in items if ok)
    if n == 0:
        return {"n": 0, "correct": 0, "acc": None}
    lo, hi = wilson_interval(k, n) if n >= 1 else (0.0, 1.0)
    return {
        "n": n,
        "correct": k,
        "acc": round(k / n, 4),
        "acc_pp": round(k / n * 100, 2),
        "wilson95_pp": [round(lo * 100, 2), round(hi * 100, 2)],
    }


def compute_taxonomy(dump_dir: Path, ann_dir: Path) -> dict:
    payload = _read_json(dump_dir / PRO_ADAPTER_FULL)
    receipt, rows = payload["receipt"], payload["rows"]
    anns = load_pro_annotations(ann_dir)
    if len(anns) != len(rows):
        raise ValueError(f"annotation count {len(anns)} != row count {len(rows)}")

    # Map rows to annotations: positional (sorted app file order) first;
    # verify instruction + bbox + app, falling back to keyed matching if needed.
    positional_ok = all(
        r["group"] == app and r["instruction"] == a.get("instruction")
        and list(r["bbox"]) == list(a.get("bbox"))
        for r, (app, a) in zip(rows, anns))
    match_mode = "positional_sorted_annotation_files"
    matched = {"instruction": 0, "bbox": 0, "app": 0, "all": 0}
    paired: list[tuple[dict, str, dict]] = []
    if positional_ok:
        for r, (app, a) in zip(rows, anns):
            paired.append((r, app, a))
    else:
        from collections import defaultdict
        buckets: dict[tuple, list] = defaultdict(list)
        for app, a in anns:
            buckets[(app, str(a.get("instruction")), tuple(a.get("bbox") or []))].append((app, a))
        for r in rows:
            key = (r["group"], str(r.get("instruction")), tuple(r.get("bbox") or []))
            if not buckets.get(key):
                raise ValueError(f"unmatched ScreenSpot-Pro row i={r.get('i')} group={r.get('group')}")
            paired.append((r, *buckets[key].pop()))
        match_mode = "keyed_app_instruction_bbox"
    for r, app, a in paired:
        ins_ok = r["instruction"] == a.get("instruction")
        bbox_ok = list(r["bbox"]) == list(a.get("bbox"))
        app_ok = r["group"] == app
        matched["instruction"] += int(ins_ok)
        matched["bbox"] += int(bbox_ok)
        matched["app"] += int(app_ok)
        matched["all"] += int(ins_ok and bbox_ok and app_ok)

    n = len(paired)
    successes = [bool(r.get("ok_xyxy")) for r, _, _ in paired]
    recompute_mismatch = 0
    no_point = 0
    for r, _, a in paired:
        pt = r.get("point")
        if pt is None:
            no_point += 1
            recompute_mismatch += 1
            continue
        ok_re = bool(r.get("bbox")) and r["bbox"][0] <= pt[0] <= r["bbox"][2] and r["bbox"][1] <= pt[1] <= r["bbox"][3]
        if ok_re != bool(r.get("ok_xyxy")):
            recompute_mismatch += 1
    correct = sum(successes)
    acc_xyxy = correct / n

    records: list[dict] = []
    for (r, app, a), ok in zip(paired, successes):
        x1, y1, x2, y2 = [float(v) for v in a["bbox"]]
        area = max(0.0, x2 - x1) * max(0.0, y2 - y1)
        iw, ih = a.get("img_size", [0, 0])
        img_area = float(iw) * float(ih) if iw and ih else 0.0
        rel = area / img_area if img_area > 0 else 0.0
        rec = {
            "ok": ok,
            "app": app,
            "ui_type": str(a.get("ui_type", "unknown")),
            "area_px2": area,
            "rel_area": rel,
            "app_name": a.get("application"),
            "platform": a.get("platform"),
            "img_w": iw,
            "img_h": ih,
        }
        if not ok and r.get("point") is not None:
            dist, dx, dy = bbox_distance(r["point"], a["bbox"])
            rec.update({"dist": dist, "dx": dx, "dy": dy})
        records.append(rec)

    def _area_table(buckets, key: str) -> list[dict]:
        out = []
        for label, lo, hi in buckets:
            items = [(rec["ok"], rec[key]) for rec in records if lo <= rec[key] < hi]
            row = {"bucket": label, **_summarize_accuracy(items)}
            out.append(row)
        return out

    area_table = _area_table(AREA_BUCKETS, "area_px2")
    rel_area_table = _area_table(REL_AREA_BUCKETS, "rel_area")

    ui_types = sorted(set(rec["ui_type"] for rec in records))
    ui_table = {}
    for ut in ui_types:
        items = [(rec["ok"], 0.0) for rec in records if rec["ui_type"] == ut]
        ui_table[ut] = _summarize_accuracy(items)
    if "text" in ui_table and "icon" in ui_table:
        ui_table["text_minus_icon_pp"] = round(
            (ui_table["text"]["acc"] - ui_table["icon"]["acc"]) * 100, 2)

    # ui_type x area cross-tab (shows size/type confounding).
    cross = {}
    for ut in ui_types:
        cross[ut] = {}
        for label, lo, hi in AREA_BUCKETS:
            items = [(rec["ok"], 0.0) for rec in records
                     if rec["ui_type"] == ut and lo <= rec["area_px2"] < hi]
            if items:
                cross[ut][label] = _summarize_accuracy(items)

    failures = [rec for rec in records if not rec["ok"]]
    n_fail = len(failures)
    dist_summary: dict = {"n_failures": n_fail}
    if n_fail:
        dists = sorted(rec["dist"] for rec in failures)
        dxs = [rec["dx"] for rec in failures]
        dys = [rec["dy"] for rec in failures]
        dist_summary.update({
            "inside_or_on_edge_failures": sum(1 for d in dists if d <= 0.0),
            "median_px": round(_percentile(dists, 0.5), 2),
            "mean_px": round(sum(dists) / n_fail, 2),
            "p10_px": round(_percentile(dists, 0.10), 2),
            "p25_px": round(_percentile(dists, 0.25), 2),
            "p75_px": round(_percentile(dists, 0.75), 2),
            "p90_px": round(_percentile(dists, 0.90), 2),
            "max_px": round(dists[-1], 2),
            "buckets": [],
            "near_miss_le_15px": {
                "count": sum(1 for d in dists if d <= NEAR_MISS_PX),
                "share_of_failures": round(sum(1 for d in dists if d <= NEAR_MISS_PX) / n_fail, 4),
                "share_of_all_rows": round(sum(1 for d in dists if d <= NEAR_MISS_PX) / n, 4),
            },
            "if_near_misses_recovered_acc": round(
                (correct + sum(1 for d in dists if d <= NEAR_MISS_PX)) / n, 4),
            "dx_dy": {
                "dx_only_nonzero": sum(1 for x, y in zip(dxs, dys) if x > 0 and y == 0),
                "dy_only_nonzero": sum(1 for x, y in zip(dxs, dys) if x == 0 and y > 0),
                "both_nonzero": sum(1 for x, y in zip(dxs, dys) if x > 0 and y > 0),
                "median_dx_nonzero_px": round(_percentile(sorted([x for x in dxs if x > 0]), 0.5), 2)
                if any(x > 0 for x in dxs) else 0.0,
                "median_dy_nonzero_px": round(_percentile(sorted([y for y in dys if y > 0]), 0.5), 2)
                if any(y > 0 for y in dys) else 0.0,
            },
        })
        for label, lo, hi in DISTANCE_BUCKETS:
            if lo == 0.0:
                cnt = sum(1 for d in dists if 0.0 < d <= hi)
            else:
                cnt = sum(1 for d in dists if lo < d <= hi)
            dist_summary["buckets"].append({
                "bucket": label,
                "count": cnt,
                "share_of_failures": round(cnt / n_fail, 4),
                "share_of_all_rows": round(cnt / n, 4),
            })
        dist_summary["by_ui_type"] = {}
        for ut in ui_types:
            fs = sorted(rec["dist"] for rec in failures if rec["ui_type"] == ut)
            if not fs:
                continue
            near = sum(1 for d in fs if d <= NEAR_MISS_PX)
            dist_summary["by_ui_type"][ut] = {
                "n_failures": len(fs),
                "near_miss_le_15px": near,
                "near_miss_share_of_failures": round(near / len(fs), 4),
                "median_px": round(_percentile(fs, 0.5), 2),
            }
        dist_summary["by_area_bucket"] = {}
        for label, lo, hi in AREA_BUCKETS:
            fs = sorted(rec["dist"] for rec in failures if lo <= rec["area_px2"] < hi)
            if not fs:
                continue
            near = sum(1 for d in fs if d <= NEAR_MISS_PX)
            dist_summary["by_area_bucket"][label] = {
                "n_failures": len(fs),
                "near_miss_le_15px": near,
                "near_miss_share_of_failures": round(near / len(fs), 4),
                "median_px": round(_percentile(fs, 0.5), 2),
            }

    # Image-size spread (context for absolute pixel buckets).
    img_sizes: dict[str, int] = {}
    for _, _, a in paired:
        key = "x".join(str(v) for v in a.get("img_size", []))
        img_sizes[key] = img_sizes.get(key, 0) + 1

    return {
        "n": n,
        "correct": correct,
        "acc_xyxy": round(acc_xyxy, 4),
        "acc_xyxy_exact": acc_xyxy,
        "receipt_accuracy_xyxy": receipt.get("accuracy_xyxy"),
        "reproduces_receipt": round(acc_xyxy, 4) == receipt.get("accuracy_xyxy"),
        "rows_without_point": no_point,
        "ok_xyxy_vs_point_recompute_mismatches": recompute_mismatch,
        "source_rows": f"savvy-results-dump/{PRO_ADAPTER_FULL}",
        "source_receipt": "modal/receipts/grounder-v0-pro-4mp-full-adapter-2026-12-18.json",
        "adapter": receipt.get("adapter"),
        "max_pixels": receipt.get("max_pixels"),
        "annotation_dir": str(ann_dir),
        "annotation_source": "likaixin/ScreenSpot-Pro annotations/*.json (26 apps, 1,581 rows, MIT)",
        "match_mode": match_mode,
        "match_quality": {
            "n_annotations": len(anns),
            "matched_instruction": matched["instruction"],
            "matched_bbox": matched["bbox"],
            "matched_app": matched["app"],
            "matched_all": matched["all"],
        },
        "units_note": (
            "Target area is bbox width*height in original screenshot pixels (ScreenSpot-Pro "
            "bboxes and img_size are original-image pixel coordinates). Relative area divides "
            "by img_size width*height, reported alongside because image sizes vary from "
            "1920-class to 5120x2880. Failure distances are pixel distances from the predicted "
            "point to the nearest bbox edge: dx=max(x1-px,0,px-x2), dy=max(y1-py,0,py-y2), "
            "euclidean=hypot(dx,dy); 0 means inside/on the box (no failures are inside by "
            "definition of correctness)."
        ),
        "ui_type_values": ui_types,
        "ui_type_accuracy": ui_table,
        "area_accuracy_px2": area_table,
        "area_accuracy_relative": rel_area_table,
        "area_x_ui_type": cross,
        "failure_distance": dist_summary,
        "image_size_counts": dict(sorted(img_sizes.items(), key=lambda kv: -kv[1])),
    }


def compute_derived_adapter_resolution(dump_dir: Path, seed: int, resamples: int) -> dict:
    """Paired adapter@4MP vs adapter@8MP on the 260 subset.

    The adapter@4MP 260-subset row file was overwritten, but the subset is the
    first 10 rows per app in sorted-app order; filtering the saved adapter@4MP
    full-set rows to the first 10 per app reproduces the 0.5115 receipt exactly.
    This is a reconstruction from saved rows, clearly labelled, not a new run.
    """
    full = _read_json(dump_dir / PRO_ADAPTER_FULL)
    sub8 = _read_json(dump_dir / PRO_ADAPTER_8MP_SUBSET)
    rows, rows8 = full["rows"], sub8["rows"]
    from collections import Counter
    counts: Counter = Counter()
    sel: list[dict] = []
    for r in rows:
        if counts[r["group"]] < 10:
            sel.append(r)
            counts[r["group"]] += 1
    aligned = sum(1 for a, b in zip(sel, rows8)
                  if a["instruction"] == b["instruction"] and list(a["bbox"]) == list(b["bbox"])
                  and a["group"] == b["group"])
    a4 = [bool(r["ok_xyxy"]) for r in sel]
    a8 = [bool(r["ok_xyxy"]) for r in rows8]
    n = len(a4)
    b4only = sum(1 for x, y in zip(a4, a8) if x and not y)
    c8only = sum(1 for x, y in zip(a4, a8) if y and not x)
    diff_pp = (sum(a8) - sum(a4)) / n * 100.0
    ci = paired_bootstrap_ci([int(y) - int(x) for x, y in zip(a4, a8)], seed=seed, resamples=resamples)
    chi_stat, p_chi = mcnemar_chi2_cc(b4only, c8only)
    return {
        "label": "adapter@8MP minus adapter@4MP, 260-image subset (paired)",
        "n": n,
        "subset_definition": "first 10 rows per app over 26 apps in sorted-app annotation order",
        "row_alignment_with_saved_8mp_file": aligned,
        "derived_4mp_subset_correct": sum(a4),
        "derived_4mp_subset_acc": round(sum(a4) / n, 4),
        "receipt_4mp_subset_acc": 0.5115,
        "derived_4mp_matches_receipt_0.5115": round(sum(a4) / n, 4) == 0.5115,
        "saved_8mp_subset_correct": sum(a8),
        "saved_8mp_subset_acc": round(sum(a8) / n, 4),
        "diff_pp": round(diff_pp, 4),
        "bootstrap_ci95_pp": list(ci),
        "b_only_4mp_correct": b4only,
        "c_only_8mp_correct": c8only,
        "discordant_pairs": b4only + c8only,
        "p_exact_two_sided": mcnemar_exact_p(b4only, c8only),
        "chi2_continuity_corrected": round(chi_stat, 4),
        "p_chi2_continuity_corrected": round(p_chi, 6),
        "p_chi2_sci": f"{p_chi:.3e}",
        "caveat": (
            "The 4MP subset rows are reconstructed by filtering the saved adapter@4MP "
            "full-set rows to the first 10 per app; this reproduces patch receipt "
            "accuracy 0.5115 (133/260) and aligns 260/260 with the saved adapter@8MP "
            "subset rows. The original adapter@4MP subset row file is still missing; "
            "a verification re-run is optional (~$0.20)."
        ),
    }


def compute_missing_and_costs() -> dict:
    missing = [
        {
            "config": "base_1mp_full", "n": 1581, "survives": "aggregate only in modal/PHASE0-SMOKE.md (0.2581)",
            "row_file": "overwritten by filename collision",
            "blocked_comparisons": [
                "paired base@1MP vs base@4MP full-set (resolution effect)",
                "base@1MP error taxonomy / per-app rows",
            ],
        },
        {
            "config": "base_4mp_full", "n": 1581,
            "survives": "receipt by_group + aggregate 0.4111 (grounder-v0-pro-4mp-full-base-2026-12-18.json)",
            "row_file": "overwritten by filename collision",
            "blocked_comparisons": [
                "paired base vs adapter full-set McNemar + bootstrap CI for the headline +7.97 pp",
                "paired per-app tests (only receipt by_group deltas in XYWH space are computable; per-app xyxy deltas need a base row file)",
                "base-vs-adapter error taxonomy (base area/ui_type/distance profile)",
            ],
        },
        {
            "config": "base_4mp_subset", "n": 260, "survives": "aggregate only in modal/PHASE0-SMOKE.md (0.4269)",
            "row_file": "overwritten by filename collision",
            "blocked_comparisons": [
                "paired base vs adapter on the 260 subset",
                "paired base@4MP vs base@8MP on the 260 subset",
            ],
        },
        {
            "config": "base_8mp_subset", "n": 260, "survives": "aggregate only in modal/PHASE0-SMOKE.md (0.4462)",
            "row_file": "overwritten by filename collision",
            "blocked_comparisons": [
                "paired base@4MP vs base@8MP on the 260 subset",
                "paired base vs adapter at 8MP on the 260 subset",
            ],
        },
        {
            "config": "adapter_4mp_subset", "n": 260,
            "survives": "receipt aggregate 0.5115 (grounder-v0-pro-4mp-2026-12-17.json)",
            "row_file": "overwritten by filename collision; reconstructed exactly (133/260) by filtering saved adapter@4MP full rows to first 10 per app",
            "blocked_comparisons": [
                "none for aggregate paired 4MP-vs-8MP adapter subset comparison (derived rows used, with caveat)",
                "original row file still unavailable for independent verification",
            ],
        },
    ]
    def _cost(gpu_hours: float, gpu: str) -> float:
        return round(gpu_hours * RATES[gpu], 2)

    reruns = [
        {"run": "base@4MP full-set", "n": 1581, "gpu": "L4", "gpu_hours": 1.2648,
         "rate_usd_per_h": RATES["L4"], "est_cost_usd": _cost(1.2648, "L4"),
         "unlocks": "paired base-vs-adapter full-set test + CI; base error taxonomy"},
        {"run": "base@1MP full-set", "n": 1581, "gpu": "L4", "gpu_hours": 0.7016,
         "rate_usd_per_h": RATES["L4"], "est_cost_usd": _cost(0.7016, "L4"),
         "unlocks": "paired 1MP-vs-4MP full-set resolution effect"},
        {"run": "base@4MP 260-subset", "n": 260, "gpu": "L4", "gpu_hours": 0.2125,
         "rate_usd_per_h": RATES["L4"], "est_cost_usd": _cost(0.2125, "L4"),
         "unlocks": "paired base-vs-adapter subset; baseline for base 4MP-vs-8MP"},
        {"run": "base@8MP 260-subset", "n": 260, "gpu": "L40S", "gpu_hours": 0.1173,
         "rate_usd_per_h": RATES["L40S"], "est_cost_usd": _cost(0.1173, "L40S"),
         "unlocks": "paired base@4MP vs base@8MP subset; base-vs-adapter at 8MP"},
    ]
    optional = [
        {"run": "adapter@4MP 260-subset", "n": 260, "gpu": "L4", "gpu_hours": 0.2645,
         "rate_usd_per_h": RATES["L4"], "est_cost_usd": _cost(0.2645, "L4"),
         "unlocks": "independent verification of reconstructed adapter@4MP subset rows (not required)"},
    ]
    required_hours = sum(r["gpu_hours"] for r in reruns)
    required_cost = round(sum(r["est_cost_usd"] for r in reruns), 2)
    optional_hours = required_hours + optional[0]["gpu_hours"]
    optional_cost = round(required_cost + optional[0]["est_cost_usd"], 2)
    return {
        "row_file_collision_note": (
            "The original eval filename scheme (model__kind__n.json) collided across "
            "ScreenSpot-Pro runs, so only the latest file per (model, kind, n) survives "
            "in the dump: adapter@4MP full (n=1581) and adapter@8MP subset (n=260). "
            "modal/screenspot_eval.py::_result_name now embeds max_pixels/adapter/stamp, "
            "so any re-run writes unique files."
        ),
        "missing_or_overwritten": missing,
        "minimal_rerun_list": reruns,
        "optional_reruns": optional,
        "totals": {
            "required_gpu_hours": round(required_hours, 4),
            "required_est_cost_usd": required_cost,
            "with_optional_adapter_4mp_subset_gpu_hours": round(optional_hours, 4),
            "with_optional_adapter_4mp_subset_est_cost_usd": optional_cost,
            "rates_usd_per_h": dict(RATES),
            "rate_source": "scripts/bench_table.py (Modal list pricing 2026-12-16)",
        },
    }


def build_report(dump_dir: Path, ann_dir: Path, receipts_dir: Path,
                 seed: int, resamples: int) -> dict:
    v2 = compute_screenspot_v2(dump_dir, seed, resamples)
    pro_acc = compute_pro_accuracies(receipts_dir)
    per_app = compute_per_app_full(receipts_dir, dump_dir)
    taxonomy = compute_taxonomy(dump_dir, ann_dir)
    derived = compute_derived_adapter_resolution(dump_dir, seed, resamples)
    missing = compute_missing_and_costs()
    return {
        "meta": {
            "generated_by": "scripts/paper_stats.py",
            "date": "2026-12-18",
            "seed": seed,
            "bootstrap_resamples": resamples,
            "bootstrap_method": (
                "paired percentile bootstrap over per-sample differences in {-1,0,1}; "
                "fresh stdlib random.Random(seed) per comparison; resamples drawn as exact "
                "multinomial counts via sequential binomialvariate"
            ),
            "p_value_method": (
                "McNemar exact two-sided binomial p (2*P(X<=min(b,c)), p=0.5) and "
                "chi-square with continuity correction (erfc(sqrt(stat/2)))"
            ),
            "wilson_z": Z_95,
            "dump_dir": str(dump_dir),
            "annotations_dir": str(ann_dir),
            "receipts_dir": str(receipts_dir),
            "dump_files": sorted(p.name for p in dump_dir.glob("*.json")),
        },
        "screenspot_v2": v2,
        "screenspot_pro_accuracies": pro_acc,
        "screenspot_pro_per_app_full_4mp": per_app,
        "screenspot_pro_taxonomy_adapter_4mp_full": taxonomy,
        "screenspot_pro_paired_adapter_4mp_vs_8mp_subset": derived,
        "missing_and_reruns": missing,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dump-dir", type=Path, default=DEFAULT_DUMP_DIR)
    ap.add_argument("--annotations-dir", type=Path, default=DEFAULT_ANN_DIR)
    ap.add_argument("--receipts-dir", type=Path, default=DEFAULT_RECEIPTS_DIR)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--seed", type=int, default=SEED)
    ap.add_argument("--resamples", type=int, default=RESAMPLES)
    args = ap.parse_args(argv)

    report = build_report(args.dump_dir, args.annotations_dir, args.receipts_dir,
                          args.seed, args.resamples)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")

    v2 = report["screenspot_v2"]
    print(f"wrote {args.out}")
    print("ScreenSpot-v2 counts strict/lenient:")
    for m, s in v2["models"].items():
        print(f"  {m}: {s['strict_count']}/{s['n']} = {s['strict_acc']:.4f} strict; "
              f"{s['lenient_count']}/{s['n']} = {s['lenient_acc']:.4f} lenient; "
              f"table1 match {s['reproduces_paper_table1']}")
    for mode in ("strict", "lenient"):
        for pair, p in v2["paired"][mode].items():
            print(f"  {mode} {pair}: diff {p['diff_pp']:+.2f} pp "
                  f"CI [{p['bootstrap_ci95_pp'][0]:+.2f}, {p['bootstrap_ci95_pp'][1]:+.2f}] "
                  f"b={p['b_first_correct_second_wrong']} c={p['c_first_wrong_second_correct']} "
                  f"p_exact={p['p_exact_sci']} p_chi2cc={p['p_chi2_continuity_corrected']}")
    print("ScreenSpot-Pro Wilson 95% CIs:")
    for key, s in report["screenspot_pro_accuracies"].items():
        print(f"  {key}: {s['k_correct']}/{s['n']} = {s['accuracy_xyxy']:.4f} "
              f"Wilson [{s['wilson95'][0]:.4f}, {s['wilson95'][1]:.4f}]")
    pa = report["screenspot_pro_per_app_full_4mp"]
    print(f"Per-app full-set (RECEIPT by_group = XYWH, NOT xyxy): "
          f"{pa['improved_xywh']}/{pa['n_apps']} improved, {pa['declined_xywh']} declined, "
          f"{pa['equal_xywh']} equal; weighted {pa['by_group_weighted_xywh_base_pp']}% -> "
          f"{pa['by_group_weighted_xywh_adapter_pp']}% ({pa['by_group_weighted_xywh_delta_pp']:+.2f} pp); "
          f"unweighted mean delta {pa['unweighted_mean_delta_xywh_pp']:+.2f} pp; "
          f"median {pa['median_delta_xywh_pp']:+.2f}; r={pa['pearson_r_base_xywh_vs_adapter_xywh']:.3f}; "
          f"rho={pa['spearman_rho_base_xywh_vs_adapter_xywh']:.3f}; "
          f"sign p={pa['sign_test_two_sided_p_xywh']:.2e}")
    print(f"  headline xyxy delta {pa['headline_xyxy_delta_pp']:+.2f} pp; "
          f"adapter xyxy per-app from rows overall {pa['adapter_xyxy_overall_from_rows_pp']}%; "
          f"adapter xywh-vs-xyxy across-app r={pa['adapter_per_app_xywh_vs_xyxy_pearson_r']:.3f}")
    print("  top gains (xywh):", ", ".join(f"{a['app']} {a['delta_xywh_pp']:+.2f}" for a in pa["biggest_gains_xywh"]))
    print("  smallest gains (xywh):", ", ".join(f"{a['app']} {a['delta_xywh_pp']:+.2f}" for a in pa["smallest_gains_xywh"]))
    tx = report["screenspot_pro_taxonomy_adapter_4mp_full"]
    print(f"Taxonomy adapter@4MP full n={tx['n']} ok={tx['correct']} ({tx['acc_xyxy']:.4f}); "
          f"match all={tx['match_quality']['matched_all']}/{tx['n']}; "
          f"recompute mismatches={tx['ok_xyxy_vs_point_recompute_mismatches']}; ui={tx['ui_type_values']}")
    for label, r in zip([b[0] for b in AREA_BUCKETS], tx["area_accuracy_px2"]):
        print(f"  area {label}: n={r['n']} k={r['correct']} acc={r['acc']} ({r['acc_pp']} pp)")
    print("  ui_type:", {k: v for k, v in tx["ui_type_accuracy"].items() if isinstance(v, dict)})
    fd = tx["failure_distance"]
    print(f"  failures n={fd['n_failures']}; near<=15px={fd['near_miss_le_15px']['count']} "
          f"({fd['near_miss_le_15px']['share_of_failures']*100:.2f}% of failures, "
          f"{fd['near_miss_le_15px']['share_of_all_rows']*100:.2f}% of all); "
          f"median={fd['median_px']} px; p25={fd['p25_px']} p75={fd['p75_px']}; "
          f"if_recovered_acc={fd['if_near_misses_recovered_acc']:.4f}")
    print("  buckets:", ", ".join(f"{b['bucket']}:{b['count']}" for b in fd["buckets"]))
    d = report["screenspot_pro_paired_adapter_4mp_vs_8mp_subset"]
    print(f"Derived paired adapter 8MP vs 4MP subset (n={d['n']}): "
          f"{d['saved_8mp_subset_correct']}/{d['n']} vs {d['derived_4mp_subset_correct']}/{d['n']}, "
          f"diff {d['diff_pp']:+.2f} pp CI [{d['bootstrap_ci95_pp'][0]:+.2f}, {d['bootstrap_ci95_pp'][1]:+.2f}], "
          f"b={d['b_only_4mp_correct']} c={d['c_only_8mp_correct']} p_exact={d['p_exact_two_sided']:.4f}")
    tot = report["missing_and_reruns"]["totals"]
    print(f"Re-run estimate: {tot['required_gpu_hours']:.4f} GPU-h, ${tot['required_est_cost_usd']:.2f} "
          f"(+ optional adapter@4MP subset -> {tot['with_optional_adapter_4mp_subset_est_cost_usd']:.2f})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
