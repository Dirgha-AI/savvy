"""Adversarial Gate/Scoring robustness (Team TwinSight Worker 3).

Each test pins behaviour that the pre-fix code got wrong:

1. ``gate.integrity`` pooled unparseable/error rates over controls diluted a
   live model's failures, and ``error_rate`` was computed but never gated.
   The existing single integrity check now uses the worst per-engine rate
   among served (non-control) engines and gates ``error_rate`` under that same
   check entry -- no new check, so the demo stays at 37 checks.
2. ``prompts._shallow`` salvaged short prose as a label answer for every
   question type, and ``metrics.is_correct`` truncated floats (``7.9`` matched
   ``7``) and crashed on ``inf``.
3. ``audit.score`` double-counted repeated ``pair_id`` annotation entries.
   Duplicates are now deduplicated deterministically: last entry wins.
"""
from __future__ import annotations

import pytest

from twinsight.audit import score as audit_scorer
from twinsight.gate import build_baseline, compare, integrity
from twinsight.runner.prompts import parse_answer
from twinsight.score.metrics import decompose, is_correct

USAGE = {"prompt_tokens": 10, "completion_tokens": 5}


def _results(n=10):
    rows = []
    for i in range(n):
        rows.append({"pair_id": f"p{i}", "property": "affordance_state", "variant": "base",
                     "pred": "yes", "gt": "yes", "answer_type": "binary"})
        rows.append({"pair_id": f"p{i}", "property": "affordance_state", "variant": "twin",
                     "pred": "no", "gt": "no", "answer_type": "binary"})
    res = decompose(rows)
    meta = {"run_name": "r", "synthetic": True, "name": "ds", "n_pairs": n, "digest": "abc"}
    return {"m": res}, meta


def _served(engine, pred="yes", finish="stop"):
    return {"engine": engine, "tier": engine, "pred": pred,
            "served_model": "openai/gpt-x", "requested_model": "openai/gpt-x",
            "usage": dict(USAGE), "finish_reason": finish}


def _control(engine="control_blank", pred="yes"):
    return {"engine": engine, "tier": engine, "pred": pred,
            "served_model": None, "usage": None, "finish_reason": "control"}


def _integrity_checks(verdict):
    return [c for c in verdict["checks"] if c["scope"] == "integrity"]


# --- 1. Gate integrity: worst per-engine rate, error_rate gated, same count --

def test_pooled_rate_no_longer_dilutes_live_engine_unparseable():
    # Old behaviour: 2/10 served unparseable pooled with 90 clean controls
    # read as 0.02 and passed the 0.05 limit.
    preds = ([_served("live_model", pred="unparseable")] * 2
             + [_served("live_model")] * 8
             + [_control()] * 90)
    integ = integrity(preds)
    assert integ["unparseable_rate"] == pytest.approx(0.02)       # pooled preserved
    assert integ["worst_unparseable_rate"] == pytest.approx(0.2)  # live engine seen
    assert integ["worst_unparseable_engine"] == "live_model"
    assert integ["per_engine"]["live_model"] == {
        "n": 10, "unparseable_rate": 0.2, "error_rate": 0.0}

    results, meta = _results()
    base = build_baseline(results, meta, integrity([]))
    verdict = compare(results, base, meta, integ)
    assert verdict["status"] == "fail"
    checks = _integrity_checks(verdict)
    assert len(checks) == 1                       # no new check entry added
    assert not checks[0]["ok"]
    assert "unparseable rate 0.200" in checks[0]["detail"]


def test_error_rate_is_gated_under_the_same_integrity_check():
    # Old behaviour: error_rate was computed and never gated at all.
    preds = ([_served("live_model", finish="error")] * 5
             + [_served("live_model")] * 5
             + [_control()] * 90)
    integ = integrity(preds)
    assert integ["error_rate"] == pytest.approx(0.05)
    assert integ["worst_error_rate"] == pytest.approx(0.5)
    assert integ["worst_error_engine"] == "live_model"

    results, meta = _results()
    base = build_baseline(results, meta, integrity([]))
    verdict = compare(results, base, meta, integ)
    assert verdict["status"] == "fail"
    checks = _integrity_checks(verdict)
    assert len(checks) == 1                       # same single entry as before
    assert "error rate 0.500" in checks[0]["detail"]
    assert "unparseable rate" in checks[0]["detail"]


def test_error_rate_gated_even_for_hand_built_pooled_integrity_dict():
    # No worst-* fields (e.g. an old/hand-built integrity dict): the pooled
    # error_rate must still gate, under the same single check.
    results, meta = _results()
    base = build_baseline(results, meta, integrity([]))
    integ = {"n": 10, "unparseable_rate": 0.0, "error_rate": 0.5,
             "served_calls": 0, "served_drift": 0, "missing_usage": 0}
    verdict = compare(results, base, meta, integ)
    assert verdict["status"] == "fail"
    checks = _integrity_checks(verdict)
    assert len(checks) == 1
    assert not checks[0]["ok"]


