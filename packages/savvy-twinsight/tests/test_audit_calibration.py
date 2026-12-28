"""Calibration tests for twinsight/audit/score.py.

These pin the scorer's thresholds and edge-case behaviour: Cohen's kappa on
hand-computed agreement matrices, the clean_render_rate bar, the single-class
oracle fallback, inter-rater kappa (kappa_irr) boundaries, duplicate/unknown
handling, and annotation loading. Expected kappa values are worked out from
the chance-agreement definition in each case, not copied from the output.

Gate isolation convention: unless a test says otherwise, oracle agreement and
clean rate are held passing so only the gate under test can fail the summary.
"""
from __future__ import annotations

import json

import pytest

from twinsight.audit import score as scorer


def pids(n: int) -> list[str]:
    return [f"p{i}" for i in range(n)]


def make_key(oracle: list[int], properties: list[str] | None = None) -> dict:
    props = properties or ["affordance_state"] * len(oracle)
    return {
        "dataset": "calibration",
        "seed": 7,
        "pairs": {
            pid: {
                "property": prop,
                "base_truth": "yes",
                "twin_truth": "no",
                "oracle_valid": valid,
                "peak_local": 0.5,
                "changed_pixels": 1000,
            }
            for pid, prop, valid in zip(pids(len(oracle)), props, oracle)
        },
    }


def annotations(verified: list[int], defects: list[str] | None = None,
                pair_ids: list[str] | None = None) -> list[dict]:
    ids = pair_ids or pids(len(verified))
    return [
        {
            "pair_id": pid,
            "q1": 1,
            "q2": verified[i],
            "q3": 1,
            "defect": defects[i] if defects else "NONE",
        }
        for i, pid in enumerate(ids)
    ]


def irr_summary(r1: list[int], r2: list[int]) -> dict:
    """Score with the oracle set to r1's verdicts, so the oracle gate passes
    with kappa 1.0 and only kappa_irr can fail the gate."""
    return scorer.score(make_key(list(r1)), annotations(r1), annotations(r2))


# --- Threshold constants -----------------------------------------------------

def test_threshold_constants_are_pinned():
    assert scorer.CLEAN_MIN == 0.9875
    assert scorer.KAPPA_MIN == 0.85
    assert scorer.IRR_MIN == 0.80
    assert scorer.DEFECTS == ("NONE", "BLANK", "CLIPPED", "OVERLAP", "MISMATCH", "OTHER")


# --- cohen_kappa unit behaviour ----------------------------------------------

@pytest.mark.parametrize("a,b,expected", [
    ([1, 1, 0, 0], [1, 1, 0, 0], 1.0),          # perfect agreement
    ([1, 1, 0, 0], [1, 0, 1, 0], 0.0),          # agree 0.5, chance 0.5
    ([1, 1, 0, 0], [0, 0, 1, 1], -1.0),         # perfect disagreement, balanced
    ([1, 1, 1, 0], [1, 1, 0, 0], 0.5),          # agree .75, chance .5
    ([1, 1, 1, 1], [1, 1, 1, 0], 0.0),          # one side constant: chance = agree = .75
    ([1, 1], [0, 0], 0.0),                      # opposite constants: chance 0, agree 0
    ([0, 0, 0, 0, 0, 1], [0, 0, 0, 1, 1, 1], 0.3333),   # agree 2/3, chance 1/2 -> 1/3
    ([0, 0, 0, 1], [0, 0, 1, 0], -0.3333),      # agree .5, chance .625 -> -1/3
])
def test_cohen_kappa_hand_computed(a, b, expected):
    assert scorer.cohen_kappa(a, b) == expected


@pytest.mark.parametrize("a,b", [
    ([], []),
    ([1, 0], [1]),
    ([1, 1, 1], [1, 1, 1]),
    ([0, 0, 0], [0, 0, 0]),
])
def test_cohen_kappa_undefined_cases(a, b):
    # Empty, mismatched lengths, or both sides single-category (p_e = 1).
    assert scorer.cohen_kappa(a, b) is None


def test_cohen_kappa_is_symmetric():
    a, b = [1, 1, 0, 0, 1], [1, 0, 0, 1, 1]
    assert scorer.cohen_kappa(a, b) == scorer.cohen_kappa(b, a)


# --- clean_render_rate threshold ----------------------------------------------

