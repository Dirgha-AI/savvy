"""Savvy Recipe A: grounder LoRA SFT with ms-swift on Modal.

Phase-0 put Qwen3-VL-4B-Instruct at 0.4462 on ScreenSpot-Pro (below the 0.55
gate), so this app fine-tunes a grounding LoRA on GUI SFT data and leaves the
result on the `savvy-models` volume for the existing ScreenSpot-Pro eval.

Usage (no GPU is touched by default). Run with PYTHONPATH=src: the image mounts the
local savvy package for the prepare step's resume helpers.
  modal run modal/train_grounder.py                    # print the plan, exit 0
  modal run modal/train_grounder.py --prepare-only     # stream + normalize the mix (CPU)
  modal run modal/train_grounder.py --build-matched-only  # eval-prompt JSONL (CPU)
  modal run modal/train_grounder.py --train            # L40S LoRA SFT (cost estimate: see recipe)

Phase 1 (4 MP-trained adapter with matched prompt):
  modal run modal/train_grounder.py --prepare-only --sft-dir /data/savvy-sft-4mp --max-pixels 4194304
  modal run modal/train_grounder.py --build-matched-only --sft-dir /data/savvy-sft-4mp
  modal run modal/train_grounder.py --train --sft-dir /data/savvy-sft-4mp --dataset-file train-matched.jsonl --processor-max-pixels 4194304 --max-length 5120 --run-name v4-4mp-matched --epochs 2

Artifacts:
  /data/savvy-sft/train.jsonl   normalized ms-swift SFT rows (savvy-sft-data volume)
  <sft_dir>/train-matched.jsonl eval-prompt-matched rows (from --build-matched-only)
  /models/grounder-v0          LoRA adapter + the 2 kept checkpoints (savvy-models volume)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time

import modal

app = modal.App("savvy-train-grounder")

hf_cache = modal.Volume.from_name("savvy-hf-cache", create_if_missing=True)
models = modal.Volume.from_name("savvy-models", create_if_missing=True)
# The prepared JSONL must survive between prepare_dataset and train, so it needs
# its own volume; savvy-models stays the place where trained artifacts land.
sft_data = modal.Volume.from_name("savvy-sft-data", create_if_missing=True)

# ONE pip layer on purpose: Modal caches the built image by the hash of its
# definition, so the (slow) ms-swift/torch install is paid once and reused by
# every later `modal run` until this list changes.
image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install(
        "ms-swift[llm]>=3.0",
        "torch",
        "torchvision",
        "transformers",
        "datasets",
        "accelerate",
        "huggingface_hub[hf_transfer]",
        "qwen_vl_utils>=0.0.14",  # required by the Qwen3-VL processor
        "decord",
    )
    # The prepare step imports savvy.resume (resume/append helpers). The package
    # is mounted from the local checkout, so the client must run with
    # PYTHONPATH=src (the same prefix every other command in this repo uses).
    # add_local_* must stay the LAST build step (Modal rejects a build step after it).
    .env({
        "HF_HUB_ENABLE_HF_TRANSFER": "1",
        # ModelScope is the download source; without this its cache is ephemeral
        # and every run re-downloads the ~9 GB base model (1.5 h at ~1 MB/s).
        "MODELSCOPE_CACHE": "/root/.cache/huggingface/modelscope",
    })
    .add_local_python_source("savvy")
)

MODEL = "Qwen/Qwen3-VL-4B-Instruct"
SFT_DIR = "/data/savvy-sft"
OUT_DIR = "/models/grounder-v0"
# Same cap as the Phase-0 eval default: keeps Qwen3-VL image tokens ~1.3k,
# which leaves room inside --max_length 2048 for the prompt and answer.
MAX_PIXELS = 1_048_576

# (HF repo, hard cap). prepare_dataset(min(max_per_source, cap)) per source.
# Verified 2026-12-16 by live prepare runs: only these stream cleanly into image+instruction+bbox.
# Dropped with evidence: OS-Atlas first config has only an image column; AMEX and Aria-UI
# images live in multi-disk zips / archives; GUI-Odyssey hides actions in a JSON string;
# FiftyOne-GUI-Grounding has no annotations. Re-add when archive-extraction parsers exist.
SOURCES = [
    ("zonghanHZH/AMEX-8k", 5000),
    ("Miaosen/Grounding-Anything-GUI", 5000),
]

INSTR_KEYS = (
    "instruction", "instr", "text", "query", "goal", "task", "prompt",
    "question", "desc", "description", "intent", "caption",
)
BBOX_KEYS = (
    "bbox", "boxes", "bounds", "box", "bbox_list", "position", "coordinates",
    "coord", "rect", "target_bbox", "element_bbox", "click_bbox", "target", "point",
)


# ---------------------------------------------------------------- row parsing
def _find_image(row: dict, repo: str | None = None, file_index: dict[str, str] | None = None):
    """Return a PIL image from any column (nested included), by type first, name second."""
    from io import BytesIO

    from PIL import Image

    def as_image(key: str, value):
        if isinstance(value, Image.Image):
            return value
        if isinstance(value, (bytes, bytearray)) and "image" in key.lower():
            try:
                return Image.open(BytesIO(bytes(value)))
            except Exception:
                return None
        if isinstance(value, dict) and value.get("bytes") and "image" in key.lower():
            try:
                return Image.open(BytesIO(value["bytes"]))
            except Exception:
                return None
        if isinstance(value, str) and repo:
            low = value.lower()
            if "image" in key.lower() or "img" in key.lower() or low.endswith((".png", ".jpg", ".jpeg", ".webp")):
                rel = value.strip().lstrip("./")
                if file_index:
                    rel = file_index.get(rel.split("/")[-1], rel)
                try:
                    from huggingface_hub import hf_hub_download
                    path = hf_hub_download(repo, rel, repo_type="dataset")
                    return Image.open(path).convert("RGB")
                except Exception as exc:
                    print(f"[img] {repo} {rel!r} failed: {exc}", flush=True)
                    return None
        return None

    for key, value in row.items():
        img = as_image(key, value)
        if img is not None:
            return img
    for key, value in row.items():  # nested, e.g. a list of step dicts
        for item in (value if isinstance(value, list) else [value]):
            if isinstance(item, dict):
                for k2, v2 in item.items():
                    img = as_image(k2, v2)
                    if img is not None:
                        return img
    return None


def _find_instruction(row: dict, depth: int = 0) -> str:
    lower = {k.lower(): v for k, v in row.items()}
    for key in INSTR_KEYS:
        value = lower.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for key, value in row.items():
        if isinstance(value, str) and value.strip() and any(
            token in key.lower() for token in ("instr", "query", "text", "prompt", "goal")
        ):
            return value.strip()
    if depth < 3:  # nested, e.g. Aria-UI elements: ['{"text": "...", ...}']
        for value in row.values():
            for item in (value if isinstance(value, list) else [value]):
                if isinstance(item, str) and item.strip().startswith("{"):
                    try:
                        item = json.loads(item)
                    except Exception:
                        continue
                if isinstance(item, dict):
                    nested = _find_instruction(item, depth + 1)
                    if nested:
                        return nested
    return ""


def _as_bbox(value):
    """Best-effort (x1, y1, x2, y2) in the source's own units, or None."""
    if value is None:
        return None
    if isinstance(value, dict):
        lower = {k.lower(): v for k, v in value.items()}
        if all(k in lower for k in ("x", "y", "w", "h")) and all(
            isinstance(lower[k], (int, float)) for k in ("x", "y", "w", "h")
        ):
            x, y, w, h = (float(lower["x"]), float(lower["y"]), float(lower["w"]), float(lower["h"]))
            return x, y, x + w, y + h
        for xa, ya, xb, yb in (("x1", "y1", "x2", "y2"), ("left", "top", "right", "bottom")):
            if all(k in lower for k in (xa, ya, xb, yb)) and all(
                isinstance(lower[k], (int, float)) for k in (xa, ya, xb, yb)
            ):
                return float(lower[xa]), float(lower[ya]), float(lower[xb]), float(lower[yb])
        return None
    if isinstance(value, (list, tuple)):
        if value and isinstance(value[0], (list, tuple, dict)):
            return _as_bbox(value[0])  # multi-annotation rows: take the first box
        nums = [float(n) for n in value if isinstance(n, (int, float))]
        if len(nums) >= 4:
            return nums[0], nums[1], nums[2], nums[3]
        if len(nums) == 2:
            return nums[0], nums[1], nums[0], nums[1]  # a point is a zero-size box
        return None
    nums = [float(n) for n in re.findall(r"-?\d+\.?\d*", str(value))]
    if len(nums) >= 4:
        return nums[0], nums[1], nums[2], nums[3]
    return None


