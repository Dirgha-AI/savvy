from __future__ import annotations

import base64
import json
import re
from collections import defaultdict
from pathlib import Path

import pytest


@pytest.fixture(scope="module")
def renderer():
    # The unit CI job installs no browser; skip there instead of failing,
    # and let the container job (which has Chromium) run this for real.
    from twinsight.render.browser import Renderer

    try:
        r = Renderer()
    except Exception as exc:
        pytest.skip(f"playwright chromium unavailable: {exc}")
    yield r
    r.close()


@pytest.fixture(scope="module")
def built(tmp_path_factory, renderer):
    """One tiny end-to-end build: pairs=1 is one pair per property (8 pairs)."""
    from twinsight.pipeline import build

    out = tmp_path_factory.mktemp("dataset") / "tiny"
    return build(1, out, seed=7, renderer=renderer)


def _rows(ds) -> list[dict]:
    text = (ds.root / "tasks.jsonl").read_text(encoding="utf-8")
    return text, [json.loads(line) for line in text.splitlines() if line]


def test_build_writes_two_rows_per_pair_with_relative_images(built):
    from twinsight.spec.schema import PROPERTIES

    assert built.failures == [], built.failures
    text, rows = _rows(built)

    # pairs=1 -> one pair per property, exactly two rows (base + twin) each.
    assert len(rows) == 2 * len(PROPERTIES)
    assert {r["property"] for r in rows} == set(PROPERTIES)

    by_pair: dict[str, dict] = defaultdict(dict)
    for r in rows:
        by_pair[r["pair_id"]][r["variant"]] = r
    assert len(by_pair) == len(PROPERTIES)

    for pair_id, variants in by_pair.items():
        assert set(variants) == {"base", "twin"}, pair_id
        base, twin = variants["base"], variants["twin"]
        assert base["id"] == pair_id
        assert twin["id"] == f"{pair_id}-t"
        assert base["property"] == twin["property"]
        # Flip invariant: the twin must change the ground truth.
        assert base["ground_truth"] != twin["ground_truth"], pair_id
        assert base["ground_truth"] not in {"ambiguous", "none", ""}
        assert twin["ground_truth"] not in {"ambiguous", "none", ""}

    for r in rows:
        img = r["image"]
        # Relative, POSIX-style paths that resolve inside the dataset root:
        # an absolute host path (or a leaked sandbox path) breaks portability.
        assert not Path(img).is_absolute(), img
        assert "\\" not in img, img
        assert img.startswith("images/") and img.endswith(".png"), img
        assert (built.root / img).exists(), img
        assert r["image_size"] == [1280, 720]

    assert str(built.root) not in text
    assert "/vercel/" not in text


def test_audit_sheet_embeds_images_from_built_dataset(built, tmp_path):
    from twinsight.audit.sheet import build as sheet_build

    _, rows = _rows(built)
    by_pair: dict[str, dict] = defaultdict(dict)
    for r in rows:
        by_pair[r["pair_id"]][r["variant"]] = r
    pair_id = sorted(by_pair)[0]
    base, twin = by_pair[pair_id]["base"], by_pair[pair_id]["twin"]

    payload = {
        "dataset": "tiny",
        "pairs": [{
            "pair_id": pair_id,
            "instruction": base["instruction"],
            "ask": base["ask"],
            "base_image": base["image"],
            "twin_image": twin["image"],
        }],
    }
    out = sheet_build(payload, tmp_path / "review_sheet.html", dataset_dir=built.root)
    html = out.read_text(encoding="utf-8")

    assert pair_id in html
    assert "/vercel" not in html
    assert str(built.root) not in html

    embedded = re.findall(r"data:image/png;base64,([A-Za-z0-9+/=]+)", html)
    assert len(embedded) == 2
    assert base64.b64decode(embedded[0]) == (built.root / base["image"]).read_bytes()
    assert base64.b64decode(embedded[1]) == (built.root / twin["image"]).read_bytes()
