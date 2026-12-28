from __future__ import annotations

import csv
import json
from pathlib import Path

from ..score.metrics import Cell, signal_detection

HEAD = ["Model", "Base acc", "Twin acc", "Grounded (pair)", "Prior-guess", "Blind-fail", "n"]


def _pct(x: float) -> str:
    return f"{100 * x:.0f}%"


def _ci(c) -> str:
    return f"{_pct(c[0])}–{_pct(c[1])}"


def table(rows: list[list[str]], head: list[str]) -> str:
    out = ["| " + " | ".join(head) + " |", "|" + "|".join("---" for _ in head) + "|"]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(out)


def summary_row(name: str, cell: Cell) -> list[str]:
    return [name, f"{_pct(cell.base_correct / max(cell.n_pairs, 1))} ({_ci(cell.base_ci)})",
            f"{_pct(cell.twin_correct / max(cell.n_pairs, 1))} ({_ci(cell.twin_ci)})",
            f"{_pct(cell.pair_accuracy)} ({_ci(cell.pair_ci)})",
            _pct(cell.prior_guess / max(cell.n_pairs, 1)),
            _pct(cell.blind_fail / max(cell.n_pairs, 1)),
            str(cell.n_pairs)]


def guardrails(cells: dict[str, Cell]) -> list[str]:
    """Advice is emitted only where the interval supports it."""
    rules = []
    checks = {
        "affordance_state": ("Never assume a primary action is live: re-read its disabled state "
                             "before clicking, and expect a stale screenshot to be wrong."),
        "modal_occlusion": ("Re-check occlusion after opening a dialog: the same button can be "
                            "present and unreachable, and a hit test beats a bounding box."),
        "duplicate_label": ("Disambiguate by container and state, not by label text: duplicate "
                            "labels are common and the first match is often the dead one."),
        "scroll_dependence": ("Never act on a control that is not fully inside the viewport; "
                              "partial clipping predicts a missed click."),
        "density_counting": ("Count with a row iterator over the DOM, not by looking: "
                             "visual counting degrades as density rises."),
        "focus_state": ("Read focus from the accessibility tree or activeElement, not from the "
                        "focus ring in a screenshot."),
        "selection_state": ("Verify the selected tab with a state query; highlighted-versus-"
                            "selected is a classic screenshot misread."),
    }
    for prop, text in checks.items():
        cell = cells.get(prop)
        if cell and cell.pair_accuracy < 0.80 and cell.n_pairs >= 10:
            rules.append(text)
    if not rules:
        rules.append("No property fell below 80% pair accuracy at this sample size; "
                     "guardrail text is withheld rather than asserted.")
    return rules


def ablation(per_property: dict) -> dict:
    """Single-frame vs paired accuracy.

    A single-frame evaluator sees one screenshot per call, which is exactly what the
    base variant is, so this arm is scored from the same predictions at no extra
    cost: it is an exact re-scoring, not a simulation of a weaker model.
    """
    rows = {}
    for prop, c in per_property.items():
        unpaired = c.base_correct / c.n_pairs if c.n_pairs else 0.0
        rows[prop] = {"unpaired": unpaired, "paired": c.pair_accuracy,
                      "delta": c.pair_accuracy - unpaired, "n_pairs": c.n_pairs}
    alln = sum(r["n_pairs"] for r in rows.values())
    allu = sum(r["unpaired"] * r["n_pairs"] for r in rows.values())
    allp = sum(r["paired"] * r["n_pairs"] for r in rows.values())
    overall = {"unpaired": allu / alln if alln else 0.0,
               "paired": allp / alln if alln else 0.0,
               "delta": (allp - allu) / alln if alln else 0.0,
               "n_pairs": alln}
    return {"per_property": rows, "overall": overall}