def _find_bbox(row: dict, depth: int = 0):
    lower = {k.lower(): v for k, v in row.items()}
    pos = lower.get("position") or lower.get("position (top-left x&y)")
    size = lower.get("size") or lower.get("size (w&h)")
    if isinstance(pos, (list, tuple)) and isinstance(size, (list, tuple)) and len(pos) >= 2 and len(size) >= 2:
        return pos[0], pos[1], pos[0] + size[0], pos[1] + size[1]
    for key in BBOX_KEYS:
        if key in lower:
            bbox = _as_bbox(lower[key])
            if bbox:
                return bbox
    for key, value in row.items():
        if any(t in key.lower() for t in ("bbox", "box", "bound", "coord", "position", "point")):
            bbox = _as_bbox(value)
            if bbox:
                return bbox
    if depth < 3:  # nested, e.g. Aria-UI elements: ['{"position": [...], "size": [...]}']
        for value in row.values():
            for item in (value if isinstance(value, list) else [value]):
                if isinstance(item, str) and item.strip().startswith("{"):
                    try:
                        item = json.loads(item)
                    except Exception:
                        continue
                if isinstance(item, dict):
                    nested = _find_bbox(item, depth + 1)
                    if nested:
                        return nested
    return None


def _to_xyxy_px(box, width: int, height: int):
    """Rectify a box to pixel xyxy: handles 0-1 relative, 0-1000 relative and xywh."""
    x1, y1, x2, y2 = (float(v) for v in box)
    if max(abs(v) for v in box) <= 1.0:
        x1, x2, y1, y2 = x1 * width, x2 * width, y1 * height, y2 * height
    elif max(abs(v) for v in box) <= 1000 and max(x2, y2) > max(width, height):
        x1, x2, y1, y2 = x1 / 1000 * width, x2 / 1000 * width, y1 / 1000 * height, y2 / 1000 * height
    elif x2 <= width and y2 <= height and (x2 <= x1 or y2 <= y1):
        x2, y2 = x1 + x2, y1 + y2  # xywh
    x1, x2 = sorted((x1, x2))
    y1, y2 = sorted((y1, y2))
    x1, x2 = min(max(x1, 0.0), width), min(max(x2, 0.0), width)
    y1, y2 = min(max(y1, 0.0), height), min(max(y2, 0.0), height)
    if x2 - x1 < 1 or y2 - y1 < 1:
        return None
    return x1, y1, x2, y2


