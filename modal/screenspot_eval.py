"""Savvy Phase-0 eval on Modal: ScreenSpot / ScreenSpot-Pro grounding baselines.

Smoke-first: the default entrypoint is small and cheap; full runs are opt-in.
Every run writes a JSON receipt (model, dataset, counts, accuracy per group,
wall GPU-hours) to the savvy-results volume.

Usage:
  modal run screenspot_eval.py --model Qwen/Qwen3-VL-4B-Instruct --limit 20
  modal run screenspot_eval.py --model Qwen/Qwen3-VL-4B-Instruct --limit 0
  modal run screenspot_eval.py::main_large --model microsoft/Fara1.5-9B --limit 0
  modal run screenspot_eval.py --pro --per-app 10            # ScreenSpot-Pro subset
  modal run screenspot_eval.py --pro --per-app 0             # full Pro
  modal run screenspot_eval.py --adapter /models/grounder-v0/checkpoint-2000 --pro
  modal run screenspot_eval.py --adapter "base=Qwen/Qwen3-VL-4B-Instruct,adapter=/models/grounder-v0"

--adapter evaluates a PEFT LoRA adapter (from modal/train_grounder.py) on top of
its base model; the base in the reference wins over --model.

--prompt-mode native uses each model family's documented action/point format
(Qwen3-VL point_2d 0-1000, UI-TARS click(start_box=...), Fara1.5 computer_use
tool call) instead of the generic 0-1 JSON prompt. Run with PYTHONPATH=src so
Modal can mount the local savvy package (grounding_prompts.py).

  modal run modal/screenspot_eval.py::main --prompt-mode native --model Qwen/Qwen3-VL-4B-Instruct --pro --per-app 0
  modal run modal/screenspot_eval.py::main_large --prompt-mode native --model microsoft/Fara1.5-9B --limit 0
  modal run modal/screenspot_eval.py::main_large --prompt-mode native --model ByteDance-Seed/UI-TARS-1.5-7B --limit 0
"""
from __future__ import annotations

import json
import re
import time
import uuid

import modal

app = modal.App("savvy-screenspot")

hf_cache = modal.Volume.from_name("savvy-hf-cache", create_if_missing=True)
results = modal.Volume.from_name("savvy-results", create_if_missing=True)
models = modal.Volume.from_name("savvy-models", create_if_missing=True)

image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install(
        "torch",
        "torchvision",
        "transformers>=4.55",
        "accelerate",
        "datasets",
        "peft",
        "pillow",
        "huggingface_hub[hf_transfer]",
    )
    .env({"HF_HUB_ENABLE_HF_TRANSFER": "1"})
    # The eval imports savvy.grounding_prompts inside the container. add_local_*
    # must stay the LAST build step; the local client must run with
    # PYTHONPATH=src (same convention as modal/train_grounder.py).
    .add_local_python_source("savvy")
)

PRO_REPO = "likaixin/ScreenSpot-Pro"


def _find_bbox(row: dict):
    for key in ("bbox", "bounds", "bbox_list", "box"):
        if key in row and row[key] is not None:
            return list(row[key])
    return None


def _inside(point, bbox, mode: str, width: int = 0, height: int = 0,
            normalized: bool = True) -> bool:
    px, py = point
    x, y, a, b = bbox[:4]
    # Default remains backward-compatible; Pro always supplies pixels, even <1.
    if normalized and min(x, y, a, b) >= 0 and max(abs(x), abs(y), abs(a), abs(b)) <= 1.0 and width and height:
        x, a = x * width, a * width
        y, b = y * height, b * height
    if mode == "xywh":
        return x <= px <= x + a and y <= py <= y + b
    return x <= px <= a and y <= py <= b  # xyxy


def _nums(v) -> list[float]:
    return [float(n) for n in re.findall(r"-?\d+\.?\d*", str(v))]


def _candidates(raw: str) -> list[tuple[float, float]]:
    """All plausible (x, y) pairs in a model reply: JSON forms first, number pairs after."""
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


def _to_px(p: tuple[float, float], w: int, h: int, raw: str = "") -> tuple[float, float]:
    x, y = p
    if "box_start" in raw or "start_box" in raw:  # UI-TARS family: 0-1000 relative
        return x / 1000 * w, y / 1000 * h
    if 0 <= x <= 1 and 0 <= y <= 1:
        return x * w, y * h
    if 0 <= x <= 1000 and 0 <= y <= 1000 and (x > w or y > h):
        return x / 1000 * w, y / 1000 * h
    return x, y  # already pixels


