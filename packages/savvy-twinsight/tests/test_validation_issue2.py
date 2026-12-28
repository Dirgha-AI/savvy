"""Issue #2: mutants must be caught by the pipeline's own validation path,
boxes must survive an independent CDP re-measurement, and all 8 suite gates
must run under pytest.

Two renderer doubles are used, for different jobs:

* ``_FakeRenderer`` renders a spec faithfully into the dom dict shape
  ``Renderer.render`` produces (including CDP boxes copied from the measured
  boxes). It exercises suite/pipeline logic without a browser; renderer
  physics itself is covered by the real-Chromium tests at the bottom.
* ``_LyingRenderer`` / ``_NoFlipRenderer`` corrupt that dom so
  ``pipeline.build`` must record failures.

The agreement helper itself is tested purely, with hand-built boxes, so a
CDP/JS mismatch is proven detectable independently of any render.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import re
from pathlib import Path

import pytest

from twinsight.generate.factory import build_pairs, make_base, mutate
from twinsight.pipeline import build, validate_pair, validate_spec_dom
from twinsight.render.browser import Renderer, bbox_agreement, quad_to_bbox
from twinsight.spec.schema import PROPERTIES
from twinsight.validate import suite


# --- renderer test doubles --------------------------------------------------

def _box(x, y, w, h):
    return {"x": x, "y": y, "w": w, "h": h}


def _spec_dom(spec, image_path: Path | None = None) -> dict:
    w = spec.widget
    # A longer title pushes the first measured element down, mirroring the
    # real layout fingerprint M2 reacts to.
    lift = max(0, len(w.title) - 10)
    actions = []
    for i, a in enumerate(w.actions):
        kind = "primary" if i == w.primary_index else a.kind
        y = 620 + lift + w.scroll_spacer_px
        covered = bool(w.modal_open and w.modal_covers_action == i)
        actions.append({
            "index": str(i), "kind": kind, "text": a.label,
            "bbox": _box(40 + i * 140, y, 120, 36),
            "in_viewport": y + 36 <= 720,
            "visible_fraction": 1.0 if y + 36 <= 720 else 0.0,
            "covered": covered, "covered_by": "div.modal-wrap" if covered else None,
            "enabled": a.enabled,
        })
    fields = [{
        "index": i, "label": name,
        "bbox": _box(40, 100 + lift + i * 44, 200, 28),
        "in_viewport": True, "focused": w.focus_field == i, "enabled": True,
    } for i, name in enumerate(w.fields)]
    tabs = [{
        "index": i, "text": text, "selected": w.selected_tab == i,
        "bbox": _box(100 + i * 90, 70, 80, 24),
    } for i, text in enumerate(w.tabs)]
    rows = []
    for i in range(len(w.rows)):
        y = 180 + lift + i * 36
        visible = y + 24 <= 720
        rows.append({"index": i, "bbox": _box(40, y, 400, 24),
                     "in_viewport": visible,
                     "visible_fraction": 1.0 if visible else 0.0})
    dom = {
        "viewport": {"w": 1280, "h": 720}, "actions": actions, "fields": fields,
        "tabs": tabs, "rows": rows,
        "modal": {"open": w.modal_open, "bbox": _box(0, 0, 1280, 720)},
        "focused": w.focus_field, "text": "", "blocked_requests": [],
        "aria": "", "focus_name": None,
    }
    dom["cdp_boxes"] = {
        section: [{"index": el["index"], "bbox": dict(el["bbox"])} for el in dom[section]]
        for section in ("actions", "fields", "tabs", "rows")
    }
    dom["bbox_agreement"] = bbox_agreement(dom, dom["cdp_boxes"])
    if image_path is not None:
        from PIL import Image

        image_path.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(
            spec.model_dump_json(exclude={"id", "twin_of"}, exclude_none=True)
            .encode()).digest()
        Image.new("RGB", (64, 36), tuple(digest[:3])).save(image_path)
        dom["image"] = str(image_path)
    return dom


class _FakeRenderer:
    def render(self, spec, out_dir: Path, name: str) -> dict:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        dom = _spec_dom(spec, out / f"{name}.png")
        (out / f"{name}.dom.json").write_text(json.dumps(dom, indent=2), encoding="utf-8")
        return dom

    def close(self):
        pass


class _LyingRenderer(_FakeRenderer):
    """Renders every primary button with text the spec does not claim."""

    def render(self, spec, out_dir: Path, name: str) -> dict:
        dom = super().render(spec, out_dir, name)
        for a in dom["actions"]:
            if a["kind"] == "primary":
                a["text"] = "Not the spec label"
        return dom


class _NoFlipRenderer(_FakeRenderer):
    """Returns the base variant's dom (and image) for the twin as well."""

    def __init__(self):
        self._base_doms: dict[str, dict] = {}
        self._base_images: dict[str, bytes] = {}

    def render(self, spec, out_dir: Path, name: str) -> dict:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        if spec.twin_of and spec.twin_of in self._base_doms:
            dom = copy.deepcopy(self._base_doms[spec.twin_of])
            png = out / f"{name}.png"
            png.write_bytes(self._base_images[spec.twin_of])
            dom["image"] = str(png)
            (out / f"{name}.dom.json").write_text(json.dumps(dom, indent=2), encoding="utf-8")
            return dom
        dom = super().render(spec, out_dir, name)
        if not spec.twin_of:
            self._base_doms[spec.id] = copy.deepcopy(dom)
            self._base_images[spec.id] = Path(dom["image"]).read_bytes()
        return dom