def _save_image(img, source: str, index: int, sft_dir: str = SFT_DIR,
                max_pixels: int = MAX_PIXELS) -> str:
    """Write the image next to the JSONL and return its path.

    JSONL cannot carry raw bytes: ms-swift reads `images` entries as local
    paths (or URLs/base64), so the bytes are materialized as JPEGs instead of
    being inlined into a multi-GB JSONL.  ``max_pixels`` caps the saved image
    area; the default is the Phase-0 1 MP cap, and values above it (e.g.
    4_194_304 for a 4 MP run) are honoured as given.
    """
    from PIL import Image

    if max_pixels <= 0:
        raise ValueError(f"max_pixels must be > 0, got {max_pixels}")
    img = img.convert("RGB")
    if img.width * img.height > max_pixels:
        scale = (max_pixels / (img.width * img.height)) ** 0.5
        img = img.resize((max(1, int(img.width * scale)), max(1, int(img.height * scale))), Image.LANCZOS)
    path = f"{sft_dir}/images/{source}/{index:06d}.jpg"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    img.save(path, "JPEG", quality=90)
    return path


def _file_index(repo: str) -> dict[str, str]:
    """basename -> full path in the dataset repo (for sources that store bare filenames)."""
    try:
        from huggingface_hub import HfApi
        files = HfApi().list_repo_files(repo, repo_type="dataset")
    except Exception:
        return {}
    index: dict[str, str] = {}
    for f in files:
        index.setdefault(f.split("/")[-1], f)
    return index