def test_clean_boundary_one_defect_in_eighty_passes():
    defects = ["MISMATCH"] + ["NONE"] * 79
    s = scorer.score(make_key([1] * 80), annotations([1] * 80, defects))
    assert s["clean_render_rate"] == 0.9875
    assert s["verified_rate"] == 1.0          # defect marking does not change verified
    assert s["gate_status"] == "PASS"


def test_clean_boundary_two_defects_in_eighty_fails_on_clean_only():
    defects = ["MISMATCH", "CLIPPED"] + ["NONE"] * 78
    s = scorer.score(make_key([1] * 80), annotations([1] * 80, defects))
    assert s["clean_render_rate"] == 0.975
    assert s["oracle_agreement"] == 1.0
    assert s["gate_status"] == "FAIL"
    assert "clean_render_rate 0.9750 vs 0.9875" in s["gate_reasons"]


def test_clean_threshold_is_a_rate_not_a_count():
    # One defect in 40 is 0.975: below the bar even though the count matches
    # the passing 80-pair case.
    defects = ["BLANK"] + ["NONE"] * 39
    s = scorer.score(make_key([1] * 40), annotations([1] * 40, defects))
    assert s["clean_render_rate"] == 0.975
    assert s["gate_status"] == "FAIL"


def test_clean_perfect_rate_passes():
    s = scorer.score(make_key([1] * 40), annotations([1] * 40))
    assert s["clean_render_rate"] == 1.0
    assert s["gate_status"] == "PASS"


@pytest.mark.parametrize("defect", ["BLANK", "CLIPPED", "OVERLAP", "MISMATCH", "OTHER"])
def test_each_known_defect_counts_non_clean(defect):
    defects = ["NONE"] * 9 + [defect]
    s = scorer.score(make_key([1] * 10), annotations([1] * 10, defects))
    assert s["defects"][defect] == 1
    assert s["defects"]["NONE"] == 9
    assert s["clean_render_rate"] == 0.9


def test_unknown_defect_maps_to_other():
    defects = ["NONE"] * 9 + ["banana"]
    s = scorer.score(make_key([1] * 10), annotations([1] * 10, defects))
    assert s["defects"]["OTHER"] == 1
    assert s["clean_render_rate"] == 0.9


def test_defect_normalisation_case_missing_and_none():
    rows = annotations([1, 1, 1, 1])
    rows[0]["defect"] = "none"
    rows[1]["defect"] = "Clipped"
    del rows[2]["defect"]
    rows[3]["defect"] = None  # str(None).upper() == "NONE" under the scorer's coercion
    s = scorer.score(make_key([1] * 4), rows)
    assert s["defects"]["NONE"] == 3
    assert s["defects"]["CLIPPED"] == 1


def test_defect_and_verified_are_independent_gates():
    # Every pair rejected (q2=0) but no defect marked: clean passes, oracle fails.
    s = scorer.score(make_key([1] * 20), annotations([0] * 20))
    assert s["clean_render_rate"] == 1.0
    assert s["oracle_agreement"] == 0.0
    assert s["gate_status"] == "FAIL"


# --- Oracle gate: mixed oracle uses kappa --------------------------------------

def test_mixed_oracle_perfect_rater_uses_kappa_rule():
    oracle = [1] * 20 + [0] * 20
    s = scorer.score(make_key(oracle), annotations(list(oracle)))
    assert s["kappa_oracle"] == 1.0
    assert s["kappa_oracle_null_reason"] is None
    assert s["gate_rule"] == ["kappa_oracle"]
    assert s["gate_status"] == "PASS"


def _flipped_oracle_rater(flips: int) -> list[int]:
    """Balanced 40-pair oracle; rater flips `flips` oracle-1 pairs to 0.
    Chance stays 0.5, so kappa = 2 * agreement - 1."""
    rater = [1] * 20 + [0] * 20
    for i in range(flips):
        rater[i] = 0
    return rater


def test_kappa_oracle_boundary_085_passes():
    oracle = [1] * 20 + [0] * 20
    s = scorer.score(make_key(oracle), annotations(_flipped_oracle_rater(3)))
    # Agreement 37/40 = 0.925; kappa = (0.925 - 0.5) / 0.5 = 0.85 exactly.
    assert s["kappa_oracle"] == 0.85
    assert s["gate_reasons"][0] == "kappa_oracle 0.850 vs 0.85"
    assert s["gate_status"] == "PASS"