def write(results: dict, out_dir: Path, meta: dict) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    name = meta["run_name"]
    lines = [f"# TwinSight failure map — {name}", ""]

    if meta.get("synthetic"):
        lines += ["> **SYNTHETIC RUN.** Predictions come from built-in stand-ins, not from any "
                  "model endpoint. This run proves the pipeline; it measures nothing about a "
                  "VLM. Re-run with `OPENROUTER_API_KEY` set for real numbers. (A separate "
                  "40-pair live subset with Nemotron 3.5 Super VL free is tracked in "
                  "`reports/live-sample-nemotron/`.)", ""]

    lines += [
        f"- pairs: **{meta['n_pairs']}** across {len(meta['properties'])} properties",
        f"- images: {meta['n_images']} rendered at 1280x720, zero network requests per page",
        f"- providers: pinned, `allow_fallbacks: false`, serving provider recorded per call",
        f"- models: " + ", ".join(f"`{m}`" for m in meta["models"]),
        "",
        "## Headline",
        "",
        table([summary_row(k, v["overall"]) for k, v in results.items()],
              HEAD),
        "",
        "`Grounded` means both screenshots in a pair were answered correctly. A model that "
        "answers from habit scores on `Base acc` and collapses on `Twin acc`; the gap between "
        "them is the state blindness this benchmark measures.",
        "",
    ]

    for name_, res in results.items():
        ab = res["ablation"]
        lines += [f"## {name_}: unpaired ablation", "",
                  "A single-frame evaluator sees one screenshot per call — which is the base "
                  "variant — so this is an exact re-scoring of the same predictions, not a "
                  "simulated weaker model.", "",
                  table([[p, _pct(v["unpaired"]), _pct(v["paired"]), f"{100 * v['delta']:+.0f}pp"]
                         for p, v in sorted(ab["per_property"].items(),
                                            key=lambda kv: kv[1]["delta"])],
                        ["Property", "Unpaired (one frame)", "Paired (grounded)", "Delta"]),
                  "",
                  f"Overall: single-frame scoring reads **{_pct(ab['overall']['unpaired'])}** "
                  f"against **{_pct(ab['overall']['paired'])}** when both frames are required — "
                  f"it overstates accuracy by **{100 * (ab['overall']['unpaired'] - ab['overall']['paired']):.0f}pp**. "
                  f"That gap is what the twin design buys; a single-frame benchmark reports the "
                  f"left-hand column.", ""]

    for name_, res in results.items():
        cells = res["per_property"]
        lines += [f"## {name_}: per property", "",
                  table([[c.property, _pct(c.pair_accuracy) + f" ({_ci(c.pair_ci)})",
                          _pct(c.base_correct / max(c.n_pairs, 1)),
                          _pct(c.twin_correct / max(c.n_pairs, 1)),
                          f"{c.mcnemar_p:.3f}", str(c.n_pairs)]
                         for c in sorted(cells.values(), key=lambda x: x.pair_accuracy)],
                        ["Property", "Pair acc", "Base", "Twin", "McNemar p", "n"]), ""]
        sdt = res.get("sdt")
        if sdt:
            lines += [f"Signal detection on binary items: d′ = **{sdt['d_prime']}**, "
                      f"criterion c = **{sdt['criterion']}** "
                      f"(hit {_pct(sdt['hit_rate'])}, false alarm {_pct(sdt['false_alarm_rate'])}). "
                      f"Low d′ means the model cannot see the difference; large |c| means it is "
                      f"answering from the prior.", ""]

    ctrls = {k: v for k, v in results.items() if "fingerprint" in v}
    if ctrls:
        lines += ["## Control arms (pre-registered fingerprints)", "",
                  table([[k, "PASS" if v["fingerprint"][0] else "FAIL", v["fingerprint"][1]]
                         for k, v in ctrls.items()],
                        ["Control", "Fingerprint", "Detail"]), "",
                  "`control_blank` sees nothing. `control_ocr` reads only the strings on "
                  "screen, so every property it wins is answerable without pixels: it takes "
                  "`label_swap` (the answer is itself a string) and `density_counting` (the "
                  "text layer already lists the visible rows), and refuses the six that need "
                  "geometry or state. `control_a11y` reads only the accessibility tree and "
                  "refuses the three decided by pixels.", ""]

    lines += ["## Guardrails (emitted only where the interval supports it)", ""]
    for name_, res in results.items():
        lines.append(f"**{name_}**")
        lines += [f"- {r}" for r in res["guardrails"]]
        lines.append("")

    path = out_dir / "failure_map.md"
    path.write_text("\n".join(lines), encoding="utf-8")

    with open(out_dir / "failure_map.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["model", "property", "n_pairs", "grounded", "prior_guess", "anti_prior",
                    "blind_fail", "base_correct", "twin_correct", "pair_acc",
                    "ci_low", "ci_high", "mcnemar_p"])
        for name_, res in results.items():
            for c in res["per_property"].values():
                w.writerow([name_, c.property, c.n_pairs, c.grounded, c.prior_guess,
                            c.anti_prior, c.blind_fail, c.base_correct, c.twin_correct,
                            round(c.pair_accuracy, 4), round(c.pair_ci[0], 4),
                            round(c.pair_ci[1], 4), round(c.mcnemar_p, 5)])

    slim = {k: {"overall": {kk: vv for kk, vv in vars(v["overall"]).items()},
                "per_property": {p: vars(c) for p, c in v["per_property"].items()},
                "sdt": v.get("sdt"), "guardrails": v["guardrails"],
                "ablation": v["ablation"], "unable": v.get("unable"),
                "fingerprint": v.get("fingerprint")}
            for k, v in results.items()}
    (out_dir / "failure_map.json").write_text(json.dumps(slim, indent=2), encoding="utf-8")
    return path


def _unable(rows: list[dict]) -> dict[str, float]:
    """Fraction of each property's predictions that are the string "unable"."""
    seen: dict[str, list[bool]] = {}
    for r in rows:
        seen.setdefault(r["property"], []).append(r["pred"] == "unable")
    return {p: sum(v) / len(v) for p, v in seen.items()}


def score_all(predictions: list[dict], tasks: list[dict]) -> dict:
    from ..score.metrics import decompose
    from ..validate import controls

    by_tier: dict[str, list[dict]] = {}
    meta = {t["id"]: t for t in tasks}
    for p in predictions:
        t = meta[p["task_id"]]
        by_tier.setdefault(p["tier"], []).append({
            "pair_id": t["pair_id"], "property": t["property"], "variant": t["variant"],
            "pred": p["pred"], "gt": t["ground_truth"], "answer_type": t["answer_type"],
        })

    out = {}
    for tier, rows in by_tier.items():
        res = decompose(rows)
        res["sdt"] = signal_detection(rows)
        res["guardrails"] = guardrails(res["per_property"])
        res["ablation"] = ablation(res["per_property"])
        res["unable"] = _unable(rows)
        if tier in controls.expectations():
            res["fingerprint"] = controls.fingerprint_ok(
                tier, res["per_property"], res["unable"])
        out[tier] = res
    return out