def test_clean_served_engine_passes_and_control_rows_do_not_gate():
    # Controls are not served engines: a clean served engine passes even if
    # control rows are unparseable, and the parity run keeps one integrity check.
    preds = [_served("live_model")] * 10 + [_control(pred="unparseable")] * 10
    integ = integrity(preds)
    assert integ["worst_unparseable_rate"] == 0.0
    assert "control_blank" not in integ["per_engine"]

    results, meta = _results()
    base = build_baseline(results, meta, integrity([]))
    verdict = compare(results, base, meta, integ)
    assert verdict["status"] == "pass"
    assert len(_integrity_checks(verdict)) == 1


def test_no_engine_labels_falls_back_to_pooled_rate():
    # "When available": with no engine/tier/served labels there is no
    # per-engine rate, so the pooled rate gates exactly as before.
    preds = [{"pred": "unparseable", "finish_reason": "stop"}] + [
        {"pred": "yes", "finish_reason": "stop"} for _ in range(9)]
    integ = integrity(preds)
    assert integ["worst_unparseable_rate"] is None
    assert integ["unparseable_rate"] == pytest.approx(0.1)

    results, meta = _results()
    base = build_baseline(results, meta, integrity([]))
    verdict = compare(results, base, meta, integ)
    assert verdict["status"] == "fail"
    assert len(_integrity_checks(verdict)) == 1


def test_offline_engine_worst_rate_used_when_no_served_model_recorded():
    # Synthetic/offline records carry engine labels but no served_model: their
    # worst rate is used rather than diluting them with controls (demo parity
    # is unaffected -- the demo synthetic engine is at 0.0).
    preds = ([{"engine": "synthetic_blind", "tier": "synthetic_blind",
               "pred": "unparseable", "served_model": None, "finish_reason": "synthetic"}] * 2
             + [{"engine": "synthetic_blind", "tier": "synthetic_blind",
                 "pred": "yes", "served_model": None, "finish_reason": "synthetic"}] * 8
             + [_control()] * 90)
    integ = integrity(preds)
    assert integ["worst_unparseable_rate"] == pytest.approx(0.2)
    assert integ["worst_unparseable_engine"] == "synthetic_blind"


# --- 2. Prompts fallback + is_correct exact-integer parsing -----------------

@pytest.mark.parametrize("raw,answer_type,expected", [
    # Short prose is a salvaged label ONLY for label questions.
    ("Work Email", "label", "work email"),
    ("Work Email", "binary", "unparseable"),
    ("Work Email", "count", "unparseable"),
    ("Work Email", None, "unparseable"),
    ("Continue", "label", "continue"),
    ("Continue", "binary", "unparseable"),
    ("The continue button is visible", "label", "the continue button is visible"),
    ("The continue button is visible", "binary", "unparseable"),
    ("The continue button is visible", "count", "unparseable"),
    # Bare yes/no extraction is retained for binary questions.
    ("yes", "binary", "yes"),
    ("The answer is yes.", "binary", "yes"),
    # Count: exact integers only, never truncated floats or digit prose.
    ("7", "count", "7"),
    ("The count is 7", "count", "7"),
    ("7.9", "count", "unparseable"),
    ("There are 7.9 items here", "count", "unparseable"),
    ("seven", "count", "unparseable"),
    ('{"answer": 7}', "count", "7"),
    ('{"answer": 7.0}', "count", "7"),
    ('{"answer": 7.9}', "count", "unparseable"),
    ('{"answer": "7"}', "count", "7"),
])
def test_parse_answer_is_answer_type_aware(raw, answer_type, expected):
    assert parse_answer(raw, answer_type) == expected


def test_count_parsing_never_truncates_or_crashes():
    # Old behaviour: int(float("7.9")) == 7 matched, and "inf" raised
    # OverflowError straight through decompose().
    assert not is_correct("7.9", "7", "count")
    assert not is_correct("7.1", "7", "count")
    assert not is_correct("-7.9", "-7", "count")
    assert is_correct("7.0", "7", "count")        # integral float is exact
    assert is_correct("7", "7", "count")
    assert is_correct("007", "7", "count")
    assert not is_correct("seven", "7", "count")
    for bad in ("inf", "-inf", "nan", "1e400", "infinity"):
        assert not is_correct(bad, "7", "count")  # must not raise
        assert not is_correct("7", bad, "count")  # gt side must not raise either

    rows = [{"pair_id": "p0", "property": "density_counting", "variant": "base",
             "pred": "inf", "gt": "7", "answer_type": "count"},
            {"pair_id": "p0", "property": "density_counting", "variant": "twin",
             "pred": "7.9", "gt": "7", "answer_type": "count"}]
    res = decompose(rows)                          # would have crashed before
    assert res["overall"].base_correct == 0
    assert res["overall"].twin_correct == 0


# --- 3. Audit scoring: deterministic dedupe, last wins ----------------------

