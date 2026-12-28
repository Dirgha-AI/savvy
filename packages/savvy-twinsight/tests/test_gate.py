from __future__ import annotations

import json

import pytest

from twinsight.gate import (SCHEMA, build_baseline, compare, dataset_digest,
                            integrity, load_baseline)
from twinsight.score.metrics import decompose


def _results(base_ok: int, twin_ok: int, n: int = 10, prop: str = "affordance_state"):
    """Build a result dict whose pair accuracy is min(base_ok, twin_ok)/n."""
    rows = []
    for i in range(n):
        rows.append({"pair_id": f"p{i}", "property": prop, "variant": "base",
                     "pred": "yes", "gt": "yes" if i < base_ok else "no",
                     "answer_type": "binary"})
        rows.append({"pair_id": f"p{i}", "property": prop, "variant": "twin",
                     "pred": "no" if i < twin_ok else "yes", "gt": "no",
                     "answer_type": "binary"})
    res = decompose(rows)
    res["guardrails"] = []
    return {"m": res}, {"run_name": "r", "synthetic": True, "name": "ds", "n_pairs": n,
                        "digest": "abc"}


def test_baseline_roundtrip(tmp_path):
    results, meta = _results(9, 9)
    base = build_baseline(results, meta, integrity([]))
    assert base["schema"] == SCHEMA
    p = tmp_path / "b.json"
    p.write_text(json.dumps(base))
    assert load_baseline(p)["models"]["m"]["pair_accuracy"] == 0.9


def test_rejects_foreign_schema(tmp_path):
    p = tmp_path / "b.json"
    p.write_text(json.dumps({"schema": "something-else"}))
    with pytest.raises(ValueError):
        load_baseline(p)


def test_pass_at_parity():
    results, meta = _results(9, 9)
    base = build_baseline(results, meta, integrity([]))
    v = compare(results, base, meta, integrity([]))
    assert v["status"] == "pass"


def test_fails_on_accuracy_drop_beyond_tolerance():
    good, meta = _results(9, 9)
    base = build_baseline(good, meta, integrity([]))
    worse, _ = _results(9, 3)          # twin accuracy collapses 0.9 -> 0.3
    v = compare(worse, base, meta, integrity([]))
    assert v["status"] == "fail"
    assert any("m/overall" == c["scope"] for c in v["failing"])
    assert any(c["scope"] == "m/affordance_state" for c in v["failing"])


def test_small_drop_inside_tolerance_passes():
    good, meta = _results(10, 10)
    base = build_baseline(good, meta, integrity([]))
    near, _ = _results(10, 9)          # 0.10 drop is exactly the boundary
    v = compare(near, base, meta, integrity([]), tolerance=0.10)
    assert v["status"] == "pass"
    v2 = compare(near, base, meta, integrity([]), tolerance=0.05)
    assert v2["status"] == "fail"


def test_fails_when_dataset_digest_changes():
    good, meta = _results(9, 9)
    base = build_baseline(good, meta, integrity([]))
    moved = dict(meta, digest="different")
    v = compare(good, base, moved, integrity([]))
    assert v["status"] == "fail"
    assert any(c["scope"] == "dataset" for c in v["failing"])


def test_fails_when_coverage_shrinks():
    good, meta = _results(9, 9, n=10)
    base = build_baseline(good, meta, integrity([]))
    small, meta2 = _results(4, 4, n=5)
    meta2 = dict(meta2, digest="abc")
    v = compare(small, base, meta2, integrity([]))
    assert any("coverage shrank" in c["detail"] for c in v["failing"])


def test_fails_on_synthetic_real_mismatch():
    good, meta = _results(9, 9)
    base = build_baseline(good, meta, integrity([]))
    real = dict(meta, synthetic=False)
    v = compare(good, base, real, integrity([]))
    assert any("provenance" in c["detail"] for c in v["failing"])


def test_integrity_flags_serving_drift_and_missing_usage():
    preds = [
        {"pred": "yes", "served_model": "some/other-model", "requested_model": "x/y",
         "usage": {"prompt_tokens": 1, "completion_tokens": 1}, "finish_reason": "stop"},
        {"pred": "unparseable", "served_model": "x/y", "requested_model": "x/y",
         "usage": None, "finish_reason": "stop"},
    ]
    integ = integrity(preds)
    assert integ["served_drift"] == 1
    assert integ["missing_usage"] == 1
    assert integ["unparseable_rate"] == 0.5


def test_integrity_rules_fail_the_gate():
    good, meta = _results(9, 9)
    base = build_baseline(good, meta, integrity([]))   # baseline recorded with no served calls
    assert base["integrity"]["served_calls"] == 0

    # Only drift is wrong here: usage is present, parse rate is zero, accuracy unchanged.
    bad = integrity([{"pred": "yes", "served_model": "anthropic/claude-haiku-5.5",
                      "requested_model": "anthropic/claude-sonnet-5.5",
                      "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                      "finish_reason": "stop"}])
    assert bad["served_drift"] == 1
    assert bad["missing_usage"] == 0

    v = compare(good, base, meta, bad)
    assert v["status"] == "fail"
    assert any(c["scope"] == "integrity" and "served by an unexpected model" in c["detail"]
               for c in v["failing"])


def test_drift_tolerates_routing_suffixes_but_not_substitution():
    same = integrity([{"pred": "yes", "served_model": "anthropic/claude-sonnet-5.5",
                       "requested_model": "anthropic/claude-sonnet-5.5:free",
                       "usage": {"prompt_tokens": 1}, "finish_reason": "stop"}])
    assert same["served_drift"] == 0
    swapped = integrity([{"pred": "yes", "served_model": "anthropic/claude-haiku-5.5",
                          "requested_model": "anthropic/claude-sonnet-5.5",
                          "usage": {"prompt_tokens": 1}, "finish_reason": "stop"}])
    assert swapped["served_drift"] == 1


def test_drift_compares_the_model_identifier_not_its_name_tail():
    # Same model, different decoration: not drift.
    same = integrity([{"pred": "yes", "served_model": " OpenAI/GPT-4o ",
                       "requested_model": "openai/gpt-4o:free",
                       "usage": {"prompt_tokens": 1}, "finish_reason": "stop"}])
    assert same["served_drift"] == 0
    # Same tail, different vendor: drift, even though a tail comparison would pass it.
    swapped = integrity([{"pred": "yes", "served_model": "azure/gpt-4o",
                          "requested_model": "openai/gpt-4o",
                          "usage": {"prompt_tokens": 1}, "finish_reason": "stop"}])
    assert swapped["served_drift"] == 1


def test_dataset_digest_is_stable_and_content_sensitive(tmp_path):
    root = tmp_path / "ds"
    (root / "images").mkdir(parents=True)
    (root / "tasks.jsonl").write_text('{"id":"a"}\n')
    (root / "images" / "a.png").write_bytes(b"one")
    d1 = dataset_digest(root)
    assert d1 == dataset_digest(root)
    (root / "images" / "a.png").write_bytes(b"two")
    assert dataset_digest(root) != d1
