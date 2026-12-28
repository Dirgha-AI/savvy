from __future__ import annotations

import base64
import json
import re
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


def _one_spec_per_kind() -> dict:
    from twinsight.generate.factory import build_pairs

    by_kind: dict[str, object] = {}
    for base, _twin in build_pairs(3, seed=7):
        by_kind.setdefault(base.widget.kind, base)
    return by_kind


def test_suite_determinism_and_no_network_per_archetype(renderer, tmp_path):
    from twinsight.validate import suite

    specs = _one_spec_per_kind()
    assert set(specs) == {"form", "table", "modal", "dashboard"}, sorted(specs)

    # determinism is a renderer-level property (same outcome for every kind,
    # and test_render already asserts byte-identity), so exercise
    # suite.determinism on one archetype and suite.no_network on all four.
    # That keeps this file to 5 renders instead of 8.
    det_spec = specs["form"]
    det = suite.determinism(renderer, det_spec, tmp_path)
    assert det.passed, det.detail
    # Byte-identical pixels, not just identical measured actions.
    r1 = tmp_path / "det" / f"{det_spec.id}-r1.png"
    r2 = tmp_path / "det" / f"{det_spec.id}-r2.png"
    assert r1.read_bytes() == r2.read_bytes()
    doms = {"form": json.loads((tmp_path / "det" / f"{det_spec.id}-r1.dom.json")
                               .read_text(encoding="utf-8"))}
    for kind in sorted(set(specs) - {"form"}):
        spec = specs[kind]
        doms[kind] = renderer.render(spec, tmp_path / "net", spec.id + "-net")

    for kind in sorted(doms):
        net = suite.no_network(doms[kind])
        assert net.passed, f"{kind}: {net.detail}"
        assert doms[kind]["blocked_requests"] == []


def test_disabled_primary_not_covered_but_modal_twin_is(renderer, tmp_path):
    """Regression: a disabled primary must not be reported covered by its
    parent .actions container (that needs pointer-events on the button),
    while a primary under an open modal still reports covered=True."""
    from twinsight.generate.factory import make_base, mutate

    def primary(dom):
        return next(a for a in dom["actions"]
                    if a["kind"] == "primary" and a["bbox"]["h"] > 0)

    afford_twin = mutate(make_base("affordance_state", 0, "light", "comfortable"))
    dom = renderer.render(afford_twin, tmp_path, "afford-twin")
    p = primary(dom)
    assert p["enabled"] is False  # sanity: this really is the disabled twin
    assert p["covered"] is False, p  # hit target is the button itself

    modal_twin = mutate(make_base("modal_occlusion", 0, "light", "comfortable"))
    dom = renderer.render(modal_twin, tmp_path, "modal-twin")
    p = primary(dom)
    assert p["enabled"] is True
    assert p["covered"] is True, p  # open modal is the hit target


def _tiny_png(path: Path, size=(64, 36), color="#ffffff") -> Path:
    from PIL import Image

    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)
    return path


def test_pair_sheet_draws_boxes_on_tiny_pngs(tmp_path):
    from PIL import Image

    from twinsight.report.gallery import pair_sheet

    base_png = _tiny_png(tmp_path / "base.png", color="#ffffff")
    twin_png = _tiny_png(tmp_path / "twin.png", color="#20242c")
    boxes = [(10, 8, 20, 10), (6, 6, 18, 9)]

    boxed = pair_sheet(base_png, twin_png, tmp_path / "sheet-box.png", "title",
                       "verdict", "yes", "no", "yes", "no",
                       width=256, boxes=boxes)
    plain = pair_sheet(base_png, twin_png, tmp_path / "sheet-plain.png", "title",
                       "verdict", "yes", "no", "yes", "no", width=256)
    # Falsy boxes take the no-marker branch and must not raise.
    none_boxes = pair_sheet(base_png, twin_png, tmp_path / "sheet-none.png", "title",
                            "verdict", "yes", "no", "yes", "no",
                            width=256, boxes=(None, None))

    for out in (boxed, plain, none_boxes):
        assert out.exists() and out.stat().st_size > 0

    img = Image.open(boxed).convert("RGB")
    img.load()
    assert img.width > 0 and img.height > 0
    # Drawing the boxes must change the sheet (the box colour is #e5484d).
    assert boxed.read_bytes() != plain.read_bytes()
    px = img.tobytes()
    red = sum(1 for i in range(0, len(px), 3)
              if px[i] > 200 and px[i + 1] < 110 and px[i + 2] < 110)
    assert red > 10, f"expected visible box outline pixels, found {red}"


def test_audit_sheet_resolves_relative_images_against_dataset_dir(tmp_path, monkeypatch):
    from twinsight.audit.sheet import build as sheet_build

    ds = tmp_path / "dataset"
    base_png = _tiny_png(ds / "images" / "demo-001.png", size=(8, 6), color="#c0392b")
    twin_png = _tiny_png(ds / "images" / "demo-001-t.png", size=(8, 6), color="#2471a3")

    # Run from an unrelated cwd: resolution must come from dataset_dir,
    # not from the current directory and not from a baked-in absolute path.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    payload = {
        "dataset": "tiny-ds",
        "pairs": [{
            "pair_id": "demo-001",
            "instruction": "Is the primary action button enabled right now?",
            "ask": "Continue",
            "base_image": "images/demo-001.png",
            "twin_image": "images/demo-001-t.png",
        }],
    }
    out = sheet_build(payload, tmp_path / "out" / "review_sheet.html", dataset_dir=ds)
    html = out.read_text(encoding="utf-8")

    assert "demo-001" in html
    assert "/vercel" not in html
    assert str(ds) not in html

    embedded = re.findall(r"data:image/png;base64,([A-Za-z0-9+/=]+)", html)
    assert len(embedded) == 2
    assert base64.b64decode(embedded[0]) == base_png.read_bytes()
    assert base64.b64decode(embedded[1]) == twin_png.read_bytes()
