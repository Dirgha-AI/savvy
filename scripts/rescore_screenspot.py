"""Score retained ScreenSpot-Pro predictions without a GPU or network access.

The input is the row-level artifact produced by ``modal/screenspot_eval.py``.
Per-image dimensions and absolute-pixel xyxy boxes are required (or supplied
explicitly); never fall back to a reference monitor's resolution. Parse misses
stay in the strict first-point denominator. Lenient scoring is opt-in only.

This command scores predictions; it neither runs a model nor publishes a score.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from functools import lru_cache
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Iterable

SCHEMA = "savvy.screenspot-pro-score/v1"
PROTOCOLS = ("generic", "qwen3-native", "savvy-trained")
INTERNAL_CRITERION = 0.55
MAX_INPUT_BYTES = 64 * 1024 * 1024
_TRAINED_NUMBER = r"\d+(?:\.\d+)?"
_TRAINED_POINT = re.compile(r"^\[\s*(" + _TRAINED_NUMBER + r")\s*,\s*(" + _TRAINED_NUMBER + r")\s*\]$")
# Do not "improve" this grammar: it defines the recorded generic comparison.
_LEGACY_NUMBER = r"-?\d+\.?\d*"


class InputError(ValueError):
    """The artifact cannot support an unambiguous grounded-accuracy result."""


def _finite_json_constant(value: str) -> None:
    raise InputError(f"non-finite JSON constant {value!r} is not supported")


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InputError(f"{label} must be a finite JSON number")
    try:
        result = float(value)
    except (ValueError, OverflowError) as exc:
        raise InputError(f"{label} must fit a finite float") from exc
    if not math.isfinite(result):
        raise InputError(f"{label} must be finite")
    return result


def _nums(value: Any) -> list[float]:
    """Keep Modal's historical numeric tokenization, including its quirks."""
    return [float(number) for number in re.findall(_LEGACY_NUMBER, str(value))]


def candidates(raw: str) -> list[tuple[float, float]]:
    """Reproduce Modal's generic candidate grammar exactly for string replies."""
    if not isinstance(raw, str):
        return []
    points: list[tuple[float, float]] = []
    for match in re.finditer(r"\{[^{}]*\}", raw or ""):
        try:
            obj = json.loads(match[0])
        except (ValueError, TypeError, RecursionError):
            continue
        if not isinstance(obj, dict):
            continue
        xs, ys = _nums(obj.get("x")), _nums(obj.get("y"))
        if len(xs) >= 2:
            points.append((xs[0], xs[1]))
        elif xs and ys:
            points.append((xs[0], ys[0]))
    if not points:
        nums = _nums(raw or "")
        points = [(nums[i], nums[i + 1]) for i in range(0, len(nums) - 1, 2)]
    return points


@lru_cache(maxsize=1)
def _qwen3_native_parser():
    """Use the exact stdlib parser used by the Modal native eval, not a clone."""
    script = Path(__file__).resolve().parent.parent / "src" / "savvy" / "grounding_prompts.py"
    spec = importlib.util.spec_from_file_location("savvy_screenspot_grounding_prompts", script)
    if spec is None or spec.loader is None:
        raise InputError("cannot load the repository's native grounding parser")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.parse_native_point


def _protocol_candidates(raw: Any, protocol: str) -> list[tuple[float, float]]:
    """Translate only the declared output grammar, never select a lucky format."""
    if protocol == "generic":
        return candidates(raw)
    if not isinstance(raw, str):
        return []
    if protocol == "qwen3-native":
        try:
            point = _qwen3_native_parser()(
                "Qwen/Qwen3-VL-4B-Instruct", raw, image_width=1000, image_height=1000,
            )
        except (ValueError, TypeError, OverflowError, RecursionError, AssertionError):
            return []
        return [point] if point is not None else []
    try:
        value = json.loads(raw, parse_constant=_finite_json_constant)
    except (ValueError, TypeError, RecursionError):
        return []
    if not isinstance(value, dict):
        return []
    try:
        if protocol == "savvy-trained":
            if set(value) != {"point"} or not isinstance(value["point"], str):
                return []
            match = _TRAINED_POINT.fullmatch(value["point"])
            if not match:
                return []
            x, y = _number(float(match[1]), "point x"), _number(float(match[2]), "point y")
            if not (0 <= x <= 1 and 0 <= y <= 1):
                return []
            return [(x, y)]
    except (InputError, ValueError, OverflowError):
        return []
    raise InputError(f"unsupported protocol {protocol!r}")


