#!/usr/bin/env python3
"""Compare bevaya/ScreenSpot (test, n=1,272) with OS-Copilot/ScreenSpot-v2 (test, n=1,272).

Both splits are fetched from Hugging Face at pinned revisions:
  - bevaya/ScreenSpot @ 0be08781e2e188582f6131625ae1598d443b4d5d
      * rows read through the HF datasets-server /rows API (test split, 3 parquet shards)
      * instruction, file_name, data_type, data_source, bbox (normalized xyxy, 0..1), image
  - OS-Copilot/ScreenSpot-v2 @ 5efbb1f1b5463a575f2eb7bc30fe29e49c15f93c
      * screenspot_desktop_v2.json + screenspot_mobile_v2.json + screenspot_web_v2.json
      * img_filename, instruction, data_type, data_source, bbox (pixels, xywh)

Comparison canonical form:
  key = (normalize_instruction(instruction), round4(normalized xyxy [x1, y1, x2, y2]))
  - bevaya bbox is already normalized xyxy 0..1
  - ScreenSpot-v2 bbox is pixel xywh; converted with image width/height to normalized xyxy

Image dimensions:
  - bevaya images: first bytes of the HF datasets-server image URL (HTTP Range)
  - ScreenSpot-v2 images: partial reads of screenspotv2_image.zip via HTTP Range + zip
    central directory, inflating only the first compressed chunk needed for the header.
  All fetched dimensions / rows are cached in --cache-dir so re-runs are offline-ish/fast.

No third-party dependencies (stdlib only). Prints a JSON summary to stdout.
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import hashlib
import json
import os
import re
import struct
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.request
import zipfile
import zlib

BEVAYA_REPO = "bevaya/ScreenSpot"
BEVAYA_REV = "0be08781e2e188582f6131625ae1598d443b4d5d"
V2_REPO = "OS-Copilot/ScreenSpot-v2"
V2_REV = "5efbb1f1b5463a575f2eb7bc30fe29e49c15f93c"
V2_JSON_FILES = (
    "screenspot_desktop_v2.json",
    "screenspot_mobile_v2.json",
    "screenspot_web_v2.json",
)
V2_ZIP = "screenspotv2_image.zip"
BEVAYA_EXPECTED_N = 1272
V2_EXPECTED_N = 1272
ROUND_DECIMALS = 4
MAX_SAMPLE_DIFFS = 5


# --------------------------------------------------------------------------- #
# Pure functions (unit-tested in tests/test_check_screenspot_split.py)
# --------------------------------------------------------------------------- #
def normalize_instruction(text: str) -> str:
    """NFKC-normalize, collapse runs of whitespace, strip leading/trailing space."""
    text = unicodedata.normalize("NFKC", str(text))
    return re.sub(r"\s+", " ", text).strip()


def normalize_bevaya_bbox(bbox) -> tuple[float, float, float, float]:
    """bevaya/ScreenSpot bbox is normalized xyxy (x1, y1, x2, y2) in 0..1."""
    if len(bbox) != 4:
        raise ValueError(f"expected 4 bbox values, got {bbox!r}")
    x1, y1, x2, y2 = (float(v) for v in bbox)
    return (x1, y1, x2, y2)


def normalize_v2_bbox(bbox, width: float, height: float) -> tuple[float, float, float, float]:
    """ScreenSpot-v2 bbox is pixel xywh -> normalized xyxy in 0..1."""
    if len(bbox) != 4:
        raise ValueError(f"expected 4 bbox values, got {bbox!r}")
    if width <= 0 or height <= 0:
        raise ValueError(f"invalid image size {width}x{height}")
    x, y, w, h = (float(v) for v in bbox)
    return (x / width, y / height, (x + w) / width, (y + h) / height)


def round_bbox(bbox, decimals: int = ROUND_DECIMALS) -> tuple[float, ...]:
    return tuple(round(float(v), decimals) for v in bbox)


def canonical_key(instruction: str, bbox_xyxy_norm) -> tuple[str, tuple[float, ...]]:
    """Comparison key: normalized instruction text + rounded normalized xyxy bbox."""
    return (normalize_instruction(instruction), round_bbox(bbox_xyxy_norm))


def hash_key(key, decimals: int = ROUND_DECIMALS) -> str:
    """Stable sha256 hex digest of a canonical key (used for ordered comparison)."""
    payload = json.dumps(key, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def bbox_iou(a, b) -> float:
    """IoU of two xyxy boxes."""
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    aa = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    ab = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    union = aa + ab - inter
    return inter / union if union > 0 else 0.0


def compare_key_lists(bevaya_keys, v2_keys, bevaya_raw=None, v2_raw=None,
                      max_diffs: int = MAX_SAMPLE_DIFFS) -> dict:
    """Multiset + ordered comparison of canonical keys (lists aligned by split order)."""
    nb, nv = len(bevaya_keys), len(v2_keys)
    cb = collections.Counter(bevaya_keys)
    cv = collections.Counter(v2_keys)
    inter = cb & cv
    matched = sum(inter.values())
    unmatched_bevaya = nb - matched
    unmatched_v2 = nv - matched
    bh = [hash_key(k) for k in bevaya_keys]
    vh = [hash_key(k) for k in v2_keys]
    ordered_same = sum(1 for a, b in zip(bh, vh) if a == b)
    ordered_identical = nb == nv and bh == vh
    set_b, set_v = set(bh), set(vh)
    ordered_set_identical = (len(set_b) == len(set_v)) and all(
        a == b for a, b in zip(dict.fromkeys(bh), dict.fromkeys(vh))
    )

    # First mismatches by position (aligned order)
    position_diffs = []
    for i in range(max(nb, nv)):
        if i >= nb or i >= nv or bh[i] != vh[i]:
            d = {"index": i}
            if bevaya_raw and i < nb:
                d["bevaya"] = bevaya_raw[i]
            if v2_raw and i < nv:
                d["screenspot_v2"] = v2_raw[i]
            position_diffs.append(d)
            if len(position_diffs) >= max_diffs:
                break

    # Unmatched canonical keys (bevaya-side first)
    unmatched_bevaya_samples = []
    extra = cb - cv
    for key, count in extra.items():
        if bevaya_raw:
            row = next((r for r in bevaya_raw if r["key"] == list(key[1]) and
                        normalize_instruction(r["instruction"]) == key[0]), None)
            unmatched_bevaya_samples.append({"count": count, "key": key, "row": row})
        else:
            unmatched_bevaya_samples.append({"count": count, "key": key})
        if len(unmatched_bevaya_samples) >= max_diffs:
            break
    unmatched_v2_samples = []
    extra_v = cv - cb
    for key, count in extra_v.items():
        if v2_raw:
            row = next((r for r in v2_raw if r["key"] == list(key[1]) and
                        normalize_instruction(r["instruction"]) == key[0]), None)
            unmatched_v2_samples.append({"count": count, "key": key, "row": row})
        else:
            unmatched_v2_samples.append({"count": count, "key": key})
        if len(unmatched_v2_samples) >= max_diffs:
            break

    return {
        "n_bevaya": nb,
        "n_screenspot_v2": nv,
        "multiset_exact_matched": matched,
        "unmatched_bevaya": unmatched_bevaya,
        "unmatched_screenspot_v2": unmatched_v2,
        "bevaya_only_fraction": round(unmatched_bevaya / nb, 6) if nb else None,
        "v2_only_fraction": round(unmatched_v2 / nv, 6) if nv else None,
        "ordered_exact_match_count": ordered_same,
        "ordered_identical": ordered_identical,
        "ordered_set_identical": ordered_set_identical,
        "unique_keys_bevaya": len(cb),
        "unique_keys_screenspot_v2": len(cv),
        "unique_keys_common": sum(1 for k in set_b & set_v),
        "first_position_diffs": position_diffs,
        "first_unmatched_bevaya": unmatched_bevaya_samples,
        "first_unmatched_screenspot_v2": unmatched_v2_samples,
    }


# --------------------------------------------------------------------------- #
# Image header dimension parsing
# --------------------------------------------------------------------------- #
def parse_image_dimensions(head: bytes):
    """Parse (width, height) from PNG or JPEG header bytes; None if not enough data."""
    if len(head) >= 24 and head[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", head[16:24])
        return int(w), int(h)
    if len(head) >= 2 and head[:2] == b"\xff\xd8":
        i = 2
        while i + 9 <= len(head):
            if head[i] != 0xFF:
                i += 1
                continue
            marker = head[i + 1]
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            if i + 4 > len(head):
                return None
            seg_len = struct.unpack(">H", head[i + 2:i + 4])[0]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                          0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if i + 9 > len(head):
                    return None
                h, w = struct.unpack(">HH", head[i + 5:i + 9])
                return int(w), int(h)
            i += 2 + seg_len
        return None
    return None


def _http_get(url: str, headers: dict | None = None, timeout: int = 60) -> bytes:
    last = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers=headers or {})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"GET failed: {url}: {last}")


def _urlopen_range(url: str, start: int, end: int, timeout: int = 60):
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"Range": f"bytes={start}-{end}"})
            return urllib.request.urlopen(req, timeout=timeout)
        except Exception:  # noqa: BLE001
            if attempt == 3:
                raise
            time.sleep(1.5 * (attempt + 1))


# --------------------------------------------------------------------------- #
# Fetchers (with cache)
# --------------------------------------------------------------------------- #
def fetch_bevaya_rows(cache_dir: str) -> list[dict]:
    path = os.path.join(cache_dir, "bevaya_rows.json")
    if os.path.exists(path):
        rows = json.load(open(path, encoding="utf-8"))
        if len(rows) == BEVAYA_EXPECTED_N:
            return rows
    base = ("https://datasets-server.huggingface.co/rows?dataset=" + BEVAYA_REPO +
            "&config=default&split=test&offset={off}&length={ln}")
    rows = []
    # The datasets-server rejects length=100 near the tail of the 3rd shard
    # ("Scan size limit exceeded"), so fall back to 50-row pages on 422.
    off = 0
    while off < BEVAYA_EXPECTED_N:
        ln = min(100, BEVAYA_EXPECTED_N - off)
        while True:
            try:
                d = json.loads(_http_get(base.format(off=off, ln=ln)))
                break
            except RuntimeError as e:
                if "422" in str(e) and ln > 1:
                    ln = max(1, ln // 2)
                    continue
                raise
        batch = [r["row"] for r in d["rows"]]
        if not batch:
            break
        rows.extend(batch)
        off += len(batch)
    if len(rows) != BEVAYA_EXPECTED_N:
        raise RuntimeError(f"bevaya rows: expected {BEVAYA_EXPECTED_N}, got {len(rows)}")
    os.makedirs(cache_dir, exist_ok=True)
    json.dump(rows, open(path, "w", encoding="utf-8"), ensure_ascii=False)
    return rows


def fetch_v2_rows(cache_dir: str) -> list[dict]:
    rows = []
    os.makedirs(cache_dir, exist_ok=True)
    for fn in V2_JSON_FILES:
        path = os.path.join(cache_dir, fn)
        if not os.path.exists(path):
            url = f"https://huggingface.co/datasets/{V2_REPO}/resolve/{V2_REV}/{fn}"
            raw = _http_get(url)
            open(path, "wb").write(raw)
        rows.extend(json.load(open(path, encoding="utf-8")))
    if len(rows) != V2_EXPECTED_N:
        raise RuntimeError(f"ScreenSpot-v2 rows: expected {V2_EXPECTED_N}, got {len(rows)}")
    return rows


def fetch_url_dims(url: str) -> tuple[int, int] | None:
    """Read first bytes of a (PNG/JPEG) image URL via HTTP Range."""
    try:
        r = _urlopen_range(url, 0, 65535)
        with r:
            head = r.read()
        return parse_image_dimensions(head)
    except Exception:  # noqa: BLE001
        return None


def get_bevaya_dims(rows: list[dict], cache_dir: str) -> dict[str, list[int]]:
    path = os.path.join(cache_dir, "bevaya_dims.json")
    cache = json.load(open(path, encoding="utf-8")) if os.path.exists(path) else {}
    todo = {}
    for r in rows:
        fn = r["file_name"]
        if fn not in cache and fn not in todo:
            todo[fn] = r["image"]["src"]
    if todo:
        def work(item):
            fn, url = item
            return fn, fetch_url_dims(url)
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
            for fn, dims in ex.map(work, todo.items()):
                if dims:
                    cache[fn] = list(dims)
        json.dump(cache, open(path, "w"), indent=0)
    return cache


class _RangeFile:
    """Minimal seekable read-only file object over HTTP Range (for zipfile)."""

    def __init__(self, url: str, size: int):
        self.url = url
        self.size = size
        self.pos = 0

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            self.pos = offset
        elif whence == 1:
            self.pos += offset
        elif whence == 2:
            self.pos = self.size + offset
        return self.pos

    def tell(self) -> int:
        return self.pos

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            end = self.size - 1
        else:
            end = min(self.pos + n, self.size) - 1
        if self.pos > end:
            return b""
        r = _urlopen_range(self.url, self.pos, end)
        with r:
            data = r.read()
        self.pos += len(data)
        return data


def get_v2_zip_index(cache_dir: str) -> dict:
    """Return {filename: {offset, csize, usize, method}} for screenspotv2_image.zip."""
    path = os.path.join(cache_dir, "v2_zip_index.json")
    if os.path.exists(path):
        return json.load(open(path, encoding="utf-8"))
    url = f"https://huggingface.co/datasets/{V2_REPO}/resolve/{V2_REV}/{V2_ZIP}"
    req = urllib.request.Request(url, method="HEAD")
    with urllib.request.urlopen(req, timeout=60) as r:
        size = int(r.headers["Content-Length"])
    rf = _RangeFile(url, size)
    index = {}
    with zipfile.ZipFile(rf) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = os.path.basename(info.filename)
            index[name] = {
                "offset": info.header_offset,
                "csize": info.compress_size,
                "usize": info.file_size,
                "method": info.compress_type,
            }
    os.makedirs(cache_dir, exist_ok=True)
    json.dump(index, open(path, "w"))
    return index


def fetch_zip_entry_dims(url: str, entry: dict) -> tuple[int, int] | None:
    """Inflate only the first chunk of a zip entry and parse PNG/JPEG dimensions."""
    # Read local file header (30 bytes + name/extra) plus first chunk of data.
    start = entry["offset"]
    first = _urlopen_range(url, start, start + 30 + 512 + min(entry["csize"], 131072) - 1)
    with first:
        blob = first.read()
    if blob[:4] != b"PK\x03\x04":
        return None
    fnl, exl = struct.unpack("<HH", blob[26:30])
    data = blob[30 + fnl + exl:]
    if entry["method"] == 0:
        raw = data[:65536]
    elif entry["method"] == 8:
        try:
            d = zlib.decompressobj(-zlib.MAX_WBITS)
            raw = d.decompress(data, 65536)
        except Exception:  # noqa: BLE001
            return None
    else:
        return None
    return parse_image_dimensions(raw)


def get_v2_dims(v2_rows: list[dict], cache_dir: str) -> dict[str, list[int]]:
    path = os.path.join(cache_dir, "v2_dims.json")
    cache = json.load(open(path, encoding="utf-8")) if os.path.exists(path) else {}
    todo = [fn for fn in dict.fromkeys(r["img_filename"] for r in v2_rows) if fn not in cache]
    if todo:
        index = get_v2_zip_index(cache_dir)
        url = f"https://huggingface.co/datasets/{V2_REPO}/resolve/{V2_REV}/{V2_ZIP}"

        def work(fn):
            entry = index.get(fn)
            if not entry:
                return fn, None
            return fn, fetch_zip_entry_dims(url, entry)

        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
            for fn, dims in ex.map(work, todo):
                if dims:
                    cache[fn] = list(dims)
        json.dump(cache, open(path, "w"), indent=0)
    return cache


# --------------------------------------------------------------------------- #
# Main comparison
# --------------------------------------------------------------------------- #
def build_rows(bevaya_raw, v2_raw, bevaya_dims, v2_dims):
    b_rows = []
    for i, r in enumerate(bevaya_raw):
        bbox = normalize_bevaya_bbox(r["bbox"])
        key = canonical_key(r["instruction"], bbox)
        dims = bevaya_dims.get(r["file_name"])
        b_rows.append({
            "index": i,
            "file_name": r["file_name"],
            "instruction": normalize_instruction(r["instruction"]),
            "instruction_raw": r["instruction"],
            "data_type": r.get("data_type"),
            "data_source": r.get("data_source"),
            "bbox_xyxy_norm": list(round_bbox(bbox)),
            "bbox_raw": list(r["bbox"]),
            "image_dims": dims,
            "key": key,
            "hash": hash_key(key),
        })
    v_rows = []
    for i, r in enumerate(v2_raw):
        fn = r["img_filename"]
        dims = v2_dims.get(fn)
        if dims is None:
            raise RuntimeError(f"missing image dimensions for ScreenSpot-v2 {fn}")
        w, h = dims
        bbox = normalize_v2_bbox(r["bbox"], w, h)
        key = canonical_key(r["instruction"], bbox)
        v_rows.append({
            "index": i,
            "file_name": fn,
            "instruction": normalize_instruction(r["instruction"]),
            "instruction_raw": r["instruction"],
            "data_type": r.get("data_type"),
            "data_source": r.get("data_source"),
            "bbox_xyxy_norm": list(round_bbox(bbox)),
            "bbox_raw": list(r["bbox"]),
            "image_dims": dims,
            "key": key,
            "hash": hash_key(key),
        })
    return b_rows, v_rows


def diagnose(b_rows, v_rows):
    """Extra checks beyond the key-hash comparison."""
    bf = [r["file_name"] for r in b_rows]
    vf = [r["file_name"] for r in v_rows]
    bset, vset = set(bf), set(vf)
    common = bset & vset
    b_by_fn = collections.defaultdict(list)
    for r in b_rows:
        b_by_fn[r["file_name"]].append(r)
    v_by_fn = collections.defaultdict(list)
    for r in v_rows:
        v_by_fn[r["file_name"]].append(r)

    dim_agree = dim_mismatch = 0
    for fn in common:
        bd = b_by_fn[fn][0]["image_dims"]
        vd = v_by_fn[fn][0]["image_dims"]
        if bd and vd:
            if bd == vd:
                dim_agree += 1
            else:
                dim_mismatch += 1

    # Match rows within common filenames: compare instruction vs bbox separately.
    fn_instr_match = fn_bbox_match = fn_both_match = 0
    for fn in common:
        for br in b_by_fn[fn]:
            for vr in v_by_fn[fn]:
                im = br["instruction"] == vr["instruction"]
                bm = br["bbox_xyxy_norm"] == vr["bbox_xyxy_norm"]
                if im:
                    fn_instr_match += 1
                if bm:
                    fn_bbox_match += 1
                if im and bm:
                    fn_both_match += 1

    # Bbox IoU for aligned rows by position (first n pairs), and for same key.
    return {
        "filename_unique_bevaya": len(bset),
        "filename_unique_v2": len(vset),
        "filename_common": len(common),
        "filename_only_bevaya": len(bset - vset),
        "filename_only_v2": len(vset - bset),
        "filename_ordered_identical": bf == vf,
        "filename_ordered_same_positions": sum(1 for a, b in zip(bf, vf) if a == b),
        "image_dims_common_agree": dim_agree,
        "image_dims_common_mismatch": dim_mismatch,
        "image_bytes_hashed": False,
        "same_filename_pairs_instruction_equal": fn_instr_match,
        "same_filename_pairs_bbox_equal": fn_bbox_match,
        "same_filename_pairs_both_equal": fn_both_match,
        "common_filenames": sorted(common)[:10],
        "only_bevaya_sample": sorted(bset - vset)[:10],
        "only_v2_sample": sorted(vset - bset)[:10],
    }


def run(cache_dir: str) -> dict:
    bevaya_raw = fetch_bevaya_rows(cache_dir)
    v2_raw = fetch_v2_rows(cache_dir)
    bevaya_dims = get_bevaya_dims(bevaya_raw, cache_dir)
    v2_dims = get_v2_dims(v2_raw, cache_dir)
    b_rows, v_rows = build_rows(bevaya_raw, v2_raw, bevaya_dims, v2_dims)

    cmp_ = compare_key_lists(
        [r["key"] for r in b_rows],
        [r["key"] for r in v_rows],
        bevaya_raw=b_rows,
        v2_raw=v_rows,
    )
    diag = diagnose(b_rows, v_rows)

    matched = cmp_["multiset_exact_matched"]
    n = len(b_rows)
    if matched == n == len(v_rows) and cmp_["ordered_identical"]:
        verdict = "IDENTICAL"
    elif matched == n == len(v_rows):
        verdict = "IDENTICAL UP TO ORDER"
    elif matched == 0:
        verdict = "DIFFERENT"
    else:
        verdict = "PARTIAL OVERLAP"

    summary = {
        "datasets": {
            "bevaya": {
                "repo": BEVAYA_REPO,
                "revision": BEVAYA_REV,
                "source": f"https://huggingface.co/datasets/{BEVAYA_REPO}",
                "config": "default",
                "split": "test",
                "shards": ["data/test-00000-of-00003.parquet",
                           "data/test-00001-of-00003.parquet",
                           "data/test-00002-of-00003.parquet"],
                "bbox_convention": "normalized xyxy (0..1)",
                "n": len(b_rows),
            },
            "screenspot_v2": {
                "repo": V2_REPO,
                "revision": V2_REV,
                "source": f"https://huggingface.co/datasets/{V2_REPO}",
                "files": list(V2_JSON_FILES),
                "split": "test (desktop+mobile+web)",
                "bbox_convention": "pixel xywh, converted using image width/height to normalized xyxy",
                "n": len(v_rows),
            },
        },
        "method": {
            "instruction_normalization": "NFKC + collapse whitespace + strip",
            "bbox_normalization": "convert both to normalized xyxy (0..1), round to 4 decimals",
            "hash": "sha256 of canonical JSON [normalized_instruction, rounded_bbox]",
            "ordered_set": "first-occurrence order of unique keys compared",
        },
        "comparison": cmp_,
        "diagnostics": diag,
        "verdict": verdict,
    }
    return summary


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cache-dir", default=os.environ.get(
        "SPLIT_CHECK_CACHE",
        os.path.join(tempfile.gettempdir(), "screenspot-split-check")))
    ap.add_argument("--output", help="also write JSON summary to this path")
    args = ap.parse_args(argv)
    summary = run(args.cache_dir)
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.output:
        os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
        open(args.output, "w", encoding="utf-8").write(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