def test_kappa_oracle_just_below_boundary_fails():
    oracle = [1] * 20 + [0] * 20
    s = scorer.score(make_key(oracle), annotations(_flipped_oracle_rater(4)))
    assert s["kappa_oracle"] == 0.8
    assert s["gate_status"] == "FAIL"


def test_constant_rater_against_mixed_oracle_has_kappa_zero():
    oracle = [1] * 10 + [0] * 10
    s = scorer.score(make_key(oracle), annotations([1] * 20))
    assert s["kappa_oracle"] == 0.0
    assert s["gate_status"] == "FAIL"


def test_perfectly_inverted_rater_has_kappa_minus_one():
    oracle = [1, 1, 0, 0] * 5
    inverted = [1 - v for v in oracle]
    s = scorer.score(make_key(oracle), annotations(inverted))
    assert s["kappa_oracle"] == -1.0
    assert s["gate_status"] == "FAIL"


# --- Oracle gate: single-class fallback -----------------------------------------

def test_single_class_oracle_falls_back_to_agreement_boundary():
    # 17/20 agreement = 0.85 exactly; the bar is inclusive.
    rater = [0] * 3 + [1] * 17
    s = scorer.score(make_key([1] * 20), annotations(rater))
    assert s["kappa_oracle"] is None
    assert s["kappa_oracle_null_reason"] == (
        "all sampled pairs pass the peak-local visibility check, so the oracle has one class"
    )
    assert s["gate_rule"] == ["oracle_agreement (kappa_oracle undefined: single-class oracle)"]
    assert s["oracle_agreement"] == 0.85
    assert s["gate_reasons"][0] == "oracle_agreement 0.850 vs 0.85: ok"
    assert s["gate_status"] == "PASS"


def test_single_class_oracle_below_agreement_boundary_fails():
    rater = [0] * 4 + [1] * 16
    s = scorer.score(make_key([1] * 20), annotations(rater))
    assert s["oracle_agreement"] == 0.8
    assert s["gate_reasons"][0] == "oracle_agreement 0.800 vs 0.85: too many pairs rejected"
    assert s["gate_status"] == "FAIL"


def test_single_class_zero_oracle_agreeing_rater_passes():
    s = scorer.score(make_key([0] * 10), annotations([0] * 10))
    assert s["kappa_oracle"] is None
    assert s["oracle_agreement"] == 1.0
    assert s["gate_status"] == "PASS"


def test_fallback_depends_on_annotated_subset_not_whole_key():
    # Key oracle is mixed, but the rater annotated only oracle-1 pairs, so the
    # annotated oracle is single-class and the fallback rule applies.
    oracle = [1] * 10 + [0] * 10
    rows = annotations([1] * 10, pair_ids=pids(10))
    s = scorer.score(make_key(oracle), rows)
    assert s["n_sampled"] == 20
    assert s["n_annotated"] == 10
    assert s["kappa_oracle"] is None
    assert s["gate_rule"] == ["oracle_agreement (kappa_oracle undefined: single-class oracle)"]


def test_one_opposite_oracle_pair_restores_kappa_rule():
    oracle = [1] * 19 + [0]
    s = scorer.score(make_key(oracle), annotations(list(oracle)))
    assert s["kappa_oracle"] == 1.0
    assert s["gate_rule"] == ["kappa_oracle"]


# --- kappa_irr: multi-rater agreement matrices -----------------------------------

@pytest.mark.parametrize("r1,r2,expected", [
    ([1, 1, 0, 0], [1, 1, 0, 0], 1.0),
    ([1, 1, 0, 0], [1, 0, 1, 0], 0.0),
    ([1, 1, 0, 0], [0, 0, 1, 1], -1.0),
    ([1, 0, 1, 0], [1, 1, 0, 0], 0.0),
    ([1, 1, 1, 0, 0], [1, 1, 0, 0, 0], 0.6154),   # agree .8, chance .48
    ([1, 1, 1, 1], [1, 1, 1, 0], 0.0),
    ([1, 1, 1, 1, 0, 0, 0, 0], [1, 1, 1, 0, 0, 0, 0, 1], 0.5),
])
def test_kappa_irr_agreement_matrix(r1, r2, expected):
    assert irr_summary(r1, r2)["kappa_irr"] == expected