def _audit_key(n=10):
    return {"dataset": "d", "seed": 42,
            "pairs": {f"p{i}": {"property": "affordance_state", "base_truth": "yes",
                                "twin_truth": "no", "oracle_valid": 1,
                                "peak_local": 0.4, "changed_pixels": 2000}
                      for i in range(n)}}


def _ann(pid, verified=True, defect="NONE"):
    return {"pair_id": pid, "q1": 1, "q2": 1 if verified else 0, "q3": 1,
            "defect": defect, "rater": "r1"}


def test_audit_duplicate_pair_id_last_entry_wins():
    # Old behaviour: the rejected duplicate was counted as an 11th annotation
    # (n=11, clean 10/11 -- a spurious FAIL). Last wins: p0 is the clean entry.
    ann = [_ann("p0", verified=False, defect="MISMATCH")] \
        + [_ann(f"p{i}") for i in range(1, 10)] \
        + [_ann("p0", verified=True, defect="NONE")]
    s = audit_scorer.score(_audit_key(), ann)
    assert s["n_annotated"] == 10
    assert s["n_duplicate_annotations"] == 1
    assert s["duplicate_pair_ids"] == ["p0"]
    assert s["clean_render_rate"] == 1.0
    assert s["verified_rate"] == 1.0
    assert s["gate_status"] == "PASS"
    assert s["per_property"]["affordance_state"]["n"] == 10
    assert all(d["pair_id"] != "p0" for d in s["disagreements"])


def test_audit_duplicate_pair_id_last_rejection_wins_and_counts_once():
    # Last entry rejects p0: counted once, in defects and disagreements once.
    ann = [_ann(f"p{i}") for i in range(10)] \
        + [_ann("p0", verified=False, defect="MISMATCH")]
    s = audit_scorer.score(_audit_key(), ann)
    assert s["n_annotated"] == 10
    assert s["n_duplicate_annotations"] == 1
    assert s["duplicate_pair_ids"] == ["p0"]
    assert s["defects"]["MISMATCH"] == 1
    assert [d["pair_id"] for d in s["disagreements"]] == ["p0"]
    assert s["gate_status"] == "FAIL"


def test_audit_identical_duplicates_and_unknowns_counted_once():
    ann = [_ann(f"p{i}") for i in range(10)] \
        + [_ann("p3"), _ann("p3"),
           {"pair_id": "nope", "q1": 1, "q2": 1, "q3": 1, "defect": "NONE"},
           {"pair_id": "nope", "q1": 1, "q2": 1, "q3": 1, "defect": "NONE"}]
    s = audit_scorer.score(_audit_key(), ann)
    assert s["n_annotated"] == 10
    assert s["n_duplicate_annotations"] == 2
    assert s["duplicate_pair_ids"] == ["p3"]
    assert s["unknown_pair_ids"] == ["nope"]
    assert s["clean_render_rate"] == 1.0


def test_audit_second_rater_duplicates_do_not_change_irr():
    # Two-class ratings so kappa is defined (single-class kappa is None).
    def rows():
        return [_ann(f"p{i}", verified=i < 5,
                     defect="NONE" if i < 5 else "MISMATCH") for i in range(10)]

    plain = audit_scorer.score(_audit_key(), rows(), rows())
    duplicated = audit_scorer.score(_audit_key(), rows(), rows() + rows())
    assert duplicated["kappa_irr"] == plain["kappa_irr"] == 1.0
    assert duplicated["n_annotated"] == plain["n_annotated"] == 10


def test_audit_second_rater_conflicting_duplicates_last_wins_for_irr():
    # r2 is deduped last-wins exactly like r1: a repeated r2 row overrides the
    # earlier one (and enters IRR once), it does not double-count or break it.
    def rows():
        return [_ann(f"p{i}", verified=i < 5,
                     defect="NONE" if i < 5 else "MISMATCH") for i in range(10)]

    # Last r2 entry flips p0 to rejected: r1=[1x5,0x5] vs r2=[0,1,1,1,1,0x5]
    # agreement 0.9, pe 0.5 -> kappa 0.8.
    flipped_last = rows() + [_ann("p0", verified=False, defect="MISMATCH")]
    s = audit_scorer.score(_audit_key(), rows(), flipped_last)
    assert s["kappa_irr"] == 0.8

    # Reversed: the flipped entry is first, the agreeing entry is last -> 1.0.
    flipped_first = [_ann("p0", verified=False, defect="MISMATCH")] + rows()
    s = audit_scorer.score(_audit_key(), rows(), flipped_first)
    assert s["kappa_irr"] == 1.0

    # Malformed duplicate r2 rows (no/unhashable pair_id) are ignored for IRR
    # rather than raising out of the scorer.
    malformed = rows() + rows() + [{"q1": 1, "q2": 1, "q3": 1},
                                   {"pair_id": ["not-hashable"], "q1": 1, "q2": 1, "q3": 1}]
    s = audit_scorer.score(_audit_key(), rows(), malformed)
    assert s["kappa_irr"] == 1.0
