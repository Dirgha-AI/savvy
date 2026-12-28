from __future__ import annotations

import pytest

from twinsight.audit import score as scorer
from twinsight.audit.sample import change_stats
from twinsight.validate import a11y

ARIA = """- text: Acme Console
- tab "Overview" [selected]
- button "Billing"
- button "Help"
- heading "Account details" [level=2]
- text: Password
- textbox "Password"
- button "Continue" [disabled]
- button "Cancel"
"""


def test_a11y_reads_disabled_state():
    assert a11y.truth(ARIA, None, "affordance_state", "Continue") == "no"


def test_a11y_reads_enabled_state():
    aria = ARIA.replace(' [disabled]', '')
    assert a11y.truth(aria, None, "affordance_state", "Continue") == "yes"


def test_a11y_reads_selected_tab():
    assert a11y.truth(ARIA, None, "selection_state", "") == "overview"


def test_a11y_refuses_geometry_properties():
    for prop in ("modal_occlusion", "scroll_dependence", "density_counting"):
        assert a11y.truth(ARIA, None, prop, "Continue") == "unable"


def test_a11y_duplicate_label_picks_the_live_one():
    aria = ('- button "Continue"\n- button "Continue" [disabled]\n')
    assert a11y.truth(aria, None, "duplicate_label", "Continue") == "first"


def test_a11y_label_swap_ignores_chrome():
    assert a11y.truth(ARIA, None, "label_swap", "") == "continue"


def test_kappa_is_undefined_for_a_single_class():
    assert scorer.cohen_kappa([1, 1, 1, 1], [1, 1, 1, 1]) is None


def test_kappa_perfect_agreement_with_two_classes():
    assert scorer.cohen_kappa([1, 1, 0, 0], [1, 1, 0, 0]) == 1.0


def test_kappa_zero_when_agreement_is_chance():
    assert scorer.cohen_kappa([1, 1, 0, 0], [1, 0, 1, 0]) == 0.0


def _summary(n=40, rejected=0, defect="NONE"):
    key = {"dataset": "d", "seed": 42,
           "pairs": {f"p{i}": {"property": "affordance_state", "base_truth": "yes",
                               "twin_truth": "no", "oracle_valid": 1,
                               "peak_local": 0.4, "changed_pixels": 2000}
                     for i in range(n)}}
    ann = [{"pair_id": f"p{i}", "q1": 1, "q2": 1 if i >= rejected else 0, "q3": 1,
            "defect": defect if i < rejected else "NONE", "rater": "r1"} for i in range(n)]
    return scorer.score(key, ann)


def test_clean_audit_passes():
    s = _summary()
    assert s["gate_status"] == "PASS"
    assert s["kappa_oracle"] is None            # oracle single-class, human agrees
    assert s["oracle_agreement"] == 1.0


def test_rejections_fail_the_gate_and_record_disagreements():
    s = _summary(rejected=5, defect="MISMATCH")
    assert s["gate_status"] == "FAIL"
    assert len(s["disagreements"]) == 5
    assert s["clean_render_rate"] == pytest.approx(0.875)


def test_threshold_boundary_allows_one_bad_pair_in_eighty():
    assert _summary(n=80, rejected=1, defect="MISMATCH")["gate_status"] == "PASS"
    assert _summary(n=80, rejected=2, defect="MISMATCH")["gate_status"] == "FAIL"


def test_second_rater_changes_irr():
    key = {"dataset": "d", "seed": 1,
           "pairs": {f"p{i}": {"property": "p", "base_truth": "yes", "twin_truth": "no",
                               "oracle_valid": 1, "peak_local": 0.3, "changed_pixels": 900}
                     for i in range(10)}}
    r1 = [{"pair_id": f"p{i}", "q1": 1, "q2": 1, "q3": 1, "defect": "NONE"} for i in range(10)]
    r2 = [{"pair_id": f"p{i}", "q1": 1, "q2": 1 if i < 5 else 0, "q3": 1,
           "defect": "NONE" if i < 5 else "MISMATCH"} for i in range(10)]
    s = scorer.score(key, r1, r2)
    assert s["kappa_irr"] is not None
    assert s["gate_status"] == "FAIL"           # irr 0.0 below 0.80


def test_change_stats_sees_a_small_localised_edit(tmp_path):
    from PIL import Image, ImageDraw
    a = Image.new("RGB", (640, 360), "white")
    b = a.copy()
    ImageDraw.Draw(b).rectangle([20, 20, 120, 56], fill="#2f5cf6")
    pa, pb = tmp_path / "a.png", tmp_path / "b.png"
    a.save(pa); b.save(pb)
    s = change_stats(pa, pb)
    assert s["valid"] == 1
    assert s["peak_local"] > 0.05


def test_change_stats_rejects_an_identical_pair(tmp_path):
    from PIL import Image
    pa, pb = tmp_path / "a.png", tmp_path / "b.png"
    Image.new("RGB", (320, 200), "white").save(pa)
    Image.new("RGB", (320, 200), "white").save(pb)
    assert change_stats(pa, pb)["valid"] == 0