def test_kappa_irr_identical_mixed_raters_pass():
    r = [1] * 5 + [0] * 5
    s = irr_summary(r, list(r))
    assert s["kappa_irr"] == 1.0
    assert "kappa_irr 1.000 vs 0.8" in s["gate_reasons"]
    assert s["gate_status"] == "PASS"


def test_kappa_irr_boundary_080_passes():
    # Balanced raters, 18/20 agreement, chance 0.5: kappa = 0.8 exactly.
    r1 = [1] * 10 + [0] * 10
    r2 = list(r1)
    r2[0] = 0
    r2[10] = 1
    s = irr_summary(r1, r2)
    assert s["kappa_irr"] == 0.8
    assert s["gate_status"] == "PASS"


def test_kappa_irr_below_boundary_fails():
    # Two swaps each way: 16/20 agreement, chance 0.5, kappa = 0.6.
    r1 = [1] * 10 + [0] * 10
    r2 = list(r1)
    r2[0] = r2[1] = 0
    r2[10] = r2[11] = 1
    s = irr_summary(r1, r2)
    assert s["kappa_irr"] == 0.6
    assert s["gate_status"] == "FAIL"


def test_kappa_irr_constant_second_rater_scores_zero():
    r1 = [1] * 5 + [0] * 5
    s = irr_summary(r1, [1] * 10)
    assert s["kappa_irr"] == 0.0
    assert s["gate_status"] == "FAIL"


# --- kappa_irr edge cases ----------------------------------------------------------

def test_kappa_irr_absent_without_second_rater():
    s = scorer.score(make_key([1] * 10), annotations([1] * 10))
    assert s["kappa_irr"] is None
    assert "kappa_irr not measured (single rater)" in s["gate_reasons"]
    assert s["gate_status"] == "PASS"


def test_kappa_irr_absent_with_empty_second_rater():
    s = scorer.score(make_key([1] * 10), annotations([1] * 10), [])
    assert s["kappa_irr"] is None
    assert s["gate_status"] == "PASS"


def test_kappa_irr_both_raters_constant_collapses_to_unmeasured():
    # Both raters single-category: Cohen's kappa is undefined (p_e = 1), the
    # scorer stores None, and None is treated as "not measured" rather than a
    # failure. This pins that current behaviour explicitly.
    s = irr_summary([1] * 10, [1] * 10)
    assert s["kappa_irr"] is None
    assert "kappa_irr not measured (single rater)" in s["gate_reasons"]
    assert s["gate_status"] == "PASS"


def test_kappa_irr_no_overlap_is_unmeasured():
    r2 = annotations([1, 0], pair_ids=["x0", "x1"])
    s = scorer.score(make_key([1, 0]), annotations([1, 0]), r2)
    assert s["kappa_irr"] is None


def test_kappa_irr_partial_overlap_uses_intersection_only():
    r1 = [1, 0, 1, 0, 1, 0, 1, 0, 1, 0]
    r2_rows = annotations([1, 0, 1, 0], pair_ids=pids(4))
    s = scorer.score(make_key(r1), annotations(r1), r2_rows)
    assert s["kappa_irr"] == 1.0


def test_kappa_irr_partial_overlap_disagreement():
    r1 = [1, 0, 1, 0, 1, 0, 1, 0, 1, 0]
    r2_rows = annotations([0, 1, 0, 1], pair_ids=pids(4))
    s = scorer.score(make_key(r1), annotations(r1), r2_rows)
    assert s["kappa_irr"] == -1.0
    assert s["gate_status"] == "FAIL"


def test_kappa_irr_unknown_r2_pairs_are_ignored():
    r1 = [1, 1, 0, 0]
    clean = irr_summary(r1, list(r1))
    r2_rows = annotations(list(r1)) + annotations([0, 1], pair_ids=["zz", "zy"])
    s = scorer.score(make_key(r1), annotations(r1), r2_rows)
    assert s["kappa_irr"] == clean["kappa_irr"] == 1.0


def test_kappa_irr_duplicate_r2_rows_last_wins():
    r1 = annotations([1, 0], pair_ids=["p0", "p1"])
    r2 = [
        {"pair_id": "p0", "q1": 1, "q2": 1, "q3": 1, "defect": "NONE"},
        {"pair_id": "p0", "q1": 1, "q2": 0, "q3": 1, "defect": "NONE"},  # last wins
        {"pair_id": "p1", "q1": 1, "q2": 0, "q3": 1, "defect": "NONE"},
    ]
    s = scorer.score(make_key([1, 0]), r1, r2)
    # Effective r2 = [0, 0] against r1 = [1, 0]: agreement .5, chance .5, kappa 0.
    assert s["kappa_irr"] == 0.0


