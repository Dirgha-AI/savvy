from __future__ import annotations

import math

import pytest

from twinsight.generate.factory import PROPERTIES, build_pairs, make_base, mutate
from twinsight.runner.prompts import build_prompt, parse_answer
from twinsight.score.metrics import (decompose, is_correct, mcnemar_exact,
                                     signal_detection, wilson)
from twinsight.validate import truth_spec


def test_every_property_flips_at_spec_level():
    for prop in PROPERTIES:
        base = make_base(prop, 3, "light", "comfortable")
        twin = mutate(base)
        b = truth_spec.truth(base, prop)
        t = truth_spec.truth(twin, prop)
        assert b != t, f"{prop} did not flip ({b!r})"
        assert b not in {"none", "ambiguous"}, f"{prop} base truth degenerate: {b!r}"
        assert t not in {"none", "ambiguous"}, f"{prop} twin truth degenerate: {t!r}"


def test_twin_differs_by_one_property_only():
    for prop in PROPERTIES:
        base = make_base(prop, 1, "dark", "compact")
        twin = mutate(base)
        assert twin.twin_of == base.id
        assert twin.hash != base.hash
        assert twin.property == base.property


def test_pair_ids_and_counts():
    pairs = build_pairs(2)
    assert len(pairs) == 2 * len(PROPERTIES)
    ids = [b.id for b, _ in pairs]
    assert len(ids) == len(set(ids))


def test_wilson_brackets_estimate():
    lo, hi = wilson(6, 10)
    assert lo < 0.6 < hi
    assert hi - lo > 0.4  # n=10 is genuinely uninformative


def test_mcnemar_known_values():
    assert mcnemar_exact(0, 0) == 1.0
    assert math.isclose(mcnemar_exact(5, 5), 1.0, abs_tol=1e-9)
    assert mcnemar_exact(12, 1) < 0.01


def test_decompose_counts_all_four_cells():
    rows = []
    cases = [("p1", True, True), ("p2", True, False), ("p3", False, True), ("p4", False, False)]
    for pid, b, t in cases:
        for variant, ok in (("base", b), ("twin", t)):
            rows.append({"pair_id": pid, "property": "affordance_state", "variant": variant,
                         "pred": "yes" if ok else "no",
                         "gt": "yes" if variant == "base" else "no",
                         "answer_type": "binary"})
    res = decompose(rows)
    cell = res["per_property"]["affordance_state"]
    assert (cell.grounded, cell.prior_guess, cell.anti_prior, cell.blind_fail) == (1, 1, 1, 1)
    assert cell.n_pairs == 4


def test_signal_detection_separates_blind_from_biased():
    always_yes = [{"answer_type": "binary", "gt": g, "pred": "yes"} for g in ("yes", "no") * 10]
    sdt = signal_detection(always_yes)
    assert sdt is not None
    assert abs(sdt["d_prime"]) < 0.2          # no sensitivity
    assert sdt["criterion"] < -0.5            # strongly biased toward "yes"


@pytest.mark.parametrize("raw,expected", [
    ('{"answer": "yes"}', "yes"),
    ('```json\n{"answer": "no"}\n```', "no"),
    ('{"answer": 7}', "7"),
    ("The answer is yes.", "yes"),
    ("", "unparseable"),
    ("I cannot determine that from the image provided here.", "unparseable"),
])
def test_parser(raw, expected):
    assert parse_answer(raw) == expected


def test_answer_matching_is_type_aware():
    assert is_correct("Yes", "yes", "binary")
    assert is_correct("7", "7", "count")
    assert not is_correct("seven", "7", "count")
    assert is_correct("Work Email", "work email", "label")


def test_prompt_names_the_target():
    task = {"instruction": "Is it enabled?", "image_size": [1280, 720], "ask": "Continue"}
    p = build_prompt(task)
    assert "Continue" in p and "1280x720" in p and "JSON" in p


def test_dataset_manifest_lists_properties_in_sorted_order():
    import json
    from pathlib import Path
    manifest = json.loads((Path(__file__).resolve().parents[1]
                           / "datasets/twinsight-v0.3/dataset.json").read_text(encoding="utf-8"))
    assert manifest["properties"] == sorted(PROPERTIES)
