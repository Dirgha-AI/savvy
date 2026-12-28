"""Issue #1: master-seed independence for datasets built with hashed seeds.

Legacy ``seed_mode="offset"`` (the default) derives the per-pair seed as
``master_seed + index`` and therefore reuses the same base templates across
adjacent master seeds; that behaviour is pinned here because the shipped
v0.3 dataset digest depends on it. ``seed_mode="hashed"`` derives the
per-pair seed as SHA-256(master_seed, prop, index), and these tests prove
zero base-template overlap across master seeds for the exercised seeds.
"""
from __future__ import annotations

import hashlib
import itertools

import pytest

from twinsight.generate.factory import PROPERTIES, build_pairs, derive_seed, make_base
from twinsight.validate import truth_spec

MASTERS = (0, 1, 7, 8, 42, 2026)
THEMES = ("light", "dark")
DENSITIES = ("comfortable", "compact")


def _fingerprint(spec):
    """A base template's identity: property plus widget content. Theme,
    density and id are excluded so the offset-mode overlap (same widget built
    under a different index/theme) is actually visible to the test."""
    return (spec.property, spec.widget.model_dump_json())


def _fingerprints(master_seed: int, n: int, seed_mode: str) -> set:
    return {_fingerprint(base) for base, _ in build_pairs(n, seed=master_seed,
                                                          seed_mode=seed_mode)}


# --- derive_seed: pinned payload, domain separation, strict typing ---------

def test_derive_seed_matches_pinned_sha256_payload():
    expected = int.from_bytes(
        hashlib.sha256(b"twinsight-seed-v1:7:label_swap:0").digest()[:8], "big")
    assert derive_seed(7, "label_swap", 0) == expected
    assert derive_seed(7, "label_swap", 0) == 9097207325864456105


@pytest.mark.parametrize("master_seed,prop,index", [
    (7, "label_swap", 0),
    (8, "label_swap", 0),                                # master seed varies
    (7, "affordance_state", 0),                          # property varies
    (7, "label_swap", 1),                                # index varies
])
def test_derive_seed_is_deterministic(master_seed, prop, index):
    assert derive_seed(master_seed, prop, index) == derive_seed(master_seed, prop, index)


def test_derive_seed_separates_every_component():
    base = derive_seed(7, "label_swap", 0)
    assert derive_seed(8, "label_swap", 0) != base
    assert derive_seed(7, "affordance_state", 0) != base
    assert derive_seed(7, "label_swap", 1) != base


def test_derive_seed_values_are_distinct_across_the_exercised_grid():
    triples = [(m, p, i) for m in MASTERS for p in PROPERTIES for i in range(16)]
    derived = [derive_seed(m, p, i) for m, p, i in triples]
    assert len(set(derived)) == len(triples)
    assert all(d >= 0 for d in derived)


@pytest.mark.parametrize("args", [
    ("7", "label_swap", 0), (7.0, "label_swap", 0), (True, "label_swap", 0),
    (7, 3, 0), (7, "label_swap", "0"), (7, "label_swap", 1.5),
    (7, "label_swap", False),
])
def test_derive_seed_rejects_non_int_components(args):
    with pytest.raises(TypeError):
        derive_seed(*args)


# --- legacy offset mode: default, byte-for-byte, and knowingly overlapping -