def to_px(point: tuple[float, float], width: int, height: int, raw: str = "") -> tuple[float, float]:
    """Preserve the generic Modal coordinate heuristic byte-for-byte in behavior."""
    x, y = point
    if "box_start" in raw or "start_box" in raw:
        return x / 1000 * width, y / 1000 * height
    if 0 <= x <= 1 and 0 <= y <= 1:
        return x * width, y * height
    if 0 <= x <= 1000 and 0 <= y <= 1000 and (x > width or y > height):
        return x / 1000 * width, y / 1000 * height
    return x, y


def _point_px(raw: Any, protocol: str, width: int, height: int) -> list[tuple[float, float]]:
    if protocol == "generic":
        return [to_px(point, width, height, raw) for point in candidates(raw)]
    if protocol == "qwen3-native":
        # parse_native_point returns one normalized point, with the same small
        # coordinate and resizing handling used in modal/screenspot_eval.py.
        return [
            (x * width, y * height)
            for x, y in _protocol_candidates(raw, protocol)
        ]
    if protocol == "savvy-trained":
        return [
            (x * width, y * height)
            for x, y in _protocol_candidates(raw, protocol)
        ]
    raise InputError(f"unsupported protocol {protocol!r}")


def _target(box: Any, width: int, height: int, mode: str, normalized: bool) -> tuple[float, ...]:
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        raise InputError("bbox must be a four-number array")
    x, y, a, b = [_number(value, "bbox") for value in box]
    if normalized:
        if not all(0 <= value <= 1 for value in (x, y, a, b)):
            raise InputError("normalized bbox coordinates must be within [0, 1]")
        x, a = x * width, a * width
        y, b = y * height, b * height
    # ScreenSpot-Pro annotations are pixels. Small values are NOT an invitation
    # to infer normalization, and inverted corners are never reordered.
    if mode == "xyxy":
        if a < x or b < y:
            raise InputError("xyxy bbox has inverted corners")
        return x, y, a, b
    if mode == "xywh":
        if a < 0 or b < 0:
            raise InputError("xywh bbox has a negative width or height")
        return x, y, x + a, y + b
    raise InputError("bbox mode must be explicitly 'xyxy' or 'xywh'")


def inside(
    point: tuple[float, float], bbox: Any, width: int, height: int,
    mode: str = "xyxy", normalized: bool = False,
) -> bool:
    """Inclusive target containment; Pro is explicit-pixel xyxy by default."""
    px, py = (_number(value, "prediction point") for value in point)
    x1, y1, x2, y2 = _target(bbox, width, height, mode, normalized)
    return x1 <= px <= x2 and y1 <= py <= y2


def _image_size(row: dict[str, Any], override: tuple[int, int] | None) -> tuple[int, int]:
    size = None
    for key in ("image_size_px", "img_size"):
        if key in row:
            size = row[key]
            break
    if "width" in row or "height" in row:
        if "width" not in row or "height" not in row:
            raise InputError("each row must declare both image width and height")
        if size is not None:
            raise InputError("declare image dimensions only once")
        size = [row["width"], row["height"]]
    if size is None:
        if override is None:
            raise InputError("each row needs image_size_px or width and height; no default 1920x1080")
        size = override
    if not isinstance(size, (list, tuple)) or len(size) != 2:
        raise InputError("image dimensions must contain [width, height]")
    for value in size:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise InputError("image dimensions must be positive integers")
    if override is not None and tuple(size) != override:
        raise InputError("an explicit image-size override cannot contradict a retained image size")
    return size[0], size[1]