def _stream(repo: str):
    """Stream a HF dataset without downloading it whole."""
    from datasets import get_dataset_config_names, load_dataset

    try:
        return load_dataset(repo, split="train", streaming=True)
    except Exception:
        pass
    try:
        config = get_dataset_config_names(repo)[0]
        return load_dataset(repo, config, split="train", streaming=True)
    except Exception:
        ds = load_dataset(repo, streaming=True)
        return ds[next(iter(ds))]


# ------------------------------------------------------------------- functions
@app.function(
    image=image,
    timeout=14400,  # 4h: image downloads for large caps exceed the old 1h cap
    volumes={"/root/.cache/huggingface": hf_cache, "/data": sft_data},
)
def prepare_dataset(max_per_source: int = 20000, budget_min: int = 0,
                    sft_dir: str = SFT_DIR, max_pixels: int = MAX_PIXELS) -> dict:
    """Stream the grounding mix, normalize it to ms-swift SFT rows, write JSONL.

    Resumable: an existing train.jsonl is appended to (never truncated) and a
    source already at its cap is skipped.  ``budget_min`` > 0 stops cleanly
    before that many minutes, commits, and prints what was written.
    ``sft_dir`` lets a new mix start in an empty directory instead of being
    appended to an old one with a smaller cap (which would duplicate rows).
    ``max_pixels`` caps each saved image's area (default 1 MP; use 4194304 for
    a 4 MP mix in its own ``sft_dir`` so image paths never collide).
    """
    # Pure stdlib helpers, unit-tested on the host (tests/test_resume.py).  The
    # import stays inside the function so a local `modal run` needs no install.
    from savvy.resume import (
        append_mode,
        count_rows_by_source,
        plan_resume,
        should_stop,
        trim_torn_tail,
    )

    started = time.time()
    budget_s = budget_min * 60
    if max_pixels <= 0:
        raise ValueError(f"max_pixels must be > 0, got {max_pixels}")
    print(f"[prepare] max_pixels cap: {max_pixels}", flush=True)
    os.makedirs(f"{sft_dir}/images", exist_ok=True)
    out_path = f"{sft_dir}/train.jsonl"
    existing = count_rows_by_source(out_path)
    torn = trim_torn_tail(out_path)  # a half-written line must not swallow the next row
    if torn:
        print(f"[resume] dropped a torn tail of {torn} bytes from {out_path}", flush=True)
    mode = append_mode(out_path)
    print(f"[resume] {out_path}: mode {mode!r}, existing {existing}", flush=True)
    counts: dict[str, int] = {}
    skipped_sources: list[str] = []
    run_written = 0
    stopped_for_budget = False
    with open(out_path, mode, encoding="utf-8") as out:
        for repo, cap in SOURCES:
            limit = min(max_per_source, cap) if max_per_source > 0 else cap
            source = repo.split("/")[-1].lower().replace("_", "-")
            done = existing.get(source, 0)
            if plan_resume({source: done}, [source], limit)[source] == 0:
                print(f"[{repo}] SKIP: {done} rows already at cap {limit}", flush=True)
                skipped_sources.append(f"{repo} (at cap {limit})")
                continue
            if done:
                print(
                    f"[{repo}] REDO from 0: {done}/{limit} rows exist, but image indices "
                    "restart at 0 for continuity, so the source is streamed again and old "
                    "rows may duplicate; delete train.jsonl to start clean",
                    flush=True,
                )
            written = skipped = seen = 0
            printed_columns = False
            try:
                stream = _stream(repo)
            except Exception as exc:  # gated/private/missing: report and continue
                print(f"[{repo}] SKIP: {exc}", flush=True)
                counts[repo] = 0
                continue
            file_index = _file_index(repo)
            for row in stream:
                if should_stop(started, time.time(), budget_s):
                    stopped_for_budget = True
                    break
                if written >= limit or seen >= limit * 10:  # don't scan forever for usable rows
                    break
                seen += 1
                if not printed_columns:
                    print(f"[{repo}] columns: " + ", ".join(
                        f"{k}:{type(v).__name__}" for k, v in row.items()), flush=True)
                    for k, v in row.items():
                        if isinstance(v, list) and v:
                            if isinstance(v[0], dict):
                                print(f"[{repo}] nested {k}[0] keys: {sorted(v[0].keys())}", flush=True)
                            else:
                                print(f"[{repo}] {k}[0] sample: {str(v[0])[:200]}", flush=True)
                        elif isinstance(v, str) and k.lower() in ("img_file", "img_url"):
                            print(f"[{repo}] {k} sample: {v[:120]!r}", flush=True)
                    printed_columns = True
                try:
                    img = _find_image(row, repo, file_index)
                    instruction = _find_instruction(row)
                    box = _find_bbox(row)
                except Exception as exc:  # one bad row must never kill the run
                    print(f"[{repo}] row parse error: {exc}", flush=True)
                    skipped += 1
                    continue
                if img is None or not instruction or box is None:
                    skipped += 1
                    continue
                width, height = img.size
                xyxy = _to_xyxy_px(box, width, height)
                if xyxy is None:
                    skipped += 1
                    continue
                cx = (xyxy[0] + xyxy[2]) / 2 / width
                cy = (xyxy[1] + xyxy[3]) / 2 / height
                record = {
                    "messages": [
                        {"role": "user",
                         "content": f"<image>Click on the {instruction}. Answer with the click point."},
                        {"role": "assistant", "content": f"{cx:.3f},{cy:.3f}"},
                    ],
                    "images": [_save_image(img, source, written, sft_dir, max_pixels=max_pixels)],
                }
                out.write(json.dumps(record, ensure_ascii=False) + "\n")
                written += 1
                run_written += 1
                if run_written % 200 == 0:  # commit so a timeout cannot lose rows again
                    out.flush()
                    sft_data.commit()
                    print(
                        f"[{repo}] progress: {run_written} rows this run, "
                        f"elapsed {time.time() - started:.0f}s",
                        flush=True,
                    )
            counts[repo] = written
            print(f"[{repo}] wrote {written} rows (cap {limit}, seen {seen}, skipped {skipped})", flush=True)
            if stopped_for_budget:
                break
    sft_data.commit()
    print(f"total: {sum(counts.values())} rows -> {out_path}", flush=True)
    print(json.dumps(counts, indent=2), flush=True)
    if stopped_for_budget:  # manifest first, budget summary second: never silently partial
        not_reached = [repo for repo, _ in SOURCES if repo not in counts]
        print(
            f"[budget] stopped after {time.time() - started:.0f}s of {budget_s:.0f}s "
            f"(budget {budget_min} min); wrote {run_written} rows this run; "
            f"at cap: {', '.join(skipped_sources) or 'none'}; "
            f"not reached: {', '.join(not_reached) or 'none'}; rerun appends",
            flush=True,
        )
    return counts