def _result_name(model_id: str, kind: str, n: int, max_pixels: int, adapter: str = "",
                 prompt_mode: str = "generic") -> str:
    """Unique per-config row-file name: model, kind, n, resolution, adapter, prompt mode, stamp.

    The original scheme (model__kind__n.json) collided across resolutions and
    adapters and overwrote earlier row-level predictions; every run now gets
    its own file.  Prompt mode is in the name so generic and native runs of
    the same model never collide.
    """
    name = model_id.replace("/", "__") + "__" + kind + f"__n{n}__mp{max_pixels}"
    if adapter:
        tag = adapter.strip("/").replace("/", "_").replace(":", "_")
        name += "__adapter-" + tag
    name += f"__p-{prompt_mode}"
    return f"{name}__{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{uuid.uuid4().hex[:8]}.json"


def _score(model_id: str, samples: list[dict], max_pixels: int, gpu_name: str, kind: str,
           adapter: str = "", prompt_mode: str = "generic") -> dict:
    """samples: [{image: PIL, instruction: str, bbox: list|None, group: str}]"""
    import torch
    from transformers import AutoProcessor, AutoModelForImageTextToText

    from savvy.grounding_prompts import PROMPT_MODES, build_prompt, parse_native_point

    if prompt_mode not in PROMPT_MODES:
        raise ValueError(f"prompt_mode must be one of {PROMPT_MODES}, got {prompt_mode!r}")

    t_start = time.time()
    try:
        proc = AutoProcessor.from_pretrained(model_id, max_pixels=max_pixels)
    except TypeError:
        proc = AutoProcessor.from_pretrained(model_id)
    model = AutoModelForImageTextToText.from_pretrained(
        model_id, torch_dtype=torch.bfloat16, device_map="auto"
    )
    if adapter:
        from peft import PeftModel  # lazy: only an adapter run needs peft

        model = PeftModel.from_pretrained(model, adapter)
    model.eval()

    rows, correct_xywh, correct_xyxy, parse_fail = [], 0, 0, 0
    # ScreenSpot and ScreenSpot-Pro boxes are both xyxy (ScreenSpot normalized
    # 0-1, Pro in pixels). Historical receipts scored ScreenSpot lenient/by_group
    # with xywh on normalized boxes (inflating them); that mode is corrected here.
    box_mode = "xyxy"
    for i, sample in enumerate(samples):
        instr, img, bbox = sample["instruction"], sample["image"].convert("RGB"), sample["bbox"]
        # Generic keeps its historical 0-1 JSON prompt and _candidates/_to_px
        # path byte-for-byte. Native asks for each family's action/point format
        # and parses it strictly via parse_native_point (normalized 0-1).
        prompt_text = build_prompt(model_id, instr, prompt_mode)
        messages = [{
            "role": "user",
            "content": [
                {"type": "image"},
                {"type": "text", "text": prompt_text},
            ],
        }]
        text = proc.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        inputs = proc(text=[text], images=[img], return_tensors="pt").to(model.device)
        # Native action replies carry a Thought / tool call before the point, so
        # the generic 48-token cap would truncate them.
        max_new_tokens = 48 if prompt_mode == "generic" else (512 if "fara" in model_id.lower() else 256)
        with torch.inference_mode():
            out = model.generate(**inputs, max_new_tokens=max_new_tokens, do_sample=False)
        raw = proc.decode(out[0, inputs["input_ids"].shape[1]:], skip_special_tokens=True)
        if prompt_mode == "native":
            # Qwen2.5-VL emits ABSOLUTE pixels in the processor's resized input
            # frame (cookbook: input_height/width = image_grid_thw * patch_size).
            # Pass that frame when available so normalization is right at 4 MP,
            # where the processor downscales >4 MP screenshots; all other
            # families ignore the dimensions and use img.width/img.height.
            frame_w, frame_h = img.width, img.height
            if "qwen2.5-vl" in model_id.lower():
                try:
                    grid = inputs.get("image_grid_thw")
                    if grid is not None and len(grid) > 0:
                        patch = int(getattr(getattr(proc, "image_processor", proc),
                                            "patch_size", 14) or 14)
                        gw, gh = float(grid[0][2]) * patch, float(grid[0][1]) * patch
                        if gw > 0 and gh > 0:
                            frame_w, frame_h = gw, gh
                except Exception:
                    pass
            pt_norm = parse_native_point(model_id, raw, image_width=frame_w,
                                         image_height=frame_h)
            pts = [(pt_norm[0] * img.width, pt_norm[1] * img.height)] if pt_norm is not None else []
        else:
            pts = [_to_px(p, img.width, img.height, raw) for p in _candidates(raw)]
        if not pts:
            parse_fail += 1
        strict_pt = pts[0] if pts else None
        ok_xywh = ok_xyxy = None
        if strict_pt and bbox:
            ok_xywh = _inside(strict_pt, bbox, "xywh", img.width, img.height, normalized=not kind.endswith("-pro"))
            ok_xyxy = _inside(strict_pt, bbox, "xyxy", img.width, img.height, normalized=not kind.endswith("-pro"))
            correct_xywh += int(ok_xywh)
            correct_xyxy += int(ok_xyxy)
        lenient_ok = any(_inside(p, bbox, box_mode, img.width, img.height, normalized=not kind.endswith("-pro")) for p in pts) if bbox else False
        rows.append({"i": i, "instruction": instr, "bbox": bbox, "point": strict_pt,
                     "image_size_px": [img.width, img.height],
                     "lenient_ok": lenient_ok, "group": sample.get("group", "?"),
                     "ok_xywh": ok_xywh, "ok_xyxy": ok_xyxy,
                     "raw": raw})
        if (i + 1) % 50 == 0:
            print(f"{i + 1}/{len(samples)} correct_xywh={correct_xywh} parse_fail={parse_fail}", flush=True)

    n = len(samples)
    gpu_hours = (time.time() - t_start) / 3600
    group_key = "ok_xyxy" if box_mode == "xyxy" else "ok_xywh"
    groups: dict[str, dict] = {}
    for r in rows:
        g = groups.setdefault(r["group"], {"n": 0, "correct": 0})
        g["n"] += 1
        g["correct"] += int(bool(r[group_key]))
    groups = {k: {"n": v["n"], "accuracy": round(v["correct"] / v["n"], 4)} for k, v in sorted(groups.items())}
    receipt = {
        "kind": kind, "model": model_id, "samples": n,
        "accuracy_xywh": round(correct_xywh / n, 4),
        "accuracy_xyxy": round(correct_xyxy / n, 4),
        "accuracy_lenient": round(sum(int(r["lenient_ok"]) for r in rows) / n, 4),
        "by_group": groups, "by_group_box": box_mode, "parse_failures": parse_fail, "gpu": gpu_name,
        "gpu_hours_wall": round(gpu_hours, 4), "max_pixels": max_pixels,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "prompt_mode": prompt_mode,
        # Row-level files are offline-rescoring inputs, not aggregate-only receipts.
        "bbox_mode": box_mode, "bbox_normalized": not kind.endswith("-pro"),
        "image_size_policy": "original-rgb-pixels",
        "expected_samples": n,
        "offline_protocol": (
            "qwen3-native"
            if prompt_mode == "native" and "qwen3" in model_id.lower()
            else "generic" if prompt_mode == "generic"
            else "native-unspecified"
        ),
    }
    if adapter:  # absent on the no-adapter path, which stays byte-identical
        receipt["adapter"] = adapter
    name = _result_name(model_id, kind, n, max_pixels, adapter, prompt_mode)
    receipt["result_file"] = name
    with open(f"/results/{name}", "w", encoding="utf-8") as fh:
        json.dump({
            "schema": (
                "savvy.screenspot-pro-predictions/v1" if kind.endswith("-pro")
                else "savvy.screenspot-predictions/v1"
            ),
            "protocol": receipt["offline_protocol"],
            "bbox_mode": box_mode,
            "bbox_normalized": not kind.endswith("-pro"),
            "expected_samples": n,
            "receipt": receipt,
            "rows": rows,
        }, fh, indent=1)
    results.commit()
    print(json.dumps(receipt, indent=2), flush=True)
    return receipt


