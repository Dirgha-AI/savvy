"""T4 spike: clinical strip pairs flip exactly the strength, ground truth
comes from the spec, and task rows use relative image paths.

Offline and synthetic only: PIL renders into tmp_path, no network, no
model downloads, and nothing touches datasets/twinsight-v0.3.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from PIL import Image

from twinsight.clinical.generator import (
    PROPERTY,
    STRENGTHS,
    StripSpec,
    build_dataset,
    build_pairs,
    ground_truth,
    make_pair,
    render_strip,
    task_row,
    validate_pair,
)


def test_pair_flips_exactly_strength():
    for base, twin in build_pairs(4):
        assert validate_pair(base, twin) == []
        assert base.medicine_name == twin.medicine_name
        assert {base.strength, twin.strength} == set(STRENGTHS)
        assert ground_truth(base) != ground_truth(twin)
        assert twin.twin_of == base.id
        assert base.hash != twin.hash
        # Exactly one semantic field differs between the specs.
        differing = {
            k for k in ("medicine_name", "strength", "property")
            if getattr(base, k) != getattr(twin, k)
        }
        assert differing == {"strength"}


def test_pair_flip_is_symmetric_and_validated():
    base, twin = make_pair(0, medicine_name="Paracetamol", base_strength="850mg")
    assert (base.strength, twin.strength) == ("850mg", "500mg")
    assert validate_pair(base, twin) == []
    with pytest.raises(ValueError):
        StripSpec(id="x", pair_id="p", medicine_name="Paracetamol",
                  strength="999mg", variant="base")


def test_ground_truth_comes_from_spec():
    for base, twin in build_pairs(3):
        for spec in (base, twin):
            assert ground_truth(spec) == spec.strength
            row = task_row(spec)
            assert row["ground_truth"] == spec.strength
            assert row["property"] == PROPERTY
            assert row["medicine_name"] == spec.medicine_name
    # The twin's ground truth is the base strength flipped, by construction.
    base, twin = build_pairs(1)[0]
    assert task_row(twin)["ground_truth"] != task_row(base)["ground_truth"]


def test_task_image_paths_are_relative():
    for base, twin in build_pairs(2):
        for spec in (base, twin):
            row = task_row(spec)
            assert not Path(row["image"]).is_absolute()
            assert row["image"].startswith("images/")
            assert ".." not in Path(row["image"]).parts


def test_rendered_pair_differs_only_in_strength_glyphs(tmp_path):
    base, twin = build_pairs(1)[0]
    base_png = render_strip(base, tmp_path / f"{base.id}.png")
    twin_png = render_strip(twin, tmp_path / f"{twin.id}.png")
    assert base_png.read_bytes() != twin_png.read_bytes()
    with Image.open(base_png) as a, Image.open(twin_png) as b:
        assert a.size == b.size == (640, 240)
        # Most pixels identical: only the strength rendering moves.
        px_a, px_b = list(a.getdata()), list(b.getdata())
        differing = sum(1 for x, y in zip(px_a, px_b) if x != y)
        assert 0 < differing < len(px_a) // 2


def test_build_dataset_writes_pngs_and_tasks(tmp_path):
    out = tmp_path / "clinical"
    ds = build_dataset(3, out)
    assert ds.failures == []
    assert len(ds.tasks) == 6

    rows = [json.loads(line) for line in (out / "tasks.jsonl").read_text().splitlines()]
    assert rows == ds.tasks
    by_pair: dict[str, list[dict]] = {}
    for row in rows:
        assert not Path(row["image"]).is_absolute()
        image_path = out / row["image"]
        assert image_path.exists() and image_path.suffix == ".png"
        by_pair.setdefault(row["pair_id"], []).append(row)
    for pair_rows in by_pair.values():
        assert {r["variant"] for r in pair_rows} == {"base", "twin"}
        truths = {r["ground_truth"] for r in pair_rows}
        assert truths == set(STRENGTHS)
