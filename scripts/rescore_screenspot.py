"""Re-score saved ScreenSpot receipts offline with a robust, coordinate-space-aware parser.

Reads rows from a Modal volume receipt (bbox + raw model output), regenerates candidate
click points, and reports strict (first candidate) and lenient (any candidate) accuracy.
No GPU. Identical logic applies to every model, so comparisons stay fair.
"""
from __future__ import annotations
import json, re, sys, pathlib
sys.stdout.reconfigure(encoding="utf-8")

def _nums(v) -> list[float]:
    return [float(n) for n in re.findall(r"-?\d+\.?\d*", str(v))]

def candidates(raw: str) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for m in re.finditer(r"\{[^{}]*\}", raw or ""):
        try:
            obj = json.loads(m.group(0))
        except Exception:
            continue
        xs, ys = _nums(obj.get("x")), _nums(obj.get("y"))
        if len(xs) >= 2:
            pts.append((xs[0], xs[1]))
        elif xs and ys:
            pts.append((xs[0], ys[0]))
    if not pts:
        nums = _nums(raw or "")
        pts = [(nums[i], nums[i + 1]) for i in range(0, len(nums) - 1, 2)]
    return pts

def to_px(p: tuple[float, float], w: int, h: int) -> tuple[float, float]:
    x, y = p
    if 0 <= x <= 1 and 0 <= y <= 1:
        return x * w, y * h
    if 0 <= x <= 1000 and 0 <= y <= 1000 and (x > w or y > h):
        return x / 1000 * w, y / 1000 * h
    return x, y  # already pixels

def inside(pt, bbox, w, h, mode="xywh") -> bool:
    if not bbox:
        return False
    px, py = pt
    x, y, a, b = bbox[:4]
    if max(abs(x), abs(y), abs(a), abs(b)) <= 1.0:
        x, a = x * w, a * w
        y, b = y * h, b * h
    if mode == "xywh":
        return x <= px <= x + a and y <= py <= y + b
    return x <= px <= a and y <= py <= b

def rescore(path: pathlib.Path, width=1920, height=1080) -> dict:
    d = json.loads(path.read_text(encoding="utf-8"))
    rows = d["rows"]
    strict = lenient = no_cand = 0
    for r in rows:
        pts = [to_px(p, width, height) for p in candidates(r.get("raw", ""))]
        if not pts:
            no_cand += 1
            continue
        strict += int(inside(pts[0], r.get("bbox"), width, height))
        lenient += int(any(inside(p, r.get("bbox"), width, height) for p in pts))
    n = len(rows)
    return {"file": path.name, "n": n, "strict_acc": round(strict / n, 4),
            "lenient_acc": round(lenient / n, 4), "no_candidate": no_cand,
            "recorded_acc_xywh": d["receipt"].get("accuracy_xywh")}

if __name__ == "__main__":
    for arg in sys.argv[1:]:
        print(json.dumps(rescore(pathlib.Path(arg))), flush=True)
