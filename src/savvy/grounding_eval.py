"""Offline, deterministic ScreenSpot-style grounding evaluation harness.

Scores labelled {instruction, image_size, bbox} rows by parsing candidate click
points from each model reply (JSON {"x": .., "y": ..} objects first, then
number pairs, matching scripts/rescore_screenspot.py). Strict hit = first
candidate inside the bbox; lenient hit = any candidate inside. Stdlib only.

The default 0.55 threshold is a local yardstick, not a claim that Savvy meets
the ScreenSpot-Pro criterion on real data.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from pathlib import Path

DEFAULT_THRESHOLD = 0.55
GATE_NOTE = ("The threshold is a local evaluation yardstick only; it is not a claim "
             "that Savvy meets the ScreenSpot-Pro criterion on real data.")
_BOX_MODES = ("xyxy", "xywh")
_METRICS = ("strict", "lenient")
_COORD_AUTO = "auto"
_COORD_01 = ("0-1", "normalized", "norm")
_COORD_1000 = ("0-1000", "1000", "thousand")
_COORD_PIXEL = ("pixel", "px")
COORD_SPACES = (_COORD_AUTO,) + _COORD_01 + _COORD_1000 + _COORD_PIXEL
_RESPONSE_KEYS = ("response", "raw", "output", "model_output", "prediction")
_INSTRUCTION_KEYS = ("instruction", "text", "prompt", "desc", "question")
_BBOX_KEYS = ("bbox", "bbox_abs", "bbox_xyxy", "position", "box")
_PLATFORM_KEYS = ("platform", "app", "group")
_NUM_RE = re.compile(r"-?\d+\.?\d*")


class EvalError(ValueError):
    """Raised on invalid evaluation input or arguments (fail closed)."""


def _nums(value) -> list[float]:
    return [float(n) for n in _NUM_RE.findall(str(value))]


def parse_candidates(raw: str) -> list[tuple[float, float]]:
    """All plausible (x, y) pairs in a reply: JSON objects first, number pairs after."""
    pts: list[tuple[float, float]] = []
    for match in re.finditer(r"\{[^{}]*\}", raw or ""):
        try:
            obj = json.loads(match.group(0))
        except Exception:
            continue
        if not isinstance(obj, dict):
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


def normalise_point(point, width: float, height: float, raw: str = "",
                    coord_space: str = _COORD_AUTO):
    """Convert one candidate to pixel space; None when out of range.

    Auto follows scripts/rescore_screenspot.py: [0, 1] pairs are normalised
    0-1, [0, 1000] pairs exceeding the image size are 0-1000, else pixels.
    UI-TARS box_start/start_box replies are read as 0-1000.
    """
    x, y = float(point[0]), float(point[1])
    if coord_space in _COORD_01:
        return (x * width, y * height) if 0 <= x <= 1 and 0 <= y <= 1 else None
    if coord_space in _COORD_1000:
        return (x / 1000 * width, y / 1000 * height) if 0 <= x <= 1000 and 0 <= y <= 1000 else None
    if coord_space in _COORD_PIXEL:
        return (x, y) if x >= 0 and y >= 0 else None
    if coord_space != _COORD_AUTO:
        raise ValueError(f"unknown coord_space {coord_space!r}")
    if "box_start" in raw or "start_box" in raw:
        return (x / 1000 * width, y / 1000 * height) if 0 <= x <= 1000 and 0 <= y <= 1000 else None
    if 0 <= x <= 1 and 0 <= y <= 1:
        return x * width, y * height
    if 0 <= x <= 1000 and 0 <= y <= 1000 and (x > width or y > height):
        return x / 1000 * width, y / 1000 * height
    return x, y


def point_in_bbox(point, bbox, mode: str = "xyxy",
                  width: float = 0, height: float = 0) -> bool:
    """True when the point lies inside bbox (inclusive edges)."""
    if not bbox:
        return False
    px, py = point
    x, y, a, b = bbox[:4]
    if width and height and max(abs(x), abs(y), abs(a), abs(b)) <= 1.0:
        x, a = x * width, a * width
        y, b = y * height, b * height
    if mode == "xywh":
        return x <= px <= x + a and y <= py <= y + b
    if mode == "xyxy":
        return x <= px <= a and y <= py <= b
    raise ValueError(f"bbox mode must be one of {_BOX_MODES}, got {mode!r}")


def _is_number(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(float(value)))


def _first_key(row: dict, keys) -> tuple[str | None, object]:
    for key in keys:
        if key in row and row[key] is not None:
            return key, row[key]
    return None, None


def _image_size(row: dict) -> tuple[float, float]:
    _, value = _first_key(row, ("image_size", "image_size_wh", "size"))
    if value is None and "width" in row and "height" in row:
        value = [row["width"], row["height"]]
    if isinstance(value, dict):
        w, h = value.get("width"), value.get("height")
        if not (_is_number(w) and _is_number(h)):
            raise EvalError("image_size needs numeric width and height")
        width, height = float(w), float(h)
    elif isinstance(value, (list, tuple)) and len(value) == 2 and all(_is_number(v) for v in value):
        width, height = float(value[0]), float(value[1])
    else:
        raise EvalError("missing or invalid image_size (expected [width, height])")
    if width <= 0 or height <= 0:
        raise EvalError("image_size dimensions must be positive")
    return width, height


def _bbox(row: dict, width: float, height: float, box_mode: str) -> list[float]:
    _, value = _first_key(row, _BBOX_KEYS)
    if not isinstance(value, (list, tuple)) or len(value) != 4 or not all(_is_number(v) for v in value):
        raise EvalError("missing or invalid bbox (expected four finite numbers)")
    x, y, a, b = (float(v) for v in value)
    if max(abs(x), abs(y), abs(a), abs(b)) <= 1.0:
        x1, y1, x2, y2 = x * width, y * height, a * width, b * height
    else:
        x1, y1, x2, y2 = x, y, a, b
    if box_mode == "xywh":
        if x2 <= 0 or y2 <= 0:
            raise EvalError("xywh bbox width/height must be positive")
    elif x2 <= x1 or y2 <= y1:
        raise EvalError("xyxy bbox must have x2 > x1 and y2 > y1")
    return [x, y, a, b]


def validate_row(row, *, box_mode: str = "xyxy", index: int = 0) -> dict:
    """Normalise one labelled row or raise EvalError naming the problem."""
    if not isinstance(row, dict):
        raise EvalError("row is not a JSON object")
    if box_mode not in _BOX_MODES:
        raise EvalError(f"box_mode must be one of {_BOX_MODES}")
    _, instruction = _first_key(row, _INSTRUCTION_KEYS)
    if not isinstance(instruction, str) or not instruction.strip():
        raise EvalError("missing or invalid instruction")
    width, height = _image_size(row)
    bbox = _bbox(row, width, height, box_mode)
    _, response = _first_key(row, _RESPONSE_KEYS)
    if not isinstance(response, str):
        raise EvalError("missing or invalid response (expected model output text)")
    _, platform = _first_key(row, _PLATFORM_KEYS)
    if platform is None:
        platform = "unknown"
    if not isinstance(platform, str) or not platform.strip():
        raise EvalError("platform must be a non-empty string")
    coord_space = row.get("coord_space", _COORD_AUTO)
    if coord_space not in COORD_SPACES:
        raise EvalError(f"unknown coord_space {coord_space!r}")
    return {"index": index, "instruction": instruction, "width": width,
            "height": height, "bbox": bbox, "response": response,
            "platform": platform, "coord_space": coord_space}


def parse_dataset(rows, *, box_mode: str = "xyxy") -> tuple[list[dict], list[dict]]:
    """Split raw rows into validated rows and skipped-row diagnostics."""
    if not isinstance(rows, list):
        raise EvalError("dataset must be a list of row objects")
    valid, skipped = [], []
    for index, row in enumerate(rows):
        try:
            valid.append(validate_row(row, box_mode=box_mode, index=index))
        except EvalError as exc:
            skipped.append({"index": index, "reason": str(exc)})
    return valid, skipped


def _row_hit(valid: dict, box_mode: str, default_coord_space: str) -> dict:
    coord_space = valid["coord_space"]
    if coord_space == _COORD_AUTO:
        coord_space = default_coord_space
    points = []
    for point in parse_candidates(valid["response"]):
        px = normalise_point(point, valid["width"], valid["height"],
                             raw=valid["response"], coord_space=coord_space)
        if px is not None:
            points.append(px)
    strict_hit = bool(points) and point_in_bbox(
        points[0], valid["bbox"], box_mode, valid["width"], valid["height"])
    lenient_hit = any(point_in_bbox(p, valid["bbox"], box_mode,
                                    valid["width"], valid["height"]) for p in points)
    return {"index": valid["index"], "instruction": valid["instruction"],
            "platform": valid["platform"],
            "image_size": [valid["width"], valid["height"]], "bbox": valid["bbox"],
            "candidates": [[round(x, 4), round(y, 4)] for x, y in points],
            "candidate_count": len(points), "parse_failed": not points,
            "strict_hit": strict_hit, "lenient_hit": lenient_hit}


def score_row(row, *, box_mode: str = "xyxy", coord_space: str = _COORD_AUTO) -> dict:
    """Validate and score one raw dataset row; returns its hit record."""
    return _row_hit(validate_row(row, box_mode=box_mode, index=0), box_mode, coord_space)


def evaluate_rows(rows, *, threshold: float = DEFAULT_THRESHOLD,
                  box_mode: str = "xyxy", metric: str = "strict",
                  coord_space: str = _COORD_AUTO, include_rows: bool = False,
                  fail_on_skipped: bool = False, source: str | None = None,
                  input_sha256: str | None = None) -> dict:
    """Score rows and apply the strict/lenient threshold gate."""
    if not (_is_number(threshold) and 0.0 <= float(threshold) <= 1.0):
        raise EvalError("threshold must be a number between 0 and 1")
    if metric not in _METRICS:
        raise EvalError(f"metric must be one of {_METRICS}")
    if box_mode not in _BOX_MODES:
        raise EvalError(f"box_mode must be one of {_BOX_MODES}")
    if coord_space not in COORD_SPACES:
        raise EvalError(f"unknown coord_space {coord_space!r}")
    valid, skipped = parse_dataset(rows, box_mode=box_mode)
    if not valid:
        raise EvalError("no valid rows to score")
    results = [_row_hit(row, box_mode, coord_space) for row in valid]
    n = len(results)
    strict_hits = sum(int(r["strict_hit"]) for r in results)
    lenient_hits = sum(int(r["lenient_hit"]) for r in results)
    platforms: dict[str, dict] = {}
    for record in results:
        bucket = platforms.setdefault(record["platform"],
                                      {"rows": 0, "strict_hits": 0, "lenient_hits": 0})
        bucket["rows"] += 1
        bucket["strict_hits"] += int(record["strict_hit"])
        bucket["lenient_hits"] += int(record["lenient_hit"])
    per_platform = {
        name: {"rows": b["rows"], "strict_hits": b["strict_hits"],
               "lenient_hits": b["lenient_hits"],
               "strict_accuracy": round(b["strict_hits"] / b["rows"], 4),
               "lenient_accuracy": round(b["lenient_hits"] / b["rows"], 4)}
        for name, b in sorted(platforms.items())
    }
    strict_accuracy = round(strict_hits / n, 4)
    lenient_accuracy = round(lenient_hits / n, 4)
    value = strict_accuracy if metric == "strict" else lenient_accuracy
    if fail_on_skipped and skipped:
        reason = "skipped_rows"
    elif value < float(threshold):
        reason = "below_threshold"
    else:
        reason = "ok"
    result = {
        "kind": "savvy.grounding_eval.v1", "rows": n, "skipped_rows": len(skipped),
        "skipped": skipped,
        "parse_failures": sum(int(r["parse_failed"]) for r in results),
        "strict_hits": strict_hits, "lenient_hits": lenient_hits,
        "strict_accuracy": strict_accuracy, "lenient_accuracy": lenient_accuracy,
        "by_platform": per_platform, "box_mode": box_mode, "coord_space": coord_space,
        "gate": {"metric": metric, "threshold": float(threshold), "value": value,
                 "passed": reason == "ok", "reason": reason, "note": GATE_NOTE},
        "gate_note": GATE_NOTE,
    }
    if fail_on_skipped:
        result["fail_on_skipped"] = True
    if source:
        result["source"] = source
    if input_sha256:
        result["input_sha256"] = input_sha256
    if include_rows:
        result["results"] = results
    return result


def _read_rows(path: Path) -> tuple[list, str]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise EvalError(f"cannot read {path}: {exc}") from exc
    digest = hashlib.sha256(raw).hexdigest()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EvalError(f"{path}: not valid UTF-8") from exc
    if path.suffix.lower() == ".jsonl":
        rows = []
        for line_no, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise EvalError(f"{path}: line {line_no}: invalid JSON: {exc}") from exc
        return rows, digest
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise EvalError(f"{path}: invalid JSON: {exc}") from exc
    if isinstance(data, list):
        return data, digest
    if isinstance(data, dict):
        for key in ("rows", "data", "annotations", "images"):
            if isinstance(data.get(key), list):
                return data[key], digest
    raise EvalError(f"{path}: expected a JSON list or an object with rows/data/annotations")


def evaluate_file(path, **kwargs) -> dict:
    """Score a saved dataset JSON/JSONL file (see docs/grounding-eval.md)."""
    rows, digest = _read_rows(Path(path))
    kwargs.setdefault("source", "dataset")
    return evaluate_rows(rows, input_sha256=digest, **kwargs)


def evaluate_screenspot_pro(path, **kwargs) -> dict:
    """Score a saved ScreenSpot-Pro-schema JSON/JSONL file using its key aliases."""
    rows, digest = _read_rows(Path(path))
    kwargs.setdefault("source", "screenspot-pro")
    return evaluate_rows(rows, input_sha256=digest, **kwargs)


def _format_platforms(by_platform: dict) -> str:
    parts = [f"{name} strict {p['strict_hits']}/{p['rows']} "
             f"lenient {p['lenient_hits']}/{p['rows']}"
             for name, p in sorted(by_platform.items())]
    return "; ".join(parts) if parts else "none"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="savvy grounding-eval",
        description="Offline deterministic grounding score with a threshold gate "
                    f"(default {DEFAULT_THRESHOLD}; the gate is a yardstick, not a "
                    "real-data ScreenSpot-Pro claim).")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--dataset", help="labelled JSON/JSONL dataset file")
    group.add_argument("--screenspot-pro", dest="screenspot_pro",
                       help="saved ScreenSpot-Pro-schema JSON/JSONL file")
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD,
                        help=f"pass threshold 0-1 (default {DEFAULT_THRESHOLD})")
    parser.add_argument("--metric", choices=_METRICS, default="strict")
    parser.add_argument("--bbox-mode", choices=_BOX_MODES, default="xyxy")
    parser.add_argument("--coord-space", choices=COORD_SPACES, default=_COORD_AUTO)
    parser.add_argument("--dry-run", action="store_true",
                        help="validate the input and print the plan without scoring")
    parser.add_argument("--json", action="store_true", help="print JSON")
    parser.add_argument("--rows", action="store_true",
                        help="include per-row hit records in JSON output")
    parser.add_argument("--fail-on-skipped", action="store_true",
                        help="fail the gate when any row is invalid and skipped")
    args = parser.parse_args(argv)
    path = Path(args.dataset or args.screenspot_pro)
    source = "screenspot-pro" if args.screenspot_pro else "dataset"
    if not (_is_number(args.threshold) and 0.0 <= args.threshold <= 1.0):
        print("grounding-eval: threshold must be a number between 0 and 1", file=sys.stderr)
        return 2
    try:
        raw_rows, digest = _read_rows(path)
        valid, skipped = parse_dataset(raw_rows, box_mode=args.bbox_mode)
    except EvalError as exc:
        print(f"grounding-eval: {exc}", file=sys.stderr)
        return 2
    if not valid:
        print("grounding-eval: no valid rows in input (fail closed)", file=sys.stderr)
        return 2
    if args.dry_run:
        plan = {"dry_run": True, "source": source, "input": str(path),
                "input_sha256": digest, "rows": len(valid), "skipped_rows": len(skipped),
                "threshold": args.threshold, "metric": args.metric,
                "box_mode": args.bbox_mode, "coord_space": args.coord_space,
                "gate_note": GATE_NOTE}
        if args.json:
            print(json.dumps(plan, indent=2, sort_keys=True))
        else:
            print(f"grounding-eval dry run: {len(valid)} valid rows, {len(skipped)} skipped; "
                  f"gate {args.metric} >= {args.threshold:.4f}; no score computed")
            print(f"note: {GATE_NOTE}")
        return 0
    try:
        result = evaluate_rows(
            raw_rows, threshold=args.threshold, box_mode=args.bbox_mode,
            metric=args.metric, coord_space=args.coord_space,
            include_rows=args.rows, fail_on_skipped=args.fail_on_skipped,
            source=source, input_sha256=digest)
    except EvalError as exc:
        print(f"grounding-eval: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        gate = result["gate"]
        verdict = "PASS" if gate["passed"] else "FAIL"
        print(f"grounding-eval: {result['rows']} rows ({result['skipped_rows']} skipped), "
              f"strict {result['strict_accuracy']:.4f}, lenient "
              f"{result['lenient_accuracy']:.4f}; gate {gate['metric']} >= "
              f"{gate['threshold']:.4f}: {verdict} ({gate['reason']})")
        print(f"platforms: {_format_platforms(result['by_platform'])}")
        print(f"note: {result['gate_note']}")
    return 0 if result["gate"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