def _form_base() -> object:
    base = make_base("affordance_state", 0, "light", "comfortable")
    assert base.widget.kind == "form"
    return base


# --- pipeline validators (the path build() and the suite now share) ---------

def test_validate_spec_dom_accepts_honest_and_rejects_a_lying_spec():
    honest = make_base("label_swap", 0, "light", "comfortable")
    dom = _spec_dom(honest)
    assert validate_spec_dom(honest, dom) == []

    lied = honest.model_copy(deep=True)
    lied.widget.actions[lied.widget.primary_index].label = "Definitely not on screen"
    failures = validate_spec_dom(lied, dom)
    assert len(failures) == 1
    assert "dom/spec disagree" in failures[0]
    assert "definitely not on screen" in failures[0]
    assert "continue" in failures[0]


def test_validate_spec_dom_rejects_network_and_degenerate_truth():
    honest = make_base("label_swap", 0, "light", "comfortable")
    noisy = _spec_dom(honest)
    noisy["blocked_requests"] = ["http://example.invalid/x"]
    assert any("page attempted network" in f for f in validate_spec_dom(honest, noisy))

    blind = _spec_dom(honest)
    for a in blind["actions"]:
        a["bbox"] = _box(0, 0, 0, 0)
    failures = validate_spec_dom(honest, blind)
    assert any("degenerate ground truth" in f for f in failures)


def test_validate_pair_accepts_a_flip_and_rejects_a_noop_twin():
    base = make_base("affordance_state", 0, "light", "comfortable")
    twin = mutate(base)
    assert validate_pair(base, twin, _spec_dom(base), _spec_dom(twin)) == []

    noop = base.model_copy(update={"id": base.id + "-m4"})
    failures = validate_pair(base, noop, _spec_dom(base), _spec_dom(noop))
    assert any("twin did not flip" in f for f in failures)
    assert any("twin spec hash identical" in f for f in failures)


def test_pipeline_build_records_failures_for_lying_and_noop_renderers(tmp_path):
    lying = build(1, tmp_path / "lying", seed=7, renderer=_LyingRenderer())
    assert any("dom/spec disagree" in f for f in lying.failures), lying.failures
    assert len(lying.tasks) == 2 * len(PROPERTIES)

    noop = build(1, tmp_path / "noop", seed=7, renderer=_NoFlipRenderer())
    assert any("twin did not flip" in f for f in noop.failures), noop.failures


def test_pipeline_build_with_honest_fake_renderer_and_hashed_seeds(tmp_path):
    offset = build(1, tmp_path / "offset", seed=7, renderer=_FakeRenderer())
    hashed = build(1, tmp_path / "hashed", seed=7, renderer=_FakeRenderer(),
                   seed_mode="hashed")
    for ds in (offset, hashed):
        assert ds.failures == [], ds.failures
        assert len(ds.tasks) == 2 * len(PROPERTIES)
        for row in ds.tasks:
            assert (ds.root / row["image"]).exists(), row["image"]
    assert {r["id"] for r in offset.tasks} != {r["id"] for r in hashed.tasks}


def test_pipeline_build_rejects_bad_seed_mode_without_replacing_output(tmp_path):
    out = tmp_path / "keep"
    out.mkdir()
    sentinel = out / "sentinel.txt"
    sentinel.write_text("do not delete", encoding="utf-8")
    with pytest.raises(ValueError, match="unknown seed_mode"):
        build(1, out, seed=7, renderer=_FakeRenderer(), seed_mode="bogus")
    assert sentinel.read_text(encoding="utf-8") == "do not delete"