def test_kappa_irr_malformed_r2_rows_do_not_raise():
    r1 = annotations([1, 0], pair_ids=["p0", "p1"])
    r2 = [
        {"q1": 1, "q2": 1, "q3": 1},                                  # no pair_id
        {"pair_id": ["bad"], "q1": 1, "q2": 1, "q3": 1},             # unhashable
        {"pair_id": "p0", "q1": 1, "q2": 0, "q3": 1, "defect": "NONE"},
        {"pair_id": "p1", "q1": 1, "q2": 0, "q3": 1, "defect": "NONE"},
    ]
    s = scorer.score(make_key([1, 0]), r1, r2)
    assert s["kappa_irr"] == 0.0


# --- Primary rater duplicates and unknown pairs ------------------------------------

def test_duplicate_primary_last_wins_and_is_counted():
    rows = [
        {"pair_id": "p0", "q1": 1, "q2": 1, "q3": 1, "defect": "NONE"},
        {"pair_id": "px", "q1": 1, "q2": 1, "q3": 1, "defect": "NONE"},
        {"pair_id": "p0", "q1": 1, "q2": 0, "q3": 1, "defect": "BLANK"},
        {"pair_id": "px", "q1": 1, "q2": 1, "q3": 1, "defect": "NONE"},
        {"pair_id": "p1", "q1": 1, "q2": 1, "q3": 1, "defect": "NONE"},
    ]
    s = scorer.score(make_key([1, 1]), rows)
    assert s["n_sampled"] == 2
    assert s["n_annotated"] == 2
    assert s["n_duplicate_annotations"] == 1
    assert s["duplicate_pair_ids"] == ["p0"]
    assert s["unknown_pair_ids"] == ["px"]
    assert s["verified_rate"] == 0.5
    assert s["defects"]["BLANK"] == 1
    assert s["defects"]["NONE"] == 1
    assert s["clean_render_rate"] == 0.5


def test_duplicate_ids_reported_in_first_duplicate_order():
    rows = annotations([1, 1], pair_ids=["p0", "p1"])
    rows += annotations([1], pair_ids=["p1"])
    rows += annotations([1], pair_ids=["p0"])
    rows += annotations([1], pair_ids=["p1"])
    s = scorer.score(make_key([1, 1]), rows)
    assert s["duplicate_pair_ids"] == ["p1", "p0"]
    assert s["n_duplicate_annotations"] == 3
    assert s["n_annotated"] == 2


def test_unknown_pair_ids_listed_once_including_missing_id():
    rows = annotations([1], pair_ids=["zz"])
    rows += annotations([1], pair_ids=["zz"])
    rows.append({"q1": 1, "q2": 1, "q3": 1, "defect": "NONE"})  # pair_id -> None
    s = scorer.score(make_key([1]), rows)
    assert s["n_annotated"] == 0
    assert s["unknown_pair_ids"] == ["zz", None]


def test_duplicate_keeps_first_seen_position_in_disagreements():
    rows = [
        {"pair_id": "p1", "q1": 1, "q2": 0, "q3": 1, "defect": "NONE"},
        {"pair_id": "p0", "q1": 1, "q2": 0, "q3": 1, "defect": "NONE"},
        {"pair_id": "p1", "q1": 1, "q2": 0, "q3": 1, "defect": "MISMATCH"},
    ]
    s = scorer.score(make_key([1, 1]), rows)
    assert [d["pair_id"] for d in s["disagreements"]] == ["p1", "p0"]


# --- Verified definition -------------------------------------------------------------

@pytest.mark.parametrize("row", [
    {"pair_id": "p0", "q1": 0, "q2": 1, "q3": 1, "defect": "NONE"},
    {"pair_id": "p0", "q1": 1, "q2": 0, "q3": 1, "defect": "NONE"},
    {"pair_id": "p0", "q1": 1, "q2": 1, "q3": 0, "defect": "NONE"},
    {"pair_id": "p0", "q1": 1, "q3": 1, "defect": "NONE"},
])
def test_any_failed_question_means_unverified(row):
    s = scorer.score(make_key([1]), [row])
    assert s["verified_rate"] == 0.0
    assert len(s["disagreements"]) == 1


