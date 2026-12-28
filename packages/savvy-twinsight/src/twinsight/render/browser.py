from __future__ import annotations

import json
import re
from pathlib import Path

from .templates import render_html

VIEWPORT = {"width": 1280, "height": 720}
DEVICE_SCALE_FACTOR = 1
# getBoundingClientRect and the CDP border quad are both CSS-pixel border
# boxes; they may differ only by sub-pixel rounding in Chromium.
CDP_BBOX_TOLERANCE = 1.0
_SAFE_INDEX = re.compile(r"\A[A-Za-z0-9_-]+\Z")


def _assert_viewport(viewport: dict, dsf: int) -> None:
    """IoU ground truth is measured in CSS pixels. If the viewport or the scale
    factor drifts, boxes silently stop matching the screenshot and every metric is
    wrong without any test failing. Refuse to render instead."""
    if viewport != VIEWPORT:
        raise RuntimeError(f"viewport must be {VIEWPORT}, got {viewport}")
    if dsf != DEVICE_SCALE_FACTOR:
        raise RuntimeError(
            f"device_scale_factor must be {DEVICE_SCALE_FACTOR} so CSS pixels equal "
            f"image pixels, got {dsf}")

MEASURE_JS = r"""
() => {
  const vw = window.innerWidth, vh = window.innerHeight;
  const rect = (el) => { const r = el.getBoundingClientRect();
    return {x: r.x, y: r.y, w: r.width, h: r.height}; };
  const inView = (b) => b.y >= 0 && b.x >= 0 && b.y + b.h <= vh + 0.5 && b.x + b.w <= vw + 0.5;
  const visibleFrac = (b) => {
    const ix = Math.max(0, Math.min(b.x + b.w, vw) - Math.max(b.x, 0));
    const iy = Math.max(0, Math.min(b.y + b.h, vh) - Math.max(b.y, 0));
    return b.w * b.h === 0 ? 0 : (ix * iy) / (b.w * b.h);
  };
  const covered = (b) => {
    const cx = b.x + b.w / 2, cy = b.y + b.h / 2;
    if (cx < 0 || cy < 0 || cx > vw || cy > vh) return null;
    const top = document.elementFromPoint(cx, cy);
    if (!top) return null;
    const target = document.querySelector('[data-probe]');
    return top;
  };
  const enabled = (el) => {
    const cs = getComputedStyle(el);
    const op = parseFloat(cs.opacity);
    return !(el.disabled || el.getAttribute('aria-disabled') === 'true'
             || cs.pointerEvents === 'none' || op < 0.5);
  };
  const out = {viewport: {w: vw, h: vh}, actions: [], fields: [], tabs: [], rows: [],
               modal: null, focused: null, text: document.body.innerText};
  document.querySelectorAll('[data-action]').forEach(el => {
    const b = rect(el); el.setAttribute('data-probe', el.dataset.action);
    const cx = b.x + b.w / 2, cy = b.y + b.h / 2;
    const top = (cx < 0 || cy < 0 || cx > vw || cy > vh) ? null : document.elementFromPoint(cx, cy);
    el.removeAttribute('data-probe');
    out.actions.push({index: el.dataset.action, kind: el.dataset.kind || 'secondary',
      text: el.innerText.trim(), bbox: b, in_viewport: inView(b),
      visible_fraction: +visibleFrac(b).toFixed(3),
      covered: top ? !(top === el || el.contains(top)) : null,
      covered_by: top ? (top.className || top.tagName) : null,
      enabled: enabled(el)});
  });
  document.querySelectorAll('[data-field]').forEach(el => {
    const b = rect(el);
    out.fields.push({index: +el.dataset.field, label: el.parentElement.querySelector('label').innerText,
      bbox: b, in_viewport: inView(b), focused: document.activeElement === el,
      enabled: enabled(el)});
  });
  document.querySelectorAll('[data-tab]').forEach(el => {
    out.tabs.push({index: +el.dataset.tab, text: el.innerText.trim(),
      selected: el.dataset.selected === 'true', bbox: rect(el)});
  });
  document.querySelectorAll('[data-row]').forEach(el => {
    const b = rect(el);
    out.rows.push({index: +el.dataset.row, bbox: b, in_viewport: inView(b),
      visible_fraction: +visibleFrac(b).toFixed(3)});
  });
  const m = document.querySelector('.modal-wrap');
  if (m) out.modal = {open: m.dataset.open === 'true', bbox: rect(m)};
  const af = document.activeElement;
  out.focused = (af && af.dataset && af.dataset.field !== undefined) ? +af.dataset.field : null;
  return out;
}
"""


