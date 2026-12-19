"""Disambiguate ScreenSpot-Pro bbox format: [x,y,w,h] vs [x1,y1,x2,y2]."""
import json, pathlib, urllib.request, sys
sys.stdout.reconfigure(encoding="utf-8")
url = "https://huggingface.co/datasets/likaixin/ScreenSpot-Pro/resolve/main/annotations/android_studio_macos.json"
dst = pathlib.Path(r"D:\Programs\Cache\temp\sspro-android.json")
if not dst.exists():
    req = urllib.request.Request(url, headers={"User-Agent": "savvy-dataset-check/1.0"})
    dst.write_bytes(urllib.request.urlopen(req, timeout=120).read())
rows = json.loads(dst.read_text(encoding="utf-8"))
print("rows", len(rows), "keys", sorted(rows[0].keys()))
viol_xywh = viol_xyxy = 0
for r in rows:
    x, y, a, b = r["bbox"]
    w, h = r["img_size"]
    if x + a > w + 1e-6 or y + b > h + 1e-6:
        viol_xywh += 1
    if a > w + 1e-6 or b > h + 1e-6:
        viol_xyxy += 1
print("violations if [x,y,w,h]:", viol_xywh, "| violations if [x1,y1,x2,y2]:", viol_xyxy)
print("sample bbox/img_size:", [(r["bbox"], r["img_size"]) for r in rows[:3]])
