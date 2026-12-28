from __future__ import annotations

import base64
import html
import json
from pathlib import Path
from string import Template

TEMPLATE = Template(r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>TwinSight audit</title>
<style>
  :root { --bg:#ffffff; --canvas:#fbfaf7; --surface:#ffffff; --soft:#f4f6fa;
          --line:#e2e8f0; --line-strong:#cbd5e1; --text:#0f172a;
          --muted:#475569; --accent:#1f4fd8; --accent-soft:#eef3ff; --bad:#b91c1c; }
  * { box-sizing:border-box; margin:0; padding:0; }
  body { background:var(--canvas); color:var(--text);
         font:15px/1.55 -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
         -webkit-font-smoothing:antialiased; }
  header { position:sticky; top:0; z-index:10; display:flex; gap:10px 16px; align-items:center;
           flex-wrap:wrap; padding:12px 24px; background:rgba(255,255,255,.96);
           backdrop-filter:blur(8px); border-bottom:1px solid var(--line); }
  .brand { display:flex; align-items:center; gap:10px; }
  .dot { width:10px; height:10px; border-radius:999px; background:var(--accent); display:inline-block; }
  .grow { flex:1; }
  .pill { font-variant-numeric:tabular-nums; color:var(--muted); font-size:13px; white-space:nowrap; }
  .counter-pill { font-variant-numeric:tabular-nums; background:var(--accent-soft); color:var(--accent);
                  font-weight:600; font-size:12px; padding:4px 10px; border-radius:999px; white-space:nowrap; }
  main { padding:20px 24px 32px; max-width:1440px; margin:0 auto; }
  .imgs { display:grid; grid-template-columns:1fr 1fr; gap:16px; }
  figure { background:var(--surface); border:1px solid var(--line); border-radius:14px;
           padding:12px; box-shadow:0 2px 10px rgba(15,23,42,.04); transition:border-color .15s ease; }
  figure:hover { border-color:var(--line-strong); }
  figure img { width:100%; height:auto; display:block; border-radius:8px; border:1px solid var(--line); }
  figcaption { display:flex; align-items:center; justify-content:space-between;
               color:var(--muted); font-size:12px; font-weight:600; letter-spacing:.04em;
               text-transform:uppercase; padding:10px 4px 2px; }
  .prompt { background:var(--surface); border:1px solid var(--line); border-left:3px solid var(--accent);
            border-radius:12px; padding:14px 18px; margin:16px 0;
            box-shadow:0 1px 4px rgba(15,23,42,.03); display:grid; gap:6px; }
  .prompt-row { display:flex; gap:10px; align-items:baseline; flex-wrap:wrap; }
  .prompt-label { font-size:11px; font-weight:700; letter-spacing:.08em; text-transform:uppercase;
                  color:var(--accent); min-width:56px; }
  .target-chip { font-family:ui-monospace, "SF Mono", Menlo, Consolas, monospace; font-size:13px;
                 background:var(--soft); border:1px solid var(--line); padding:2px 8px; border-radius:6px; }
  .rubric { background:var(--surface); border:1px solid var(--line); border-radius:14px;
            padding:4px 18px; box-shadow:0 1px 4px rgba(15,23,42,.03); }
  .q { display:flex; align-items:center; gap:12px; padding:12px 0; border-bottom:1px solid var(--line); }
  .q:last-child { border-bottom:0; }
  .q span { flex:1; font-size:14.5px; color:var(--text); }
  .q-btns { display:flex; gap:8px; flex-shrink:0; }
  button { font:inherit; font-size:13.5px; font-weight:600; padding:8px 16px; min-height:40px;
           border-radius:10px; cursor:pointer; background:var(--surface); color:var(--text);
           border:1px solid var(--line-strong); transition:all .15s ease; }
  button[data-q] { min-width:68px; }
  button[aria-pressed="true"] { background:var(--accent); border-color:var(--accent); color:#ffffff;
                                box-shadow:0 2px 6px rgba(31,79,216,.25); }
  button:hover { border-color:var(--accent); background:var(--accent-soft); }
  button[aria-pressed="true"]:hover { background:#1942b8; color:#ffffff; }
  button:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
  .btn-primary { background:var(--accent); color:#ffffff; border-color:var(--accent); }
  .btn-primary:hover { background:#1942b8; color:#ffffff; }
  .shot { display:block; width:100%; padding:0; min-height:0; border:0; background:none;
          cursor:zoom-in; border-radius:8px; }
  .shot:hover { background:none; }
  .shot:focus-visible { outline:2px solid var(--accent); outline-offset:3px; }
  .zoom { position:fixed; inset:0; z-index:20; display:none; align-items:center;
          justify-content:center; padding:64px 24px 24px; background:rgba(255,255,255,.97);
          backdrop-filter:blur(6px); }
  .zoom[data-open="true"] { display:flex; }
  .zoom img { max-width:100%; max-height:100%; width:auto; height:auto; border-radius:12px;
              border:1px solid var(--line); box-shadow:0 16px 40px rgba(15,23,42,.12); }
  .zoom .close { position:absolute; top:16px; right:24px; }
  .row { display:flex; gap:12px; align-items:center; margin-top:14px; flex-wrap:wrap; }
  .field-label { display:flex; align-items:center; gap:8px; font-size:13px; font-weight:600; color:var(--muted); }
  select, textarea, input { font:inherit; font-size:13.5px; background:var(--surface); color:var(--text);
                            border:1px solid var(--line-strong); border-radius:10px; padding:8px 12px; }
  select:focus-visible, textarea:focus-visible, input:focus-visible { outline:2px solid var(--accent); outline-offset:1px; }
  textarea { flex:1; min-width:240px; resize:vertical; }
  kbd { background:var(--soft); color:var(--text); border:1px solid var(--line-strong);
        border-radius:5px; padding:1px 6px; font-family:ui-monospace, monospace; font-size:12px; }
  .bar { height:6px; background:var(--line); border-radius:999px; overflow:hidden;
         flex:0 1 180px; min-width:80px; }
  .bar > i { display:block; height:100%; background:var(--accent); border-radius:999px;
             width:0; transition:width .2s ease; }
  @media (max-width:720px) {
    header { padding:10px 14px; }
    .bar { order:10; flex:1 1 100%; }
    .imgs { grid-template-columns:1fr; }
    main { padding:14px; }
    .q { flex-direction:column; align-items:stretch; gap:8px; }
    .q-btns { justify-content:flex-start; }
  }
</style></head><body>
<header>
  <div class="brand">
    <span class="dot" aria-hidden="true"></span>
    <h1 style="font-size:16px;font-weight:700;letter-spacing:-.01em;margin:0">TwinSight audit</h1>
  </div>
  <span class="counter-pill" id="counter" aria-live="polite">1 / $n</span>
  <div class="bar" aria-hidden="true"><i id="fill"></i></div>
  <span class="grow"></span>
  <label class="field-label">Rater <input id="rater" value="$rater" size="6"></label>
  <button id="export">Export annotations</button>
</header>
<main>
  <div class="imgs">
    <figure>
      <button class="shot" data-shot="imgA" aria-label="Enlarge screenshot A">
        <img id="imgA" alt="Screenshot A of the current pair"></button>
      <figcaption><span>Base · Frame A</span><span>Click to zoom</span></figcaption></figure>
    <figure>
      <button class="shot" data-shot="imgB" aria-label="Enlarge screenshot B">
        <img id="imgB" alt="Screenshot B of the current pair"></button>
      <figcaption><span>Twin · Frame B</span><span>Click to zoom</span></figcaption></figure>
  </div>
  <div class="prompt">
    <div class="prompt-row"><span class="prompt-label">Task</span><span id="instruction"></span></div>
    <div class="prompt-row"><span class="prompt-label">Target</span><code class="target-chip" id="ask"></code></div>
  </div>
  <div class="rubric">
    <div class="q" role="group" aria-labelledby="q1-label">
      <span id="q1-label">Q1 — Do both screenshots show the same screen at the same size?</span>
      <div class="q-btns"><button data-q="q1" data-v="1" aria-pressed="false" aria-label="Q1 — Yes">Yes</button><button data-q="q1"
        data-v="0" aria-pressed="false" aria-label="Q1 — No">No</button></div></div>
    <div class="q" role="group" aria-labelledby="q2-label">
      <span id="q2-label">Q2 — Does the visible difference between A and B unambiguously change
      the answer?</span>
      <div class="q-btns"><button data-q="q2" data-v="1" aria-pressed="false" aria-label="Q2 — Yes">Yes</button><button data-q="q2"
        data-v="0" aria-pressed="false" aria-label="Q2 — No">No</button></div></div>
    <div class="q" role="group" aria-labelledby="q3-label">
      <span id="q3-label">Q3 — Is the target unambiguous — exactly one element matches?</span>
      <div class="q-btns"><button data-q="q3" data-v="1" aria-pressed="false" aria-label="Q3 — Yes">Yes</button><button data-q="q3"
        data-v="0" aria-pressed="false" aria-label="Q3 — No">No</button></div></div>
  </div>
  <div class="row">
    <label class="field-label">Defect
      <select id="defect" aria-label="Defect">
        <option>NONE</option><option>BLANK</option><option>CLIPPED</option>
        <option>OVERLAP</option><option>MISMATCH</option><option>OTHER</option>
      </select></label>
    <label class="field-label" style="flex:1">Note
      <textarea id="note" rows="1" placeholder="Optional (not scored)"
        style="width:100%"></textarea></label>
  </div>
  <div class="row">
    <button id="prev">← Previous</button>
    <button id="next" class="btn-primary">Next →</button>
    <span class="pill">keys <kbd>1</kbd>/<kbd>0</kbd> answer, <kbd>j</kbd>/<kbd>k</kbd> move,
      <kbd>e</kbd> export</span>
  </div>
</main>
<div class="zoom" id="zoom" data-open="false" role="dialog" aria-modal="true"
     aria-label="Enlarged screenshot">
  <button class="close" id="zoom-close">Close</button>
  <img id="zoom-img" alt="">
</div>
<script>
const PAIRS = $pairs;
const KEY = "twinsight-audit-$dataset";
let idx = 0;
let state = {};
try { state = JSON.parse(localStorage.getItem(KEY) || "{}"); } catch (e) { state = {}; }

function cur() { return PAIRS[idx]; }
function persist() {
  try { localStorage.setItem(KEY, JSON.stringify(state)); } catch (e) {}
}
function render() {
  const p = cur();
  document.getElementById("imgA").src = p.a;
  document.getElementById("imgB").src = p.b;
  document.getElementById("instruction").textContent = p.instruction;
  document.getElementById("ask").textContent = p.ask;
  document.getElementById("defect").value = state[p.pair_id]?.defect || "NONE";
  document.getElementById("note").value = state[p.pair_id]?.note || "";
  document.getElementById("counter").textContent = (idx + 1) + " / " + PAIRS.length;
  document.getElementById("fill").style.width = (100 * (idx + 1) / PAIRS.length) + "%";
  document.querySelectorAll("button[data-q]").forEach(b => {
    const v = state[p.pair_id]?.[b.dataset.q];
    b.setAttribute("aria-pressed", String(v === Number(b.dataset.v)));
  });
}
function answer(q, v) {
  const p = cur();
  state[p.pair_id] = Object.assign({pair_id: p.pair_id}, state[p.pair_id] || {});
  state[p.pair_id][q] = v;
  persist(); render();
}
document.querySelectorAll("button[data-q]").forEach(b =>
  b.addEventListener("click", () => answer(b.dataset.q, Number(b.dataset.v))));
document.getElementById("defect").addEventListener("change", e => {
  const p = cur();
  state[p.pair_id] = Object.assign({pair_id: p.pair_id}, state[p.pair_id] || {});
  state[p.pair_id].defect = e.target.value; persist();
});
document.getElementById("note").addEventListener("change", e => {
  const p = cur();
  state[p.pair_id] = Object.assign({pair_id: p.pair_id}, state[p.pair_id] || {});
  state[p.pair_id].note = e.target.value; persist();
});
document.getElementById("next").addEventListener("click", () => {
  if (idx < PAIRS.length - 1) { idx++; render(); }
});
document.getElementById("prev").addEventListener("click", () => {
  if (idx > 0) { idx--; render(); }
});
document.getElementById("export").addEventListener("click", () => {
  const rater = document.getElementById("rater").value || "r1";
  const annotations = PAIRS
    .filter(p => state[p.pair_id])
    .map(p => Object.assign({rater}, state[p.pair_id]));
  const blob = new Blob([JSON.stringify({dataset: "$dataset", rater, annotations}, null, 2)],
                        {type: "application/json"});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "annotations-" + rater + ".json";
  a.click();
});
const zoom = document.getElementById("zoom");
const zoomImg = document.getElementById("zoom-img");
const zoomClose = document.getElementById("zoom-close");
let lastShot = null;
function openZoom(id) {
  const img = document.getElementById(id);
  zoomImg.src = img.src;
  zoomImg.alt = img.alt;
  lastShot = document.querySelector('button[data-shot="' + id + '"]');
  document.querySelector("header").inert = true;
  document.querySelector("main").inert = true;
  zoom.setAttribute("data-open", "true");
  zoomClose.focus();
}
function closeZoom() {
  zoom.setAttribute("data-open", "false");
  document.querySelector("header").inert = false;
  document.querySelector("main").inert = false;
  if (lastShot) lastShot.focus();
}
document.querySelectorAll("button[data-shot]").forEach(b =>
  b.addEventListener("click", () => openZoom(b.dataset.shot)));
zoomClose.addEventListener("click", closeZoom);
zoom.addEventListener("click", e => { if (e.target === zoom) closeZoom(); });
document.addEventListener("keydown", e => {
  if (zoom.getAttribute("data-open") === "true") {
    if (e.key === "Escape") { e.preventDefault(); closeZoom(); }
    return;
  }
  if (e.target.matches("input, textarea, select")) return;
  if (e.key === "1" || e.key === "0") {
    const qs = ["q1", "q2", "q3"];
    const p = cur();
    const nextQ = qs.find(q => state[p.pair_id]?.[q] === undefined) || "q3";
    answer(nextQ, Number(e.key));
  }
  if (e.key === "j") document.getElementById("next").click();
  if (e.key === "k") document.getElementById("prev").click();
  if (e.key === "e") document.getElementById("export").click();
});
render();
</script></body></html>""")


def _b64(path: Path) -> str:
    return "data:image/png;base64," + base64.b64encode(Path(path).read_bytes()).decode()


def build(payload: dict, out: Path, limit: int | None = None,
          dataset_dir: Path | None = None) -> Path:
    pairs = payload["pairs"][:limit] if limit else payload["pairs"]

    def _resolve(raw) -> Path:
        p = Path(raw)
        if p.is_absolute():
            return p
        candidates = []
        if dataset_dir:
            candidates.append(Path(dataset_dir) / p)
        candidates.append(Path.cwd() / p)
        candidates.append(Path("datasets") / str(payload.get("dataset", "")) / p)
        for c in candidates:
            if c.exists():
                return c
        return candidates[0]

    embedded = [{
        "pair_id": p["pair_id"],
        "instruction": p["instruction"],
        "ask": str(p.get("ask", "")),
        "a": _b64(_resolve(p["base_image"])),
        "b": _b64(_resolve(p["twin_image"])),
    } for p in pairs]
    doc = TEMPLATE.substitute(
        n=len(embedded),
        dataset=payload.get("dataset", "twinsight"),
        rater="r1",
        pairs=json.dumps(embedded),
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(doc, encoding="utf-8", newline="\n")
    return out