def score_rows(
    rows: Iterable[Any], *, protocol: str = "generic", bbox_mode: str = "xyxy",
    normalized_bbox: bool = False, lenient: bool = False,
    criterion: float = INTERNAL_CRITERION, image_size: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Score every retained row, including parse failures, in input order."""
    if protocol not in PROTOCOLS:
        raise InputError(f"protocol must be one of {', '.join(PROTOCOLS)}")
    threshold = _number(criterion, "criterion")
    if not 0 <= threshold <= 1:
        raise InputError("criterion must be within [0, 1]")
    if image_size is not None:
        if (
            not isinstance(image_size, tuple) or len(image_size) != 2
            or any(isinstance(size, bool) or not isinstance(size, int) or size <= 0 for size in image_size)
        ):
            raise InputError("image-size override must be two positive integers")
    group_rows: dict[str, dict[str, int]] = defaultdict(
        lambda: {"n": 0, "hits": 0, "no_candidate": 0, "lenient_hits": 0}
    )
    strict = lenient_hits = no_candidate = 0
    count = 0
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise InputError(f"rows[{index}] must be an object")
        width, height = _image_size(row, image_size)
        # Validate target geometry before interpreting its corresponding output.
        _target(row.get("bbox"), width, height, bbox_mode, normalized_bbox)
        points = _point_px(row.get("raw"), protocol, width, height)
        group = row.get("group", "ungrouped")
        if not isinstance(group, str) or not group:
            raise InputError("group must be a nonempty string when present")
        summary = group_rows[group]
        summary["n"] += 1
        count += 1
        if not points:
            no_candidate += 1
            summary["no_candidate"] += 1
            continue
        hit = inside(points[0], row["bbox"], width, height, bbox_mode, normalized_bbox)
        strict += int(hit)
        summary["hits"] += int(hit)
        if lenient:
            later_hit = any(
                inside(point, row["bbox"], width, height, bbox_mode, normalized_bbox)
                for point in points
            )
            lenient_hits += int(later_hit)
            summary["lenient_hits"] += int(later_hit)
    if count == 0:
        raise InputError("prediction artifact contains no rows; zero examples is not a score")
    by_group = {
        group: {
            "n": values["n"],
            "strict_hits": values["hits"],
            "strict_acc": round(values["hits"] / values["n"], 4),
            "no_candidate": values["no_candidate"],
            "lenient_acc": round(values["lenient_hits"] / values["n"], 4) if lenient else None,
        }
        for group, values in sorted(group_rows.items())
    }
    return {
        "schema": SCHEMA,
        "protocol": protocol,
        "bbox_mode": bbox_mode,
        "bbox_normalized": normalized_bbox,
        "lenient_enabled": lenient,
        "n": count,
        "strict_hits": strict,
        "strict_accuracy": strict / count,
        "strict_acc": round(strict / count, 4),
        "lenient_hits": lenient_hits if lenient else None,
        "lenient_acc": round(lenient_hits / count, 4) if lenient else None,
        "parse_failures": no_candidate,
        "no_candidate": no_candidate,
        "criterion": threshold,
        "criterion_met": strict / count >= threshold,
        "by_group": by_group,
    }


def load_prediction_file(path: Path) -> tuple[dict[str, Any], bytes]:
    """Load row-level or aggregate evidence, retaining bytes for its stable digest."""
    if path.stat().st_size > MAX_INPUT_BYTES:
        raise InputError("prediction artifact exceeds the 64 MiB audit limit")
    raw = path.read_bytes()
    if len(raw) > MAX_INPUT_BYTES:
        raise InputError("prediction artifact exceeds the 64 MiB audit limit")
    try:
        data = json.loads(raw.decode("UTF-8"), parse_constant=_finite_json_constant)
    except (UnicodeDecodeError, ValueError, TypeError, RecursionError) as exc:
        raise InputError("prediction artifact must be finite UTF-8 JSON") from exc
    if not isinstance(data, dict):
        raise InputError("prediction artifact must be one JSON object")
    rows = data.get("rows", data.get("predictions"))
    if any(key in data for key in ("rows", "predictions")) and not isinstance(rows, list):
        raise InputError("prediction rows must be an array when present")
    return data, raw


def _aggregate_receipt(path: Path, data: dict[str, Any], raw: bytes, criterion: float) -> dict[str, Any]:
    """Audit a retained aggregate receipt, never call it a row-level rescore."""
    if data.get("kind") != "savvy-phase0-screenspot-pro":
        raise InputError("aggregate input must be a ScreenSpot-Pro Modal receipt")
    if data.get("by_group_box") != "xyxy":
        raise InputError("aggregate receipts must explicitly declare xyxy per-group scoring")
    samples = data.get("samples")
    if isinstance(samples, bool) or not isinstance(samples, int) or samples <= 0:
        raise InputError("aggregate receipt samples must be a positive integer")
    accuracy = _number(data.get("accuracy_xyxy"), "recorded_accuracy_xyxy")
    if not 0 <= accuracy <= 1:
        raise InputError("recorded_accuracy_xyxy must be within [0, 1]")
    # A rounded quota can be ambiguous on a large sample set. Never invent a
    # particular integer hit count when more than one would round to the value.
    center = round(accuracy * samples)
    possible_hits = [
        hits for hits in range(max(0, center - 2), min(samples, center + 2) + 1)
        if round(hits / samples, 4) == accuracy
    ]
    if len(possible_hits) != 1:
        raise InputError("recorded accuracy does not identify a unique integer hit count")
    hits = possible_hits[0]
    threshold = _number(criterion, "criterion")
    if not 0 <= threshold <= 1:
        raise InputError("criterion must be within [0, 1]")
    parse_failures = data.get("parse_failures")
    if parse_failures is not None and (
        isinstance(parse_failures, bool) or not isinstance(parse_failures, int)
        or not 0 <= parse_failures <= samples
    ):
        raise InputError("aggregate parse_failures must be an integer within its sample count")
    return {
        "schema": "savvy.screenspot-pro-criterion-audit/v1",
        "file": path.name,
        "input_sha256": hashlib.sha256(raw).hexdigest(),
        "accuracy_mode": "recorded-aggregate-not-row-recomputed",
        "model": data.get("model"), "adapter": data.get("adapter"),
        "max_pixels": data.get("max_pixels"),
        "n": samples, "strict_hits": hits,
        "strict_accuracy": hits / samples,
        "recorded_accuracy_xyxy": accuracy,
        "criterion": threshold, "criterion_met": hits / samples >= threshold,
        "bbox_mode": "xyxy", "parse_failures": parse_failures,
        "groups_recomputed_from_rows": False,
        "full_split_membership_verified": False,
    }


def rescore(
    path: Path, width: int | None = None, height: int | None = None, *,
    protocol: str | None = None, bbox_mode: str | None = None, normalized_bbox: bool | None = None,
    lenient: bool = False, criterion: float = INTERNAL_CRITERION,
) -> dict[str, Any]:
    """Recompute rows using their declared protocol, or audit an aggregate."""
    data, raw = load_prediction_file(path)
    if "rows" not in data and "predictions" not in data:
        return _aggregate_receipt(path, data, raw, criterion)
    receipt = data.get("receipt", {})
    if not isinstance(receipt, dict):
        raise InputError("receipt must be an object when present")
    declared_protocol = data.get("protocol", receipt.get("offline_protocol"))
    if declared_protocol is None and receipt.get("prompt_mode") == "native":
        model_id = receipt.get("model", "")
        if not isinstance(model_id, str):
            raise InputError("native legacy receipt model must be a string")
        if "qwen3" in model_id.lower():
            declared_protocol = "qwen3-native"
        else:
            raise InputError("native legacy receipt requires an explicit supported protocol")
    if declared_protocol is not None and not isinstance(declared_protocol, str):
        raise InputError("prediction protocol must be a string")
    if declared_protocol is not None and declared_protocol not in PROTOCOLS:
        raise InputError(f"prediction protocol {declared_protocol!r} is not supported offline")
    if protocol is None:
        protocol = declared_protocol or "generic"
    elif declared_protocol is not None and protocol != declared_protocol:
        raise InputError("protocol contradicts the prediction artifact declaration")
    declared_bbox_mode = data.get("bbox_mode")
    if declared_bbox_mode is not None and declared_bbox_mode not in ("xyxy", "xywh"):
        raise InputError("prediction bbox_mode must be declared as xyxy or xywh")
    if bbox_mode is None:
        bbox_mode = declared_bbox_mode or "xyxy"
    elif declared_bbox_mode is not None and bbox_mode != declared_bbox_mode:
        raise InputError("bbox_mode contradicts the prediction artifact declaration")
    declared_normalized = data.get("bbox_normalized", receipt.get("by_group_normalized"))
    if declared_normalized is not None and not isinstance(declared_normalized, bool):
        raise InputError("bbox_normalized must be a boolean when declared")
    if normalized_bbox is None:
        normalized_bbox = declared_normalized or False
    elif declared_normalized is not None and normalized_bbox != declared_normalized:
        raise InputError("normalized_bbox contradicts the prediction artifact declaration")
    if (width is None) != (height is None):
        raise InputError("explicit image-size override requires both width and height")
    size = (width, height) if width is not None and height is not None else None
    score = score_rows(
        data["rows"] if "rows" in data else data["predictions"], protocol=protocol,
        bbox_mode=bbox_mode, normalized_bbox=normalized_bbox, lenient=lenient,
        criterion=criterion, image_size=size,
    )
    if "samples" in receipt and receipt["samples"] != score["n"]:
        raise InputError("receipt samples and retained row count must agree")
    if "expected_samples" in receipt and receipt["expected_samples"] != score["n"]:
        raise InputError("expected_samples and retained row count must agree")
    if "expected_samples" in data and data["expected_samples"] != score["n"]:
        raise InputError("expected_samples and retained row count must agree")
    score["file"] = path.name
    score["input_sha256"] = hashlib.sha256(raw).hexdigest()
    score["recorded_acc_xywh"] = receipt.get("accuracy_xywh")
    if "accuracy_xyxy" in receipt:
        score["recorded_accuracy_xyxy"] = receipt["accuracy_xyxy"]
    for field in ("model", "max_pixels", "by_group_box", "prompt_mode", "protocol"):
        if field in receipt and isinstance(receipt[field], str | int):
            score["source_" + field] = receipt[field]
    score["groups_recomputed_from_rows"] = True
    return score


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("predictions", type=Path, help="row-level Modal prediction JSON or a retained aggregate receipt")
    parser.add_argument("--protocol", choices=PROTOCOLS, help="output grammar; default: artifact protocol or historical generic")
    parser.add_argument("--bbox-mode", choices=("xyxy", "xywh"), help="target geometry; default: artifact declaration or Pro xyxy")
    parser.add_argument("--normalized-bbox", action="store_true", default=None, help="explicitly scale normalized targets; never inferred for Pro")
    parser.add_argument("--width", type=int, help="explicit legacy width; must agree with retained dimensions")
    parser.add_argument("--height", type=int, help="explicit legacy height; must agree with retained dimensions")
    parser.add_argument("--lenient", action="store_true", help="add candidate-selecting leniency; strict remains first-point only")
    parser.add_argument("--criterion", type=float, default=INTERNAL_CRITERION, help="strict accuracy gate, default: internal Pro 0.55")
    parser.add_argument("--require-gate", action="store_true", help="exit 1 when the strict internal criterion is not met")
    parser.add_argument("--out", type=Path, help="write a new evidence receipt; refuses to replace existing files")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        report = rescore(
            args.predictions, args.width, args.height, protocol=args.protocol,
            bbox_mode=args.bbox_mode, normalized_bbox=args.normalized_bbox,
            lenient=args.lenient, criterion=args.criterion,
        )
        text = json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n"
        if args.out:
            with args.out.open("x", encoding="utf-8") as output:
                output.write(text)
        else:
            print(text, end="")
    except (OSError, InputError) as exc:
        print(f"screenspot score: {exc}", file=sys.stderr)
        return 2
    if args.require_gate and not report["criterion_met"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