@app.function(
    image=image,
    timeout=1800,  # pure CPU JSONL rewrite of a few hundred MB at most
    volumes={"/data": sft_data},
)
def build_matched_dataset(sft_dir: str = SFT_DIR,
                          out_name: str = "train-matched.jsonl") -> dict:
    """Rewrite ``{sft_dir}/train.jsonl`` into the eval-matched prompt JSONL.

    Pure transform lives in ``savvy.sft_rows`` (stdlib, unit-tested locally).
    The output is written to a temp file then atomically replaces the target;
    the input train.jsonl is left untouched.  Already-matched rows pass through
    unchanged, so rerunning is idempotent.  Returns/prints counts:
    rows, converted, skipped, already_matched.
    """
    from savvy.sft_rows import write_matched_jsonl

    if "/" in out_name or "\\" in out_name or ".." in out_name or not out_name:
        raise ValueError(f"invalid out_name {out_name!r}")
    src = f"{sft_dir}/train.jsonl"
    dst = f"{sft_dir}/{out_name}"
    counts = write_matched_jsonl(src, dst)
    sft_data.commit()
    print(f"[matched] {src} -> {dst}", flush=True)
    print(json.dumps(counts, indent=2), flush=True)
    return counts


def _resolve_out_dir(run_name: str) -> str:
    """Explicit run subdirectory under OUT_DIR, or OUT_DIR itself when empty."""
    name = run_name.strip()
    if not name:
        return OUT_DIR
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.")
    if ".." in name or name.startswith(".") or any(ch not in allowed for ch in name):
        raise ValueError(f"invalid run_name {run_name!r}")
    return f"{OUT_DIR}/{name}"