def _load_screenspot(dataset: str, limit: int) -> list[dict]:
    from datasets import load_dataset
    ds = load_dataset(dataset, split="test")
    print("features:", ds.features, flush=True)
    if limit and limit > 0:
        ds = ds.select(range(min(limit, len(ds))))
    return [{
        "image": s["image"], "instruction": s.get("instruction") or s.get("text") or "",
        "bbox": _find_bbox(s), "group": f"{s.get('data_source', '?')}/{s.get('data_type', '?')}",
    } for s in ds]


def _load_pro(per_app: int) -> list[dict]:
    """ScreenSpot-Pro: annotations/<app>.json + images/. Downloaded inside the container only."""
    from huggingface_hub import HfApi, hf_hub_download
    from PIL import Image

    api = HfApi()
    ann_files = sorted(f for f in api.list_repo_files(PRO_REPO, repo_type="dataset")
                       if f.startswith("annotations/") and f.endswith(".json"))
    samples: list[dict] = []
    for ann_path in ann_files:
        app_name = ann_path.split("/")[-1].removesuffix(".json")
        local = hf_hub_download(PRO_REPO, ann_path, repo_type="dataset")
        rows = json.loads(open(local, encoding="utf-8").read())
        if isinstance(rows, dict):
            rows = rows.get("data") or rows.get("annotations") or rows.get("images") or []
        if per_app > 0:
            rows = rows[:per_app]
        if rows and not samples:
            print("annotation keys:", sorted(rows[0].keys()), flush=True)
        for r in rows:
            img_rel = next((r[k] for k in ("img_filename", "image", "image_path", "filename", "file_name") if r.get(k)), None)
            if not img_rel:
                continue
            instr = next((r[k] for k in ("instruction", "text", "prompt", "question", "desc") if r.get(k)), "")
            bbox = _find_bbox(r) or next((r[k] for k in ("position", "bbox_abs", "coords") if r.get(k)), None)
            img_path = hf_hub_download(PRO_REPO, f"images/{img_rel}" if not img_rel.startswith("images/") else img_rel,
                                      repo_type="dataset")
            samples.append({"image": Image.open(img_path).copy(), "instruction": str(instr),
                            "bbox": list(bbox) if bbox else None, "group": app_name})
    print(f"pro samples: {len(samples)} from {len(ann_files)} apps (per_app={per_app})", flush=True)
    return samples