def test_verified_uses_truthiness_of_answers():
    # The review sheet exports int 0/1; the scorer coerces with bool(), so any
    # non-empty string (even "no") counts as a yes. Pinned as current behaviour.
    rows = [
        {"pair_id": "p0", "q1": 1, "q2": "no", "q3": 1, "defect": "NONE"},
        {"pair_id": "p1", "q1": 1, "q2": "", "q3": 1, "defect": "NONE"},
    ]
    s = scorer.score(make_key([1, 1]), rows)
    assert s["verified_rate"] == 0.5
    assert [d["pair_id"] for d in s["disagreements"]] == ["p1"]


# --- Per-property, disagreements, rounding, empty --------------------------------------

def test_per_property_breakdown():
    props = (["affordance_state"] * 4) + (["modal_occlusion"] * 4)
    verified = [1, 1, 0, 0, 1, 0, 0, 0]
    s = scorer.score(make_key([1] * 8, props), annotations(verified))
    assert s["per_property"] == {
        "affordance_state": {"n": 4, "verified": 2, "verified_rate": 0.5},
        "modal_occlusion": {"n": 4, "verified": 1, "verified_rate": 0.25},
    }


def test_disagreement_payload_shape():
    rows = [{"pair_id": "p0", "q1": 1, "q2": 0, "q3": 1, "defect": "CLIPPED", "note": "cut off"}]
    s = scorer.score(make_key([1]), rows)
    assert len(s["disagreements"]) == 1
    d = s["disagreements"][0]
    assert d["pair_id"] == "p0"
    assert d["property"] == "affordance_state"
    assert d["annotation"] == {"q1": 1, "q2": 0, "q3": 1, "defect": "CLIPPED", "note": "cut off"}
    assert d["key"] == {
        "base_truth": "yes", "twin_truth": "no", "oracle_valid": 1, "peak_local": 0.5,
    }


def test_rates_are_rounded_to_four_places():
    rows = annotations([1, 1, 0], defects=["NONE", "NONE", "BLANK"])
    s = scorer.score(make_key([1, 1, 1]), rows)
    assert s["verified_rate"] == 0.6667
    assert s["clean_render_rate"] == 0.6667
    assert s["oracle_agreement"] == 0.6667


def test_empty_annotations_fail_closed():
    s = scorer.score(make_key([1, 1]), [])
    assert s["n_annotated"] == 0
    assert s["verified_rate"] == 0.0
    assert s["clean_render_rate"] == 0.0
    assert s["oracle_agreement"] == 0.0
    assert s["kappa_oracle"] is None
    assert s["defects"] == {d: 0 for d in scorer.DEFECTS}
    assert s["per_property"] == {}
    assert s["disagreements"] == []
    assert s["gate_status"] == "FAIL"


def test_summary_carries_dataset_schema_and_seed():
    s = scorer.score(make_key([1]), annotations([1]))
    assert s["schema"] == "twinsight.audit.summary/1"
    assert s["dataset"] == "calibration"
    assert s["seed"] == 7


# --- Loading and writing annotations ------------------------------------------------------

def _write_json(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_load_annotations_bare_list_and_wrapped(tmp_path):
    rows = [{"pair_id": "p0", "q1": 1}]
    bare = _write_json(tmp_path / "bare.json", rows)
    wrapped = _write_json(tmp_path / "wrapped.json", {"annotations": rows})
    assert scorer.load_annotations(bare) == rows
    assert scorer.load_annotations(wrapped) == rows


def test_load_annotations_rater_filter(tmp_path):
    rows = [
        {"pair_id": "p0", "rater": "r1"},
        {"pair_id": "p1", "rater": "r2"},
        {"pair_id": "p2"},
    ]
    path = _write_json(tmp_path / "ann.json", {"annotations": rows})
    assert scorer.load_annotations(path) == rows
    # Rows without a rater field pass any rater filter (defaulted to the filter).
    assert scorer.load_annotations(path, rater="r1") == [rows[0], rows[2]]
    assert scorer.load_annotations(path, rater="r2") == [rows[1], rows[2]]


def test_write_creates_parents_and_round_trips(tmp_path):
    summary = scorer.score(make_key([1]), annotations([1]))
    out = tmp_path / "nested" / "deep" / "summary.json"
    returned = scorer.write(summary, out)
    assert returned == out
    assert json.loads(out.read_text(encoding="utf-8")) == summary