# --- suite mutants routed through the pipeline validators -------------------

def test_mutant_suite_passes_against_a_faithful_renderer(tmp_path):
    gates = {g.name: g for g in suite.mutant_suite(_FakeRenderer(), _form_base(), tmp_path)}
    assert set(gates) == {"M1_SPEC_LIE", "M2_BBOX_REMEASURE", "M3_DISABLED_VISIBLE",
                          "M4_NOOP_TWIN", "M5_OCCLUSION"}
    for name, gate in gates.items():
        assert gate.passed, f"{name}: {gate.detail}"


def test_mutant_suite_m1_and_m4_actually_call_the_pipeline_validators(tmp_path, monkeypatch):
    import twinsight.pipeline as pipeline

    calls = {"spec_dom": 0, "pair": 0}
    real_spec_dom, real_pair = pipeline.validate_spec_dom, pipeline.validate_pair

    def spy_spec_dom(spec, dom):
        calls["spec_dom"] += 1
        return real_spec_dom(spec, dom)

    def spy_pair(base, twin, base_dom, twin_dom):
        calls["pair"] += 1
        return real_pair(base, twin, base_dom, twin_dom)

    monkeypatch.setattr(pipeline, "validate_spec_dom", spy_spec_dom)
    monkeypatch.setattr(pipeline, "validate_pair", spy_pair)

    gates = {g.name: g for g in suite.mutant_suite(_FakeRenderer(), _form_base(), tmp_path)}
    assert calls["spec_dom"] >= 1, "M1 must go through pipeline.validate_spec_dom"
    assert calls["pair"] >= 1, "M4 must go through pipeline.validate_pair"
    assert gates["M1_SPEC_LIE"].passed, gates["M1_SPEC_LIE"].detail
    assert gates["M4_NOOP_TWIN"].passed, gates["M4_NOOP_TWIN"].detail


# --- CDP agreement helper (pure) ---------------------------------------------

def test_quad_to_bbox_and_agreement_logic():
    assert quad_to_bbox([10, 20, 110, 20, 110, 60, 10, 60]) == {
        "x": 10, "y": 20, "w": 100, "h": 40}
    assert quad_to_bbox([]) is None
    assert quad_to_bbox([1, 2, 3]) is None

    dom = {
        "actions": [{"index": "0", "bbox": _box(10, 20, 100, 40)},
                    {"index": "m1", "bbox": _box(0, 0, 0, 0)}],
        "fields": [{"index": 0, "bbox": _box(30, 90, 200, 28)}],
        "tabs": [], "rows": [],
    }
    cdp = {
        "actions": [{"index": "0", "bbox": _box(10.5, 20, 100, 40)},
                    {"index": "m1", "bbox": None}],
        "fields": [{"index": 0, "bbox": _box(30, 90, 200, 28)}],
        "tabs": [], "rows": [],
    }
    agr = bbox_agreement(dom, cdp)
    assert agr["ok"] is True
    assert agr["checked"] == 2  # the zero-size modal button is skipped
    assert agr["max_delta"] == 0.5

    moved = copy.deepcopy(cdp)
    moved["actions"][0]["bbox"]["x"] += 5
    agr = bbox_agreement(dom, moved)
    assert agr["ok"] is False
    assert any(m.startswith("actions:0") for m in agr["mismatches"])

    missing = copy.deepcopy(cdp)
    missing["actions"][0]["bbox"] = None
    agr = bbox_agreement(dom, missing)
    assert agr["ok"] is False
    assert any("no CDP box model" in m for m in agr["mismatches"])

    agr = bbox_agreement(dom, {"actions": [], "fields": [], "tabs": [], "rows": []})
    assert agr["ok"] is False  # missing CDP data can never pass


# --- all 8 gates under pytest -------------------------------------------------

