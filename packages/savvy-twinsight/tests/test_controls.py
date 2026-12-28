from __future__ import annotations

import json
import re
from pathlib import Path

from twinsight.generate.factory import PROPERTIES, make_base
from twinsight.pipeline import _text_layer
from twinsight.render.templates import render_html
from twinsight.score.metrics import Cell
from twinsight.validate import truth_dom
from twinsight.validate.controls import (A11yOracle, BlankCanvas, OCROnly, expectations,
                                         fingerprint_ok)

DATASET = (Path(__file__).resolve().parent.parent / "datasets" / "twinsight-v0.3"
           / "tasks.jsonl")


def _cell(prop: str, grounded: int, n: int = 10) -> Cell:
    return Cell(property=prop, n_pairs=n, grounded=grounded, prior_guess=n - grounded,
                anti_prior=0, blind_fail=n - grounded, base_correct=n, twin_correct=grounded)


def _tasks() -> list[dict]:
    assert DATASET.exists(), f"missing {DATASET}; run `python -m twinsight build`"
    return [json.loads(l) for l in DATASET.read_text().splitlines() if l]


def test_ocr_expectation_covers_every_non_text_property():
    """The docstring and README both say six; the registry has to say six too."""
    exp = expectations()["control_ocr"]
    assert set(exp["collapses_on"]) == set(PROPERTIES) - set(exp["may_succeed_on"])
    assert len(exp["collapses_on"]) == 6


def test_fingerprint_rejects_a_control_that_did_not_collapse():
    cells = {p: _cell(p, 0) for p in PROPERTIES}
    cells["scroll_dependence"] = _cell("scroll_dependence", 9)
    ok, why = fingerprint_ok("control_ocr", cells)
    assert not ok and "scroll_dependence" in why


def test_fingerprint_rejects_an_oracle_that_answers_a_geometry_question():
    cells = {p: _cell(p, 10) for p in PROPERTIES}
    unable = {p: 1.0 for p in PROPERTIES}
    unable["density_counting"] = 0.0
    ok, why = fingerprint_ok("control_a11y", cells, unable)
    assert not ok and "density_counting" in why


def test_blank_canvas_matches_its_fingerprint():
    assert fingerprint_ok("control_blank", {p: _cell(p, 0) for p in PROPERTIES})[0]


def test_tabs_expose_state_and_a_labelled_panel():
    spec = make_base("selection_state", 3, "light", "comfortable")
    html = render_html(spec)
    sel = spec.widget.selected_tab
    assert html.count('aria-selected="true"') == 1
    assert 'role="tablist" aria-label="Sections"' in html
    assert f'id="tab{sel}"' in html
    assert f'aria-labelledby="tab{sel}"' in html
    assert 'role="tabpanel"' in html
    assert 'aria-controls="ts-panel"' in html
    assert 'id="ts-panel"' in html


def test_rendered_css_defines_every_token_it_uses():
    for prop in PROPERTIES:
        html = render_html(make_base(prop, 5, "dark", "compact"))
        used = set(re.findall(r"var\(--([a-z_]+)\)", html))
        defined = set(re.findall(r"--([a-z_]+):", html))
        assert used <= defined, f"{prop}: undefined tokens {sorted(used - defined)}"


def test_text_layer_and_geometry_agree_on_the_visibility_boundary():
    rows = [{"index": i, "bbox": {"w": 10, "h": 20}, "visible_fraction": f}
            for i, f in enumerate((1.0, 0.995, 0.9, 0.0))]
    empty = {"actions": [], "fields": [], "tabs": [], "rows": rows, "focused": None}
    assert _text_layer(empty)["rows"] == ["0"]
    assert truth_dom.truth(empty, "density_counting") == "1"


def test_controls_match_registered_fingerprints_on_the_dataset():
    tasks = _tasks()
    preds = [c.ask(None, t)
             for c in (BlankCanvas(), OCROnly(), A11yOracle()) for t in tasks]
    from twinsight.report.failure_map import score_all

    res = score_all(preds, tasks)
    for name, r in res.items():
        ok, why = r["fingerprint"]
        assert ok, f"{name}: {why}"

    ocr, tree = res["control_ocr"], res["control_a11y"]
    assert ocr["per_property"]["density_counting"].pair_accuracy == 1.0
    assert ocr["per_property"]["label_swap"].pair_accuracy == 1.0
    assert ocr["unable"]["scroll_dependence"] == 1.0
    for prop in ("affordance_state", "modal_occlusion", "focus_state", "duplicate_label",
                 "selection_state", "scroll_dependence"):
        assert ocr["per_property"][prop].pair_accuracy == 0.0
    for prop in ("modal_occlusion", "scroll_dependence", "density_counting"):
        assert tree["unable"][prop] == 1.0
    for prop in ("affordance_state", "duplicate_label", "selection_state", "focus_state",
                 "label_swap"):
        assert tree["per_property"][prop].pair_accuracy == 1.0