def test_offset_is_the_default_and_rebuilds_the_legacy_pairs():
    legacy = []
    for prop in PROPERTIES:
        for i in range(3):
            base = make_base(prop, 7 + i, THEMES[i % 2], DENSITIES[(i // 2) % 2])
            legacy.append((base.id, base.hash, base.widget.model_dump_json()))
    for pairs in (build_pairs(3, seed=7), build_pairs(3, seed=7, seed_mode="offset")):
        rebuilt = [(b.id, b.hash, b.widget.model_dump_json()) for b, _ in pairs]
        assert rebuilt == legacy
    default_ids = [b.id for b, _ in build_pairs(2, seed=7)]
    assert default_ids[0] == "affordance_state-007-lc"


def test_offset_mode_really_does_overlap_across_master_seeds():
    # The teeth of the zero-overlap proof below: master 7 index 1 and master
    # 8 index 0 both build from per-pair seed 8, so offset templates collide.
    overlap = _fingerprints(7, 4, "offset") & _fingerprints(8, 4, "offset")
    assert overlap
    for prop in PROPERTIES:
        via_master_7 = make_base(prop, 8, "light", "comfortable")
        via_master_8 = make_base(prop, 8, "dark", "compact")
        assert _fingerprint(via_master_7) == _fingerprint(via_master_8)


# --- hashed mode: zero overlap, repeatable, well-formed --------------------

def test_hashed_mode_has_zero_template_overlap_across_master_seeds():
    by_master = {m: _fingerprints(m, 16, "hashed") for m in MASTERS}
    for m, fps in by_master.items():
        # No collisions within a master seed either: 8 properties x 16 pairs.
        assert len(fps) == 16 * len(PROPERTIES), m
    for a, b in itertools.combinations(MASTERS, 2):
        assert not (by_master[a] & by_master[b]), f"masters {a}/{b} share templates"


def test_hashed_mode_pairs_are_repeatable_and_ids_unique():
    first = build_pairs(4, seed=99, seed_mode="hashed")
    second = build_pairs(4, seed=99, seed_mode="hashed")
    assert [(b.id, b.hash, t.id, t.hash) for b, t in first] == [
        (b.id, b.hash, t.id, t.hash) for b, t in second]
    base_ids = [b.id for b, _ in first]
    assert len(set(base_ids)) == len(base_ids)


def test_hashed_mode_uses_the_derived_seed_in_ids():
    pairs = build_pairs(3, seed=7, seed_mode="hashed")
    for prop in PROPERTIES:
        derived = derive_seed(7, prop, 0)
        # Each property's index-0 pair is that property's first pair built.
        first_for_prop = next(b for b, _ in pairs if b.property == prop)
        assert first_for_prop.id.startswith(f"{prop}-{derived}-")


def test_hashed_templates_differ_from_offset_templates_for_same_master():
    assert _fingerprints(7, 4, "hashed").isdisjoint(_fingerprints(7, 4, "offset"))
    hashed_first, offset_first = build_pairs(1, seed=7, seed_mode="hashed")[0][0], \
        build_pairs(1, seed=7)[0][0]
    assert _fingerprint(hashed_first) != _fingerprint(offset_first)


def test_every_property_still_flips_under_hashed_seeds():
    for base, twin in build_pairs(2, seed=123, seed_mode="hashed"):
        assert twin.twin_of == base.id
        assert base.hash != twin.hash
        assert truth_spec.truth(base, base.property) != truth_spec.truth(twin, base.property)
        assert truth_spec.truth(twin, base.property) not in {"none", "ambiguous"}


@pytest.mark.parametrize("seed_mode", ["random", "", "HASHED", None, 7])
def test_build_pairs_rejects_unknown_seed_mode(seed_mode):
    with pytest.raises(ValueError, match="unknown seed_mode"):
        build_pairs(1, seed=7, seed_mode=seed_mode)


def test_cli_forwards_seed_mode_flag(monkeypatch, tmp_path):
    import json
    from twinsight import __main__ as cli
    seen = {}

    class _Ds:
        tasks = []
        failures = []

    def fake_build(pairs, out, seed=7, seed_mode="offset", **kwargs):
        seen["build"] = (pairs, seed, seed_mode)
        return _Ds()

    def fake_validate(r, pairs, ds_path, work):
        seen["validate_first"] = pairs[0][0].id
        return {"gates": [{"name": "ok", "passed": True, "detail": "ok"}],
                "phash": {"median": 10, "min": 10, "n_zero": 0}}

    class _NoopRenderer:
        def __enter__(self): return self
        def __exit__(self, *args): return False

    import twinsight.pipeline as pipeline_mod
    import twinsight.render.browser as browser_mod
    import twinsight.validate.suite as suite_mod

    monkeypatch.setattr(pipeline_mod, "build", fake_build)
    monkeypatch.setattr(cli, "dataset_digest", lambda p: "0" * 32)
    monkeypatch.setattr(browser_mod, "Renderer", _NoopRenderer)
    monkeypatch.setattr(suite_mod, "run_all", fake_validate)

    out_dir = tmp_path / "ds"
    out_dir.mkdir()
    assert cli.main(["build", "--pairs", "1", "--seed", "7", "--seed-mode", "hashed", "--out", str(out_dir)]) == 0
    assert seen["build"] == (1, 7, "hashed")
    meta = json.loads((out_dir / "dataset.json").read_text(encoding="utf-8"))
    assert meta["seed_mode"] == "hashed"

    assert cli.main(["validate", "--pairs", "1", "--seed", "7", "--seed-mode", "hashed", "--out", str(out_dir)]) == 0
    assert seen["validate_first"].startswith(f"affordance_state-{derive_seed(7, 'affordance_state', 0)}-")
