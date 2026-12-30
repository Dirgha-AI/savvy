#!/usr/bin/env python3
"""Validate ScreenSpot-Pro prediction artifacts and compare prompt protocols.

This is an offline, standard-library-only scorer. It does not start a GPU,
model service, or training job. Predictions remain separate from the scores;
every denial is explicitly represented in the verification report.

Run with python3 evals/checkpoint_eval.py --checkpoint run.json
--native native.json --expected-manifest manifest.json --out comparison.json.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import math
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA = "savvy.checkpoint-comparison/v1"
PREDICTION_SCHEMA = "savvy.grounding-predictions/v1"
SUPPORTED_PARSERS = {
    "json_point_v1": "point",
    "qwen_native_v1": "point_2d",
}
NUMBER = r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?"
POINT = re.compile(r"^\[\s*(" + NUMBER + r")\s*,\s*(" + NUMBER + r")\s*\]$")


class ValidationError(ValueError):
    """The evidence cannot support its requested measurement label."""


@dataclass(frozen=True)
class Protocol:
    bbox: str
    prediction: str
    parser: str

    def check(self) -> None:
        if self.bbox != "xywh_pixels":
            raise ValidationError("target bbox must be absolute-pixel xywh, not xyxy")
        if self.prediction not in {"normalized_0_1000", "pixels"}:
            raise ValidationError("prediction coordinate space is required and unsupported")
        if SUPPORTED_PARSERS.get(self.parser) is None:
            raise ValidationError("output parser must be explicitly declared and supported")


def _sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _decode_json(text: str, context: str) -> Any:
    def object_value(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValidationError(f"{context} contains duplicate JSON key {key!r}")
            value[key] = item
        return value

    try:
        return json.loads(
            text,
            object_pairs_hook=object_value,
            parse_constant=lambda value: (_ for _ in ()).throw(
                ValidationError(f"{context} contains non-finite JSON constant {value}")
            ),
        )
    except (ValueError, TypeError) as exc:
        raise ValidationError(f"{context} must be finite, ambiguous-key-free JSON") from exc


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{field} must be a JSON number")
    if not math.isfinite(value):
        raise ValidationError(f"{field} must be finite")
    return float(value)


def _vector(value: Any, length: int, field: str) -> tuple[float, ...]:
    if not isinstance(value, list) or len(value) != length:
        raise ValidationError(f"{field} must contain exactly {length} numbers")
    return tuple(_number(item, f"{field}[{index}]") for index, item in enumerate(value))


def _protocol(row: dict[str, Any]) -> Protocol:
    protocol = Protocol(
        bbox=str(row.get("bbox_space", "")),
        prediction=str(row.get("prediction_space", "")),
        parser=str(row.get("output_parser", "")),
    )
    protocol.check()
    return protocol


def parse_prediction(raw: Any, protocol: Protocol) -> tuple[float, float]:
    """Select the first declared point; never select a correct later point."""
    if not isinstance(raw, str):
        raise ValidationError("raw_prediction must be the model's retained string")
    try:
        value = _decode_json(raw, "model response")
    except (ValueError, TypeError) as exc:
        raise ValidationError("model response is not valid JSON") from exc
    if not isinstance(value, dict) or set(value) != {SUPPORTED_PARSERS[protocol.parser]}:
        raise ValidationError("model response does not match its frozen output grammar")
    match = POINT.fullmatch(str(value[SUPPORTED_PARSERS[protocol.parser]]))
    if not match:
        raise ValidationError("model response is not one finite numeric point")
    return _number(float(match[1]), "x"), _number(float(match[2]), "y")


def point_pixels(
    raw: Any, protocol: Protocol, image_size_px: tuple[int, int],
) -> tuple[float, float]:
    x, y = parse_prediction(raw, protocol)
    if protocol.prediction == "normalized_0_1000":
        return x * image_size_px[0] / 1000, y * image_size_px[1] / 1000
    return x, y


def inside_xywh(point: tuple[float, float], bbox: tuple[float, ...]) -> bool:
    x, y = point
    left, top, width, height = _vector(list(bbox), 4, "bbox")
    if not all(math.isfinite(coordinate) for coordinate in point):
        raise ValidationError("prediction point must be finite")
    return left <= x <= left + width and top <= y <= top + height


def annotation_ids_sha256(split_ids: dict[str, list[str]]) -> str:
    """Commit to a sorted, versioned manifest, including every annotation ID."""
    rows = [
        (split, identifier)
        for split, identifiers in sorted(split_ids.items())
        for identifier in sorted(identifiers)
    ]
    canonical = json.dumps(rows, separators=(",", ":"), ensure_ascii=True).encode()
    return _sha(canonical)


def load_prediction_rows(path: Path) -> dict[str, Any]:
    raw = path.read_bytes()
    if len(raw) > 64 * 1024 * 1024:
        raise ValidationError("prediction artifact exceeds the 64 MiB audit limit")
    try:
        value = _decode_json(raw.decode("utf-8"), "prediction artifact")
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValidationError("prediction artifact must be UTF-8 JSON") from exc
    if not isinstance(value, dict) or value.get("schema") != PREDICTION_SCHEMA:
        raise ValidationError(f"prediction artifact must declare {PREDICTION_SCHEMA}")
    rows = value.get("rows")
    if not isinstance(rows, list) or not rows:
        raise ValidationError("prediction artifact must contain at least one retained row")
    value["input_sha256"] = _sha(raw)
    return value


def score_checkpoint_run(
    artifact: dict[str, Any], *, manifest: dict[str, Any] | None = None,
    certify_manifest: bool = False,
) -> dict[str, Any]:
    """Failure-closed scorer with no self-decided exclusion or rescoping."""
    denials: list[str] = []
    rows = artifact["rows"]
    seen: set[tuple[str, str]] = set()
    hits = 0
    parsed = 0
    groups: dict[str, dict[str, int]] = {}
    try:
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise ValidationError(f"rows[{index}] must be an object")
            identifier = row.get("annotation_id")
            split = row.get("split")
            if not isinstance(identifier, str) or not identifier or len(identifier) > 512:
                raise ValidationError(f"rows[{index}].annotation_id must be a nonempty string")
            if not isinstance(split, str) or not split or len(split) > 200:
                raise ValidationError(f"rows[{index}].split must be a nonempty string")
            identity = (split, identifier)
            if identity in seen:
                raise ValidationError(f"duplicate annotation: {split}/{identifier}")
            seen.add(identity)
            dimensions = _vector(row.get("image_size_px"), 2, "image_size_px")
            if any(size <= 0 or not size.is_integer() for size in dimensions):
                raise ValidationError("image dimensions must be positive integers")
            image_size_px = int(dimensions[0]), int(dimensions[1])
            bbox = _vector(row.get("bbox"), 4, "bbox")
            left, top, width, height = bbox
            if (
                left < 0 or top < 0 or width <= 0 or height <= 0
                or left + width > image_size_px[0]
                or top + height > image_size_px[1]
            ):
                raise ValidationError("target bbox lies outside its declared image")
            protocol = _protocol(row)
            group = groups.setdefault(split, {"n": 0, "hits": 0, "parsed": 0})
            group["n"] += 1
            try:
                point = point_pixels(row.get("raw_prediction"), protocol, image_size_px)
                parsed += 1
                group["parsed"] += 1
                hit = inside_xywh(point, bbox)
            except ValidationError:
                hit = False  # Parse failure is a miss, never an exclusion.
            hits += int(hit)
            group["hits"] += int(hit)
            app = row.get("app")
            operating_system = row.get("os")
            if (
                not isinstance(app, str) or not app
                or not isinstance(operating_system, str) or not operating_system
            ):
                raise ValidationError("each retained row must declare app and os")
            for field in ("image_sha256", "instruction_sha256"):
                digest = row.get(field)
                if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                    raise ValidationError(f"{field} must identify the frozen annotation input")
    except ValidationError as exc:
        return {
            "status": "invalid",
            "sample_count": len(rows),
            "unique_annotation_count": len(seen),
            "accepted_samples": 0,
            "full_split_certified": False,
            "accuracy_xywh_hit_rate": None,
            "parse_hit_rate": None,
            "parse_miss_count": None,
            "by_split": {},
            "denials": [str(exc)],
            "input_sha256": artifact["input_sha256"],
        }

    if certify_manifest and manifest is None:
        raise ValidationError("certification requires an independently supplied manifest")
    expected = manifest if manifest is not None else artifact.get("manifest", {})
    full = _full_split_checks(seen, groups, expected, certify_manifest=certify_manifest)
    denials.extend(full["denials"])
    sample_count = len(rows)
    by_split = {
        split: {
            "n": counts["n"],
            "hits": counts["hits"],
            "accuracy_xywh_hit_rate": counts["hits"] / counts["n"],
            "parse_hit_rate": counts["parsed"] / counts["n"],
            "parse_miss_count": counts["n"] - counts["parsed"],
        }
        for split, counts in sorted(groups.items())
    }
    return {
        "status": "valid" if full["full_split_certified"] else "partial",
        "sample_count": sample_count,
        "unique_annotation_count": len(seen),
        "accepted_samples": sample_count,
        "full_split_certified": full["full_split_certified"],
        "manifest_independently_supplied": certify_manifest,
        "accuracy_xywh_hit_rate": hits / sample_count,
        "parse_hit_rate": parsed / sample_count,
        "parse_miss_count": sample_count - parsed,
        "by_split": by_split,
        "denials": denials,
        "input_sha256": artifact["input_sha256"],
    }


def _full_split_checks(
    ids: set[tuple[str, str]], groups: dict[str, dict[str, int]], manifest: Any,
    *, certify_manifest: bool = False,
) -> dict[str, Any]:
    denials: list[str] = []
    if not certify_manifest:
        return {
            "full_split_certified": False,
            "denials": [
                "no independently supplied full-split manifest; raw metrics are not certified"
            ],
        }
    if not isinstance(manifest, dict):
        return {"full_split_certified": False, "denials": ["frozen expected-split manifest is missing"]}
    expected_groups = manifest.get("expected_split_counts")
    if not isinstance(expected_groups, dict) or not expected_groups:
        denials.append("full split counts are missing")
    else:
        for split, expected_count in sorted(expected_groups.items()):
            if not isinstance(split, str) or not split:
                raise ValidationError("manifest split names must be nonempty strings")
            if (
                isinstance(expected_count, bool)
                or not isinstance(expected_count, int)
                or expected_count <= 0
            ):
                raise ValidationError("manifest split counts must be positive integers")
            actual = groups.get(split, {}).get("n", 0)
            if actual != expected_count:
                denials.append(f"split {split}: expected {expected_count}, scored {actual}")
        for split in sorted(set(groups) - set(expected_groups)):
            denials.append(f"unexpected split {split}")
    expected_digest = manifest.get("expected_annotation_ids_sha256")
    actual_ids: dict[str, list[str]] = {}
    for split, identifier in ids:
        actual_ids.setdefault(split, []).append(identifier)
    if (
        not isinstance(expected_digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", expected_digest)
    ):
        denials.append("full annotation ID-set digest is missing")
    elif annotation_ids_sha256(actual_ids) != expected_digest:
        denials.append("annotation IDs differ from the frozen full-split manifest")
    revision = manifest.get("dataset_revision")
    if not isinstance(revision, str) or not re.fullmatch(
        r"(?:git-sha1:[0-9a-f]{40}|sha256:[0-9a-f]{64})", revision
    ):
        denials.append("immutable dataset revision is missing")
    if manifest.get("dataset") != "ScreenSpot-Pro":
        denials.append("manifest is not for ScreenSpot-Pro")
    return {"full_split_certified": not denials, "denials": denials}


def paired_native_comparison(
    checkpoint: dict[str, Any], native: dict[str, Any],
) -> dict[str, Any]:
    if not checkpoint["full_split_certified"]:
        return {
            "status": "blocked",
            "checkpoint_native_paired_pp": None,
            "native_accuracy_xywh_hit_rate": None,
            "denials": ["checkpoint does not satisfy the full-split acceptance gate"],
        }
    if not native["full_split_certified"]:
        missing = max(0, checkpoint["sample_count"] - native["sample_count"])
        return {
            "status": "invalid" if native["status"] == "invalid" else (
                "partial" if native["sample_count"] else "blocked"
            ),
            "checkpoint_native_paired_pp": None,
            "native_accuracy_xywh_hit_rate": None,
            "native_missing_predictions": missing,
            "denials": native["denials"],
        }
    # Rows have already been gated against the same immutable ID manifest.
    def row_provenance(artifact: dict[str, Any]) -> dict[str, tuple[Any, ...]]:
        return {
            row["annotation_id"]: (
                row["image_sha256"], row["instruction_sha256"], row["image_size_px"], row["bbox"]
            )
            for row in artifact["rows"]
        }

    if row_provenance(checkpoint["_artifact"]) != row_provenance(native["_artifact"]):
        return {
            "status": "invalid",
            "checkpoint_native_paired_pp": None,
            "native_accuracy_xywh_hit_rate": None,
            "denials": ["paired prompt protocols must use identical image, instruction and bbox inputs"],
        }
    checkpoint_protocol = checkpoint["protocol_identity"]
    native_protocol = native["protocol_identity"]
    if (
        not isinstance(checkpoint_protocol["model"], str)
        or not checkpoint_protocol["model"]
        or not checkpoint_protocol["checkpoint"]
        or checkpoint_protocol["checkpoint_sha256"] is None
        or not isinstance(checkpoint_protocol["decoder"], dict)
        or not checkpoint_protocol["decoder"]
        or isinstance(checkpoint_protocol["pixel_budget"], bool)
        or not isinstance(checkpoint_protocol["pixel_budget"], int)
        or checkpoint_protocol["pixel_budget"] <= 0
    ):
        raise ValidationError("checkpoint identity, pixel budget and decoder settings are required")
    prompt_digest = checkpoint_protocol["prompt_sha256"]
    native_prompt_digest = native_protocol["prompt_sha256"]
    if (
        not isinstance(prompt_digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", prompt_digest)
        or not isinstance(native_prompt_digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", native_prompt_digest)
    ):
        raise ValidationError("both prompt protocols require exact prompt-text SHA-256 digests")
    if (
        checkpoint_protocol["output_parser"] != ["json_point_v1"]
        or native_protocol["output_parser"] != ["qwen_native_v1"]
        or prompt_digest == native_prompt_digest
    ):
        return {
            "status": "invalid",
            "checkpoint_native_paired_pp": None,
            "native_accuracy_xywh_hit_rate": None,
            "denials": ["native comparison requires distinct, explicit structured and native protocols"],
        }
    for field in ("model", "checkpoint_sha256", "pixel_budget", "decoder"):
        if checkpoint_protocol[field] != native_protocol[field]:
            return {
                "status": "invalid",
                "checkpoint_native_paired_pp": None,
                "native_accuracy_xywh_hit_rate": None,
                "denials": [f"native comparison is not matched for {field}"],
            }
    delta = (checkpoint["accuracy_xywh_hit_rate"] - native["accuracy_xywh_hit_rate"]) * 100
    return {
        "status": "complete",
        "checkpoint_native_paired_pp": delta,
        "native_accuracy_xywh_hit_rate": native["accuracy_xywh_hit_rate"],
        "denials": [],
    }


def protocol_identity(artifact: dict[str, Any]) -> dict[str, Any]:
    """Record the fields on which a native-prompt comparison depends."""
    rows = artifact["rows"]
    output_spaces = {row.get("prediction_space") for row in rows}
    parsers = {row.get("output_parser") for row in rows}
    checkpoint = artifact.get("checkpoint")
    checkpoint_sha256 = artifact.get("checkpoint_sha256")
    if not isinstance(checkpoint, str) or not checkpoint:
        checkpoint = None
    if not isinstance(checkpoint_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", checkpoint_sha256):
        checkpoint_sha256 = None
    return {
        "model": artifact.get("model"),
        "checkpoint": checkpoint,
        "checkpoint_sha256": checkpoint_sha256,
        "prompt_mode": artifact.get("prompt_mode"),
        "prompt_sha256": artifact.get("prompt_sha256"),
        "pixel_budget": artifact.get("pixel_budget"),
        "decoder": artifact.get("decoder"),
        "output_parser": sorted(str(value) for value in parsers),
        "prediction_space": sorted(str(value) for value in output_spaces),
    }


def evaluate(
    checkpoint_path: Path,
    native_paths: list[Path] = (),
    expected_manifest_path: Path | None = None,
) -> dict[str, Any]:
    manifest = None
    if expected_manifest_path is not None:
        manifest = _decode_json(
            expected_manifest_path.read_text(encoding="utf-8"), "expected manifest"
        )
    artifact = load_prediction_rows(checkpoint_path)
    checkpoint = score_checkpoint_run(
        artifact, manifest=manifest,
        certify_manifest=expected_manifest_path is not None,
    )
    checkpoint["protocol_identity"] = protocol_identity(artifact)
    checkpoint["_artifact"] = artifact
    natives = []
    for path in native_paths:
        native_artifact = load_prediction_rows(path)
        native = score_checkpoint_run(
            native_artifact, manifest=manifest,
            certify_manifest=expected_manifest_path is not None,
        )
        native["protocol_identity"] = protocol_identity(native_artifact)
        native["_artifact"] = native_artifact
        attempt = dict(native)
        attempt.pop("_artifact")
        attempt["comparison"] = paired_native_comparison(checkpoint, native)
        natives.append(attempt)
    status = "complete"
    if checkpoint["status"] == "invalid" or any(
        item["status"] == "invalid" or item["comparison"]["status"] == "invalid"
        for item in natives
    ):
        status = "invalid"
    elif not checkpoint["full_split_certified"] or not natives:
        status = "blocked"
    elif any(item["comparison"]["status"] != "complete" for item in natives):
        status = "partial"
    checkpoint.pop("_artifact")
    return {
        "schema": SCHEMA,
        "status": status,
        "scorer": "first_json_point_xywh_absolute_pixels_v1",
        "power": {"bootstrap_n": 0, "interval": None},
        "barrier": {"required_workers": 1, "arrived_workers": 0, "state": "unavailable"},
        "checkpoint": checkpoint,
        "native_comparisons": natives,
        "acceptance": {
            "full_split_and_native_report": status == "complete",
            "public_score_claim_requires_independent_review": True,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--native", type=Path, action="append", default=[])
    parser.add_argument("--expected-manifest", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        result = evaluate(args.checkpoint, args.native, args.expected_manifest)
    except (OSError, ValidationError, ValueError) as exc:
        result = {"schema": SCHEMA, "status": "invalid", "denials": [str(exc)]}
    encoded = json.dumps(result, indent=2, sort_keys=True, allow_nan=False) + "\n"
    if args.out:
        import os

        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(
                args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(encoded)
        except (OSError, ValueError) as exc:
            result = {
                "schema": SCHEMA,
                "status": "invalid",
                "denials": [f"could not write an exclusive report: {exc}"],
                "acceptance": {"full_split_and_native_report": False},
            }
            encoded = json.dumps(result, indent=2, sort_keys=True) + "\n"
    sys.stdout.buffer.write(encoded.encode("utf-8"))
    return 0 if result["status"] == "complete" else 2


if __name__ == "__main__":
    raise SystemExit(main())