@app.function(
    image=image,
    gpu="L40S",
    timeout=43200,  # 12h cap: estimate is 6-12 GPU-h; a 2h cap would have killed a real run
    volumes={"/root/.cache/huggingface": hf_cache, "/data": sft_data, "/models": models},
)
def train_grounder(sft_dir: str = SFT_DIR, run_name: str = "", epochs: int = 2,
                   dataset_file: str = "train.jsonl", max_length: int = 2048,
                   processor_max_pixels: int = 0) -> None:
    """Run ms-swift LoRA SFT on ``{sft_dir}/{dataset_file}``.

    ``dataset_file`` selects train.jsonl (legacy prompt) or
    train-matched.jsonl (eval-matched prompt).  ``max_length`` is the sequence
    budget.  ``processor_max_pixels`` > 0 emits ms-swift's documented
    ``--max_pixels`` argument (v4.6.2: TemplateArguments.max_pixels in
    swift/arguments/base_args/template_args.py -> template rescale_image);
    0 omits the flag, keeping the historical command identical.
    """
    out_dir = _resolve_out_dir(run_name)
    if not dataset_file or "/" in dataset_file or "\\" in dataset_file or ".." in dataset_file:
        raise ValueError(f"invalid dataset_file {dataset_file!r}")
    dataset = f"{sft_dir}/{dataset_file}"
    if not os.path.exists(dataset) or os.path.getsize(dataset) == 0:
        raise RuntimeError(
            f"{dataset} is missing or empty - run `modal run modal/train_grounder.py "
            "--prepare-only` (and `--build-matched-only` for train-matched.jsonl) first"
        )
    if epochs < 1:
        raise ValueError(f"epochs must be >= 1, got {epochs}")
    if max_length < 1:
        raise ValueError(f"max_length must be >= 1, got {max_length}")
    if processor_max_pixels < 0:
        raise ValueError(f"processor_max_pixels must be >= 0, got {processor_max_pixels}")
    cmd = [
        "swift", "sft",
        "--model", MODEL,
        # Pull from HF instead of ModelScope: from Modal's US region the HF CDN is
        # far faster and more reliable than ModelScope (two runs lost to its
        # ConnectionErrors). The HF cache is on a persistent volume.
        "--use_hf", "true",
        "--tuner_type", "lora",
        "--lora_rank", "16",
        "--lora_alpha", "32",
        "--learning_rate", "1e-4",
        "--num_train_epochs", str(epochs),
        "--per_device_train_batch_size", "1",
        "--gradient_accumulation_steps", "16",
        "--max_length", str(max_length),
        "--dataset", dataset,
        "--output_dir", out_dir,
        # Keep only the 2 most recent checkpoints (volume space + resumability).
        "--save_strategy", "steps",
        "--save_steps", "1000",
        "--save_total_limit", "2",
    ]
    if processor_max_pixels > 0:
        # Documented ms-swift v4 flag: TemplateArguments.max_pixels
        # (swift/arguments/base_args/template_args.py).  For Qwen3-VL the
        # template rescales each image to <= max_pixels and encodes with
        # do_resize=False, so 4 MP JPEGs are actually seen as 4 MP.
        cmd += ["--max_pixels", str(processor_max_pixels)]
        print(
            f"[train] swift --max_pixels {processor_max_pixels} "
            "(ms-swift TemplateArguments.max_pixels)",
            flush=True,
        )
        # Qwen3-VL: patch 16 x merge 2 => one visual token per 32x32 = 1024 px.
        est_visual_tokens = (processor_max_pixels + 1023) // 1024
        if est_visual_tokens + 256 > max_length:
            print(
                f"[train] WARNING: {processor_max_pixels} px is ~{est_visual_tokens} "
                f"visual tokens + prompt; --max-length {max_length} may truncate/drop "
                f"rows. Consider --max-length {est_visual_tokens + 512} or higher.",
                flush=True,
            )
    print("$ " + " ".join(cmd), flush=True)
    started = time.time()
    # ms-swift 4.x renamed --train_type to --tuner_type; v5's `swift sft` accepts
    # almost no flags (probe: only --tuner_backend), so pin the v4 CLI explicitly.
    rc = subprocess.run(cmd, env={**os.environ, "USE_SWIFT_V5": "0"}).returncode
    print(f"swift sft exited {rc} after {time.time() - started:.0f}s", flush=True)
    models.commit()
    for root, _dirs, files in os.walk(out_dir):
        depth = root[len(out_dir):].count(os.sep)
        if depth > 2:
            continue
        print("  " * depth + (os.path.basename(root) or out_dir) + "/", flush=True)
        for name in sorted(files)[:20]:
            print("  " * (depth + 1) + name, flush=True)
    if rc != 0:
        raise RuntimeError(f"swift sft failed with exit code {rc}")
    print(f"run_dir: {out_dir}", flush=True)


