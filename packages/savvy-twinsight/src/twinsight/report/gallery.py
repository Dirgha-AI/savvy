from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

PAD, HEADER = 12, 34


def pair_sheet(base_png: Path, twin_png: Path, out: Path, title: str,
               verdict: str, pred_base: str, pred_twin: str,
               gt_base: str, gt_twin: str, width: int = 1280,
               boxes=None) -> Path:
    base = Image.open(base_png).convert("RGB")
    twin = Image.open(twin_png).convert("RGB")
    scale = width / (base.width * 2 + PAD * 3)
    tw = int(base.width * scale)
    th = int(base.height * scale)
    base = base.resize((tw, th), Image.LANCZOS)
    twin = twin.resize((tw, th), Image.LANCZOS)

    sheet = Image.new("RGB", (tw * 2 + PAD * 3, th + HEADER + 54), "#0b0d11")
    sheet.paste(base, (PAD, HEADER))
    sheet.paste(twin, (tw + PAD * 2, HEADER))

    d = ImageDraw.Draw(sheet)
    if boxes:
        for idx, box in enumerate(boxes):
            if not box:
                continue
            x, y, w, h = box
            ox = PAD + idx * (tw + PAD)
            oy = HEADER
            d.rectangle([ox + x * scale, oy + y * scale,
                         ox + (x + w) * scale, oy + (y + h) * scale],
                        outline="#e5484d", width=4)
    d.text((PAD, 10), title, fill="#eef1f5")
    d.text((PAD, HEADER + th + 8), f"base  pred={pred_base}  truth={gt_base}", fill="#8fb596")
    d.text((tw + PAD * 2, HEADER + th + 8), f"twin  pred={pred_twin}  truth={gt_twin}",
           fill="#d98a8a")
    d.text((PAD, HEADER + th + 28), verdict, fill="#d6b46a")

    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out)
    return out