@app.function(image=image, gpu="L4", timeout=10800,
              volumes={"/root/.cache/huggingface": hf_cache, "/results": results, "/models": models})
def eval_screenspot(model_id: str, dataset: str = "bevaya/ScreenSpot", limit: int = 20,
                    max_pixels: int = 1_048_576, pro: bool = False, per_app: int = 10,
                    adapter: str = "", prompt_mode: str = "generic") -> dict:
    samples = _load_pro(per_app) if pro else _load_screenspot(dataset, limit)
    return _score(model_id, samples, max_pixels, "L4",
                  "savvy-phase0-screenspot-pro" if pro else "savvy-phase0-screenspot", adapter,
                  prompt_mode)


@app.function(image=image, gpu="L40S", timeout=5400,
              volumes={"/root/.cache/huggingface": hf_cache, "/results": results, "/models": models})
def eval_screenspot_large(model_id: str, dataset: str = "bevaya/ScreenSpot", limit: int = 0,
                          max_pixels: int = 1_048_576, pro: bool = False, per_app: int = 10,
                          adapter: str = "", prompt_mode: str = "generic") -> dict:
    samples = _load_pro(per_app) if pro else _load_screenspot(dataset, limit)
    return _score(model_id, samples, max_pixels, "L40S",
                  "savvy-phase0-screenspot-pro" if pro else "savvy-phase0-screenspot", adapter,
                  prompt_mode)


@app.local_entrypoint()
def main(model: str = "Qwen/Qwen3-VL-4B-Instruct", dataset: str = "bevaya/ScreenSpot",
         limit: int = 20, pro: bool = False, per_app: int = 10,
         max_pixels: int = 1_048_576, adapter: str = "",
         prompt_mode: str = "generic") -> None:
    adapter_path = ""
    if adapter:
        from savvy.adapter_ref import describe, parse_adapter_ref

        model, adapter_path = parse_adapter_ref(adapter)
        print(describe((model, adapter_path)), flush=True)
    receipt = eval_screenspot.remote(model, dataset, limit, max_pixels, pro, per_app, adapter_path,
                                     prompt_mode)
    print(json.dumps(receipt, indent=2))


@app.local_entrypoint()
def main_large(model: str = "microsoft/Fara1.5-9B", dataset: str = "bevaya/ScreenSpot",
               limit: int = 0, pro: bool = False, per_app: int = 10,
               max_pixels: int = 1_048_576, adapter: str = "",
               prompt_mode: str = "generic") -> None:
    adapter_path = ""
    if adapter:
        from savvy.adapter_ref import describe, parse_adapter_ref

        model, adapter_path = parse_adapter_ref(adapter)
        print(describe((model, adapter_path)), flush=True)
    receipt = eval_screenspot_large.remote(model, dataset, limit, max_pixels, pro, per_app,
                                           adapter_path, prompt_mode)
    print(json.dumps(receipt, indent=2))