def quad_to_bbox(quad) -> dict | None:
    """Convert a CDP border quad ``[x1,y1,x2,y2,x3,y3,x4,y4]`` to the
    ``{x, y, w, h}`` box shape MEASURE_JS produces from getBoundingClientRect."""
    if not quad or len(quad) != 8:
        return None
    xs, ys = quad[0::2], quad[1::2]
    return {"x": min(xs), "y": min(ys),
            "w": max(xs) - min(xs), "h": max(ys) - min(ys)}


def bbox_agreement(dom: dict, cdp_boxes: dict, tolerance: float = CDP_BBOX_TOLERANCE) -> dict:
    """Compare every visible JS-measured box against its CDP box.

    ``cdp_boxes`` mirrors the ``actions``/``fields``/``tabs``/``rows`` sections
    of ``dom`` as ``{"index": ..., "bbox": {...} | None}`` entries. Zero-size
    measured boxes (e.g. buttons inside a closed modal, for which Chromium
    refuses a box model) are skipped. Returns a JSON-serialisable summary:
    ``ok`` is true only when at least one visible box was checked and none
    mismatched.
    """
    mismatches: list[str] = []
    checked = 0
    max_delta = 0.0
    for section in ("actions", "fields", "tabs", "rows"):
        measured = dom.get(section, [])
        probed = (cdp_boxes or {}).get(section, [])
        if len(measured) != len(probed):
            mismatches.append(
                f"{section}: {len(measured)} measured boxes vs {len(probed)} CDP boxes")
        for el, entry in zip(measured, probed):
            if str(entry.get("index")) != str(el.get("index")):
                mismatches.append(
                    f"{section}:{el.get('index')}: CDP index {entry.get('index')!r} misaligned")
                continue
            box = el["bbox"]
            if box["w"] <= 0 or box["h"] <= 0:
                continue
            checked += 1
            other = entry.get("bbox")
            if not other:
                mismatches.append(f"{section}:{el.get('index')}: no CDP box model")
                continue
            delta = max(abs(box["x"] - other["x"]), abs(box["y"] - other["y"]),
                        abs(box["w"] - other["w"]), abs(box["h"] - other["h"]))
            max_delta = max(max_delta, delta)
            if delta > tolerance:
                mismatches.append(
                    f"{section}:{el.get('index')}: JS box {box} vs CDP box {other} "
                    f"(delta {delta:.3f}px > {tolerance}px)")
    return {"ok": checked > 0 and not mismatches, "checked": checked,
            "max_delta": round(max_delta, 4), "tolerance": tolerance,
            "mismatches": mismatches}


def _cdp_bbox(session, root_id: int, selector: str) -> dict | None:
    try:
        node = session.send("DOM.querySelector",
                            {"nodeId": root_id, "selector": selector})
    except Exception:
        return None
    node_id = node.get("nodeId", 0) if isinstance(node, dict) else 0
    if not node_id:
        return None
    try:
        model = session.send("DOM.getBoxModel", {"nodeId": node_id})
    except Exception:
        # Chromium raises "Could not compute box model" for nodes with no
        # layout box (display:none subtree); MEASURE_JS reports those at 0x0.
        return None
    return quad_to_bbox((model.get("model") or {}).get("border"))


