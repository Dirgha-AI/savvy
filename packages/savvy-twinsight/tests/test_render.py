from __future__ import annotations

from pathlib import Path

import pytest

from twinsight.generate.factory import PROPERTIES, make_base, mutate
from twinsight.render.browser import Renderer
from twinsight.validate import truth_dom, truth_spec


@pytest.fixture(scope="module")
def renderer():
    r = Renderer()
    yield r
    r.close()


@pytest.mark.parametrize("prop", PROPERTIES)
def test_dom_and_spec_paths_agree(renderer, prop, tmp_path):
    base = make_base(prop, 0, "light", "comfortable")
    twin = mutate(base)
    for spec, variant in ((base, "base"), (twin, "twin")):
        dom = renderer.render(spec, tmp_path, spec.id)
        assert truth_dom.truth(dom, prop) == truth_spec.truth(spec, prop), (
            f"{prop}/{variant}: dom {truth_dom.truth(dom, prop)!r} "
            f"!= spec {truth_spec.truth(spec, prop)!r}")


def test_render_is_byte_identical(renderer, tmp_path):
    spec = make_base("affordance_state", 2, "dark", "compact")
    a = renderer.render(spec, tmp_path, "a")
    b = renderer.render(spec, tmp_path, "b")
    assert Path(a["image"]).read_bytes() == Path(b["image"]).read_bytes()
    assert a["actions"] == b["actions"]


def test_page_makes_no_network_requests(renderer, tmp_path):
    spec = make_base("label_swap", 1, "light", "compact")
    dom = renderer.render(spec, tmp_path, "net")
    assert dom["blocked_requests"] == []


def test_occlusion_measured_not_assumed(renderer, tmp_path):
    base = make_base("modal_occlusion", 0, "light", "comfortable")
    twin = mutate(base)
    a = renderer.render(base, tmp_path, "oc-base")
    b = renderer.render(twin, tmp_path, "oc-twin")
    pa = next(x for x in a["actions"] if x["kind"] == "primary" and x["bbox"]["h"] > 0)
    pb = next(x for x in b["actions"] if x["kind"] == "primary" and x["bbox"]["h"] > 0)
    assert pa["covered"] is False
    assert pb["covered"] is True