def _stripe_png(path: Path, inverted: bool) -> Path:
    from PIL import Image

    im = Image.new("L", (64, 36))
    px = im.load()
    phase = 1 if inverted else 0
    for y in range(36):
        for x in range(64):
            px[x, y] = 255 if ((x // 8) + phase) % 2 else 0
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path)
    return path


def test_all_eight_suite_gates_pass(tmp_path):
    pairs = build_pairs(1, seed=7)
    form_base = next(b for b, _ in pairs if b.widget.kind == "form")
    fake = _FakeRenderer()
    work = tmp_path / "gates"

    det = suite.determinism(fake, form_base, work)
    net = suite.no_network(fake.render(form_base, work / "net", form_base.id + "-net"))

    root = tmp_path / "dataset"
    for base, twin in pairs:
        _stripe_png(root / "images" / f"{base.id}.png", inverted=False)
        _stripe_png(root / "images" / f"{twin.id}.png", inverted=True)
    phash_gate, phash_stats = suite.phash_separation(pairs, root)

    mutant_gates = suite.mutant_suite(fake, form_base, work)
    gates = [det, net, phash_gate, *mutant_gates]
    assert [g.name for g in gates] == [
        "determinism", "no_network", "phash_separation", "M1_SPEC_LIE",
        "M2_BBOX_REMEASURE", "M3_DISABLED_VISIBLE", "M4_NOOP_TWIN", "M5_OCCLUSION"]
    for gate in gates:
        assert gate.passed, f"{gate.name}: {gate.detail}"
    assert phash_stats["n_zero"] == 0 and phash_stats["median"] >= 2


# --- gallery / sheet reporting paths ------------------------------------------

def _tiny_png(path: Path, size=(64, 36), color="#ffffff") -> Path:
    from PIL import Image

    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)
    return path


def test_gallery_pair_sheet_and_audit_sheet_run(tmp_path):
    from twinsight.audit.sheet import build as sheet_build
    from twinsight.report.gallery import pair_sheet

    ds = tmp_path / "dataset"
    base_png = _tiny_png(ds / "images" / "demo-001.png", color="#ffffff")
    twin_png = _tiny_png(ds / "images" / "demo-001-t.png", color="#20242c")
    boxed = pair_sheet(base_png, twin_png, tmp_path / "boxed.png", "t", "v",
                       "yes", "no", "yes", "no", width=256,
                       boxes=[(10, 8, 20, 10), (6, 6, 18, 9)])
    plain = pair_sheet(base_png, twin_png, tmp_path / "plain.png", "t", "v",
                       "yes", "no", "yes", "no", width=256)
    assert boxed.exists() and boxed.stat().st_size > 0
    assert boxed.read_bytes() != plain.read_bytes()

    payload = {"dataset": "tiny-ds", "pairs": [{
        "pair_id": "demo-001", "instruction": "Is it enabled?", "ask": "Continue",
        "base_image": "images/demo-001.png", "twin_image": "images/demo-001-t.png"}]}
    out = sheet_build(payload, tmp_path / "sheet.html", dataset_dir=ds)
    html = out.read_text(encoding="utf-8")
    assert "demo-001" in html and str(ds) not in html
    embedded = re.findall(r"data:image/png;base64,([A-Za-z0-9+/=]+)", html)
    assert [base64.b64decode(e) for e in embedded] == [
        base_png.read_bytes(), twin_png.read_bytes()]


# --- real Chromium: CDP agreement and the mutant suite ------------------------

@pytest.fixture(scope="module")
def real_renderer():
    # Same policy as test_suite_smoke: the unit job has no browser and skips;
    # wherever Chromium exists (including this workspace) these run for real.
    try:
        renderer = Renderer()
    except Exception as exc:
        pytest.skip(f"playwright chromium unavailable: {exc}")
    yield renderer
    renderer.close()


def _one_spec_per_kind() -> dict:
    by_kind: dict[str, object] = {}
    for base, _twin in build_pairs(3, seed=7):
        by_kind.setdefault(base.widget.kind, base)
    return by_kind


def test_real_cdp_boxes_agree_with_js_boxes_per_archetype(real_renderer, tmp_path):
    specs = _one_spec_per_kind()
    assert set(specs) == {"form", "table", "modal", "dashboard"}, sorted(specs)
    for kind, spec in sorted(specs.items()):
        dom = real_renderer.render(spec, tmp_path / kind, spec.id)
        assert dom["cdp_boxes"], f"{kind}: renderer attached no CDP boxes"
        agr = dom["bbox_agreement"]
        assert agr["checked"] >= 1, f"{kind}: no visible box was cross-checked"
        assert agr["ok"], f"{kind}: CDP/JS disagreement: {agr}"


def test_real_mutant_suite_including_cdp_m2(real_renderer, tmp_path):
    gates = {g.name: g for g in suite.mutant_suite(real_renderer, _form_base(), tmp_path)}
    assert set(gates) == {"M1_SPEC_LIE", "M2_BBOX_REMEASURE", "M3_DISABLED_VISIBLE",
                          "M4_NOOP_TWIN", "M5_OCCLUSION"}
    for name, gate in gates.items():
        assert gate.passed, f"{name}: {gate.detail}"
    assert "CDP" in gates["M2_BBOX_REMEASURE"].detail