def collect_cdp_boxes(page, dom: dict) -> dict:
    """Independently re-measure every probed element through CDP
    (``DOM.querySelector`` + ``DOM.getBoxModel``) instead of page JavaScript,
    so a fabricated or stale MEASURE_JS result cannot agree with itself."""
    sections = {
        "actions": "[data-action='{index}']",
        "fields": "[data-field='{index}']",
        "tabs": "[data-tab='{index}']",
        "rows": "[data-row='{index}']",
    }

    def empty() -> dict:
        return {section: [{"index": el["index"], "bbox": None} for el in dom[section]]
                for section in sections}

    try:
        session = page.context.new_cdp_session(page)
    except Exception:
        return empty()
    try:
        session.send("DOM.enable")
        root_id = session.send("DOM.getDocument", {"depth": 1})["root"]["nodeId"]
        out = {}
        for section, template in sections.items():
            entries = []
            for el in dom[section]:
                index = el["index"]
                bbox = None
                if _SAFE_INDEX.match(str(index)):
                    bbox = _cdp_bbox(session, root_id, template.format(index=index))
                entries.append({"index": index, "bbox": bbox})
            out[section] = entries
        return out
    except Exception:
        # A CDP-level failure leaves every probed box missing; bbox_agreement
        # then reports each visible box as mismatched instead of passing.
        return empty()
    finally:
        try:
            session.detach()
        except Exception:
            pass


class Renderer:
    def __init__(self):
        # Imported lazily so the base package (gate, certify, manifest, scoring)
        # imports without Playwright or a browser installed.
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(args=["--force-color-profile=srgb"])

    def close(self):
        self._browser.close()
        self._pw.stop()

    @staticmethod
    def _guard() -> None:
        _assert_viewport(VIEWPORT, DEVICE_SCALE_FACTOR)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def render(self, spec, out_dir: Path, name: str) -> dict:
        out_dir = Path(out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        html_path = out_dir / f"{name}.html"
        html_path.write_text(render_html(spec), encoding="utf-8")

        ctx = self._browser.new_context(
            viewport=VIEWPORT, device_scale_factor=DEVICE_SCALE_FACTOR,
            color_scheme=spec.theme, reduced_motion="reduce",
        )
        page = ctx.new_page()
        blocked = []

        def route(r):
            blocked.append(r.request.url)
            r.abort()

        page.route("http://**", route)
        page.route("https://**", route)
        page.goto(html_path.as_uri(), wait_until="load")
        self._guard()
        page.evaluate("document.fonts.ready.then(()=>true)")
        page.evaluate(
            "() => document.fonts.ready.then(() => true)"
        )
        page.wait_for_function("() => document.fonts.status === 'loaded'")
        page.wait_for_timeout(30)

        png = out_dir / f"{name}.png"
        page.screenshot(path=str(png), animations="disabled", caret="hide", scale="css",
                        clip={"x": 0, "y": 0, **VIEWPORT})
        dom = page.evaluate(MEASURE_JS)
        dom["blocked_requests"] = blocked
        dom["aria"] = page.aria_snapshot()
        dom["focus_name"] = page.evaluate(
            "() => { const a = document.activeElement;"
            " if (!a || a === document.body) return null;"
            " const l = a.closest('.field') ? a.closest('.field').querySelector('label') : null;"
            " return l ? l.innerText.trim() : (a.innerText || a.tagName).trim(); }")
        cdp_boxes = collect_cdp_boxes(page, dom)
        dom["cdp_boxes"] = cdp_boxes
        dom["bbox_agreement"] = bbox_agreement(dom, cdp_boxes)
        ctx.close()

        dom["image"] = str(png)
        (out_dir / f"{name}.dom.json").write_text(json.dumps(dom, indent=2), encoding="utf-8")
        return dom


def png_bytes(path) -> bytes:
    return Path(path).read_bytes()
