from __future__ import annotations

import hashlib
import json
import random
from collections import defaultdict
from pathlib import Path

import numpy as np
from PIL import Image

DELTA_THRESHOLD = 0.05      # of the changed region, not of the whole frame
MIN_CHANGED_PIXELS = 400    # below this, a change is not reliably visible


def change_stats(a: Path, b: Path, window: int = 64) -> dict:
    """Peak local change, not a whole-frame or bounding-box fraction.

    A button recolour touches 0.24% of a 1280x720 frame but is unmistakable; two
    appended table rows sit far apart, so their bounding box is mostly unchanged.
    Neither a global fraction nor a box fraction describes perceptibility. What
    does: the densest 64x64 window of change, plus an absolute floor.
    """
    ia = np.asarray(Image.open(a).convert("L")).astype(np.int16)
    ib = np.asarray(Image.open(b).convert("L")).astype(np.int16)
    diff = (np.abs(ia - ib) > 8).astype(np.int32)
    count = int(diff.sum())
    if count == 0:
        return {"changed_pixels": 0, "peak_local": 0.0, "global_fraction": 0.0,
                "valid": 0}

    integral = np.pad(diff.cumsum(0).cumsum(1), ((1, 0), (1, 0)), mode="constant")
    h, w = diff.shape
    win = min(window, h, w)
    ys = np.arange(0, h - win + 1, 8)
    xs = np.arange(0, w - win + 1, 8)
    best = 0.0
    for y in ys:
        for x in xs:
            s = (integral[y + win, x + win] - integral[y, x + win]
                 - integral[y + win, x] + integral[y, x])
            frac = s / (win * win)
            if frac > best:
                best = float(frac)
    valid = int(count >= MIN_CHANGED_PIXELS and best >= DELTA_THRESHOLD)
    return {"changed_pixels": count, "peak_local": round(best, 4),
            "global_fraction": round(count / diff.size, 5), "valid": valid}


def _pairs(tasks: list[dict]) -> dict[str, dict]:
    pairs: dict[str, dict] = defaultdict(dict)
    for t in tasks:
        pairs[t["pair_id"]][t["variant"]] = t
    return {k: v for k, v in pairs.items() if "base" in v and "twin" in v}


def sample(dataset: Path, per_property: int = 10, seed: int = 42,
           prior: Path | None = None, overlap: int = 0) -> tuple[dict, dict]:
    tasks = [json.loads(l) for l in (dataset / "tasks.jsonl").read_text().splitlines() if l]
    pairs = _pairs(tasks)
    by_prop: dict[str, list[str]] = defaultdict(list)
    for pid, v in pairs.items():
        by_prop[v["base"]["property"]].append(pid)

    rng = random.Random(seed)
    chosen: list[str] = []
    for prop in sorted(by_prop):
        ids = sorted(by_prop[prop])
        rng.shuffle(ids)
        if len(ids) < per_property:
            raise ValueError(f"{prop} has {len(ids)} pairs, need {per_property}")
        chosen.extend(ids[:per_property])

    forced: list[str] = []
    if overlap:
        if not prior:
            raise ValueError("--overlap needs --prior <payload.json> to overlap with")
        prior_payload = json.loads(Path(prior).read_text())
        prior_ids = [p["pair_id"] for p in prior_payload.get("pairs", [])]
        forced = [pid for pid in prior_ids if pid in pairs][:overlap]
        if len(forced) < overlap:
            raise ValueError(f"prior sample only has {len(forced)} usable pairs")
        chosen = forced + [p for p in chosen if p not in forced][: len(chosen) - len(forced)]

    payload_pairs, key = [], {}
    for pid in chosen:
        v = pairs[pid]
        base, twin = v["base"], v["twin"]

        def _resolve(p: dict) -> Path:
            path = Path(p["image"])
            return path if path.is_absolute() else dataset / path

        stats = change_stats(_resolve(base), _resolve(twin))
        payload_pairs.append({
            "pair_id": pid,
            "property": base["property"],
            "instruction": base["instruction"],
            "ask": base["ask"],
            "base_image": base["image"],
            "twin_image": twin["image"],
            "overlap": pid in forced,
        })
        key[pid] = {
            "property": base["property"],
            "base_truth": base["ground_truth"],
            "twin_truth": twin["ground_truth"],
            "changed_pixels": stats["changed_pixels"],
            "peak_local": stats["peak_local"],
            "oracle_valid": stats["valid"],
            "overlap": pid in forced,
        }

    payload = {
        "schema": "twinsight.audit.payload/1",
        "dataset": dataset.name,
        "seed": seed,
        "per_property": per_property,
        "overlap": len(forced),
        "blinded": True,
        "note": "Ground truth and property-level answers are withheld. Do not open the key "
                "until every sheet is returned.",
        "pairs": payload_pairs,
    }
    keydoc = {"schema": "twinsight.audit.key/1", "dataset": dataset.name,
              "seed": seed, "delta_threshold": DELTA_THRESHOLD, "pairs": key}
    return payload, keydoc


def write(payload: dict, keydoc: dict, out: Path) -> tuple[Path, Path]:
    out.mkdir(parents=True, exist_ok=True)
    a = out / "audit_payload.json"
    b = out / "audit_key.json"
    a.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    b.write_text(json.dumps(keydoc, indent=2), encoding="utf-8")
    return a, b


def checksum(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]