@app.function(image=image, timeout=600)
def probe_swift() -> None:
    """Print the installed ms-swift CLI options that changed across majors."""
    import subprocess

    for argv in (["swift", "sft", "--help"],):
        out = subprocess.run(argv, capture_output=True, text=True)
        text = out.stdout + out.stderr
        print(f"$ {' '.join(argv)} -> exit {out.returncode}", flush=True)
        print(text, flush=True)


@app.local_entrypoint()
def main(
    prepare_only: bool = False,
    train: bool = False,
    probe: bool = False,
    max_per_source: int = 20000,
    budget_min: int = 0,
    sft_dir: str = SFT_DIR,
    run_name: str = "",
    epochs: int = 2,
    max_pixels: int = MAX_PIXELS,
    build_matched_only: bool = False,
    dataset_file: str = "train.jsonl",
    max_length: int = 2048,
    processor_max_pixels: int = 0,
) -> None:
    if probe:
        probe_swift.remote()
        return
    if build_matched_only:
        print(json.dumps(build_matched_dataset.remote(sft_dir), indent=2))
        return
    if prepare_only:
        print(json.dumps(
            prepare_dataset.remote(max_per_source, budget_min, sft_dir, max_pixels),
            indent=2,
        ))
        return
    if train:
        train_grounder.remote(
            sft_dir, run_name, epochs, dataset_file, max_length, processor_max_pixels
        )
        return
    print("Savvy Recipe A - grounder LoRA SFT (no GPU spend by default)")
    print(f"  model    : {MODEL}")
    print("  data mix : " + " + ".join(f"{repo.split('/')[-1]} {cap}" for repo, cap in SOURCES))
    print(f"  data dir : {sft_dir} (prepare max_pixels={max_pixels})")
    print(f"  dataset  : {sft_dir}/{dataset_file} (swift --max_length {max_length})")
    if processor_max_pixels > 0:
        print(f"  processor: swift --max_pixels {processor_max_pixels} (ms-swift TemplateArguments.max_pixels)")
    else:
        print("  processor: swift default max_pixels (flag omitted)")
    print(f"  output   : {_resolve_out_dir(run_name)} on L40S, {epochs} epochs, LoRA r=16 a=32 lr=1e-4")
    print("  estimate : 6-12 GPU-h ~= $12-24 at $1.991/h")
    print("  next     : `modal run modal/train_grounder.py --prepare-only` then `--train`")
