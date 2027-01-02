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
MANIFEST_SCHEMA = "savvy.screenspot-pro-grounding-manifest/v1"
SUPPORTED_PARSERS = {"json_point_v1", "qwen_native_v1"}
PROMPT_PARSERS = {
    "savvy_structured_v1": "json_point_v1",
    "native_qwen_v1": "qwen_native_v1",
}
TARGET_SPACES = {"xywh_pixels", "xyxy_pixels"}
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
        if not isinstance(self.bbox, str) or self.bbox not in TARGET_SPACES:
            raise ValidationError("target must be explicit absolute-pixel xyxy or xywh")
        if not isinstance(self.prediction, str) or self.prediction not in {
            "normalized_0_1000", "pixels"
        }:
            raise ValidationError("prediction coordinate space is required and unsupported")
        if not isinstance(self.parser, str) or self.parser not in SUPPORTED_PARSERS:
            raise ValidationError("output parser must be explicitly declared and supported")


def _sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _finite_float(value: str) -> float:
    try:
        number = float(value)
    except (ValueError, OverflowError) as exc:
        raise ValidationError("JSON number cannot be represented finitely") from exc
    if not math.isfinite(number):
        raise ValidationError("JSON number overflows finite precision")
    return number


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
            parse_float=_finite_float,
            parse_constant=lambda value: (_ for _ in ()).throw(
                ValidationError(f"{context} contains non-finite JSON constant {value}")
            ),
        )
    except RecursionError as exc:
        raise ValidationError(f"{context} exceeds the JSON nesting limit") from exc
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValidationError(f"{context} must be finite, unambiguous JSON") from exc


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{field} must be a JSON number")
    try:
        if not math.isfinite(value):
            raise ValidationError(f"{field} must be finite")
        return float(value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValidationError(f"{field} must be a finite JSON number") from exc


def _vector(value: Any, length: int, field: str) -> tuple[float, ...]:
    if not isinstance(value, list) or len(value) != length:
        raise ValidationError(f"{field} must contain exactly {length} numbers")
    return tuple(_number(item, f"{field}[{index}]") for index, item in enumerate(value))


def _protocol(row: dict[str, Any]) -> Protocol:
    return Protocol(
        bbox=row.get("bbox_space", ""),
        prediction=row.get("prediction_space", ""),
        parser=row.get("output_parser", ""),
    )


def _target_xywh(
    value: Any,
    space: Any,
    image_size_px: tuple[int, int],
) -> tuple[float, float, float, float]:
    """Convert source-native xyxy (ScreenSpot-Pro) explicitly, never by guessing."""
    box = _vector(value, 4, "bbox")
    if space == "xyxy_pixels":
        left, top, right, bottom = box
        width, height = right - left, bottom - top
    elif space == "xywh_pixels":
        left, top, width, height = box
    else:
        raise ValidationError("target geometry must be xyxy_pixels or xywh_pixels")
    if (
        left < 0 or top < 0 or width <= 0 or height <= 0
        or left + width > image_size_px[0]
        or top + height > image_size_px[1]
    ):
        raise ValidationError("target bbox lies outside its declared image or has no area")
    return left, top, width, height


def parse_prediction(raw: Any, protocol: Protocol) -> tuple[float, float]:
    """Select the first declared point; never select a correct later point."""
    if not isinstance(raw, str):
        raise ValidationError("raw_prediction must be the model's retained string")
    try:
        value = _decode_json(raw, "model response")
    except (ValueError, TypeError) as exc:
        raise ValidationError("model response is not valid JSON") from exc
    if not isinstance(value, dict):
        raise ValidationError("model response must be one JSON object")
    try:
        if protocol.parser == "json_point_v1":
            if set(value) != {"point"} or not isinstance(value["point"], str):
                raise ValidationError("structured output must be one bracketed point string")
            match = POINT.fullmatch(value["point"])
            if not match:
                raise ValidationError("structured point string is not two finite JSON numbers")
            return _number(float(match[1]), "x"), _number(float(match[2]), "y")
        if protocol.parser == "qwen_native_v1":
            if set(value) != {"point_2d", "label"} or not isinstance(value["label"], str):
                raise ValidationError("native output requires numeric point_2d and string label")
            return _vector(value["point_2d"], 2, "point_2d")
        raise ValidationError("unsupported output parser")
    except RecursionError as exc:
        raise ValidationError("model response exceeds the nesting limit") from exc


def point_pixels(
    raw: Any, protocol: Protocol, image_size_px: tuple[int, int],
) -> tuple[float, float]:
    protocol.check()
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


def _run_protocol_errors(artifact: dict[str, Any]) -> list[str]:
    """Validate metadata needed before accepting a full-split or paired claim."""
    errors = []
    if artifact.get("schema") != PREDICTION_SCHEMA:
        errors.append(f"prediction artifact must declare {PREDICTION_SCHEMA}")
    for field in ("model", "checkpoint"):
        if not isinstance(artifact.get(field), str) or not artifact[field]:
            errors.append(f"{field} must be a nonempty immutable reference")
    for field in ("checkpoint_sha256", "prompt_sha256"):
        if (
            not isinstance(artifact.get(field), str)
            or not re.fullmatch(r"[0-9a-f]{64}", artifact[field])
        ):
            errors.append(f"{field} must be a lowercase SHA-256 digest")
    if not isinstance(artifact.get("prompt_mode"), str) or artifact["prompt_mode"] not in PROMPT_PARSERS:
        errors.append("prompt_mode must be Savvy structured or Qwen native, explicitly")
    budget = artifact.get("pixel_budget")
    if isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0:
        errors.append("pixel_budget must be a positive integer")
    decoder = artifact.get("decoder")
    if not isinstance(decoder, dict) or not decoder:
        errors.append("decoder must be a nonempty JSON object")
    else:
        try:
            json.dumps(decoder, allow_nan=False)
        except (ValueError, TypeError, OverflowError, RecursionError):
            errors.append("decoder must be finite, serializable JSON")
    return errors


def load_expected_manifest(path: Path) -> dict[str, Any]:
    """Load a manifest-only artifact, never a prediction file or other alias."""
    raw = path.read_bytes()
    if len(raw) > 2 * 1024 * 1024:
        raise ValidationError("expected manifest exceeds the 2 MiB audit limit")
    try:
        value = _decode_json(raw.decode("utf-8"), "expected manifest")
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValidationError("expected manifest must be UTF-8 JSON") from exc
    if (
        not isinstance(value, dict)
        or value.get("schema") != MANIFEST_SCHEMA
        or "rows" in value
        or "predictions" in value
        or "model" in value
        or "checkpoint" in value
    ):
        raise ValidationError("expected manifest must be a separate manifest-only artifact")
    return value


def score_checkpoint_run(
    artifact: dict[str, Any], *, manifest: dict[str, Any] | None = None,
    certify_manifest: bool = False,
) -> dict[str, Any]:
    """Failure-closed scorer with no self-decided exclusion or rescoping."""
    protocol_denials: list[str] = _run_protocol_errors(artifact)
    denials = list(protocol_denials)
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
            protocol = _protocol(row)
            protocol.check()
            if (
                not isinstance(artifact.get("prompt_mode"), str)
                or PROMPT_PARSERS.get(artifact["prompt_mode"]) != protocol.parser
            ):
                raise ValidationError("row parser does not match the declared prompt mode")
            if protocol.parser == "qwen_native_v1" and isinstance(
                row.get("raw_prediction"), str,
            ):
                try:
                    retained = _decode_json(row["raw_prediction"], "model response")
                except ValidationError:
                    retained = None
                if isinstance(retained, dict) and "point" in retained:
                    raise ValidationError(
                        "structured point response cannot be scored under the native protocol"
                    )
            raw_bbox = row.get("bbox")
            bbox = _target_xywh(raw_bbox, protocol.bbox, image_size_px)
            group = groups.setdefault(split, {"n": 0, "hits": 0, "parsed": 0})
            group["n"] += 1
            row_denial = None
            point: tuple[float, float] | None = None
            try:
                point = point_pixels(row.get("raw_prediction"), protocol, image_size_px)
                parsed += 1
                group["parsed"] += 1
                hit = inside_xywh(point, bbox)
            except ValidationError as exc:
                hit = False  # Parse failure is a miss, never an exclusion.
                row_denial = str(exc)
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
            # Retain paired scoring inputs in a common coordinate space, plus
            # per-annotation denials; never echo arbitrary raw model text.
            rows[index] = row | {
                "source_bbox": raw_bbox,
                "source_bbox_space": protocol.bbox,
                "bbox": list(bbox),
                "bbox_space": "xywh_pixels",
                "bbox_xyxy_pixels": [
                    bbox[0], bbox[1], bbox[0] + bbox[2], bbox[1] + bbox[3],
                ],
                "bbox_xywh": list(bbox),
                "point_pixels": list(point) if point is not None else None,
                "parsed": row_denial is None,
                "hit": hit,
                "denial": row_denial,
            }
    except ValidationError as exc:
        return {
            "status": "invalid",
            "sample_count": len(rows),
            "unique_annotation_count": len(seen),
            "accepted_samples": 0,
            "manifest_independently_supplied": certify_manifest,
            "full_split_certified": False,
            "accuracy_xywh_hit_rate": None,
            "parse_hit_rate": None,
            "parse_miss_count": None,
            "by_split": {},
            "denials": denials + [str(exc)],
            "input_sha256": artifact["input_sha256"],
        }

    if certify_manifest and manifest is None:
        raise ValidationError("certification requires an independently supplied manifest")
    expected = manifest if manifest is not None else artifact.get("manifest", {})
    if manifest is not None and artifact.get("manifest") != manifest:
        denials.append("embedded manifest and independent expected manifest must match exactly")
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
        "status": "invalid" if protocol_denials else (
            "valid" if full["full_split_certified"] else "partial"
        ),
        "sample_count": sample_count,
        "unique_annotation_count": len(seen),
        "accepted_samples": sample_count,
        "full_split_certified": full["full_split_certified"] and not denials,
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
    if (
        manifest.get("schema") != MANIFEST_SCHEMA
        or "rows" in manifest
        or "predictions" in manifest
        or "model" in manifest
        or "checkpoint" in manifest
    ):
        denials.append("expected manifest must be a separate, manifest-only schema artifact")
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


def comparison_denied(denials: list[str], status: str = "invalid") -> dict[str, Any]:
    """A denied comparison has no aggregate score or fake sample count."""
    return {
        "status": status,
        "checkpoint_native_paired_pp": None,
        "paired_sample_count": 0,
        "paired_checkpoint_accuracy_xywh_hit_rate": None,
        "paired_native_accuracy_xywh_hit_rate": None,
        "native_missing_predictions": None,
        "native_unexpected_predictions": None,
        "denials": denials,
    }


def matched_protocol_denials(
    checkpoint: dict[str, Any], native: dict[str, Any],
) -> list[str]:
    """Missing protocol metadata denies pairing; it must never cancel a denial."""
    checkpoint_protocol = checkpoint["protocol_identity"]
    native_protocol = native["protocol_identity"]
    denials: list[str] = []
    if (
        checkpoint_protocol["prompt_mode"] != "savvy_structured_v1"
        or native_protocol["prompt_mode"] != "native_qwen_v1"
        or checkpoint_protocol["output_parser"] != ["json_point_v1"]
        or native_protocol["output_parser"] != ["qwen_native_v1"]
    ):
        denials.append("comparison requires explicit Savvy structured and Qwen native protocols")
    for field in ("model", "checkpoint", "checkpoint_sha256", "prompt_sha256"):
        for role, protocol in (
            ("checkpoint", checkpoint_protocol), ("native", native_protocol),
        ):
            if not isinstance(protocol[field], str) or not protocol[field]:
                denials.append(f"{role} {field} is missing or invalid")
    for role, protocol in (
        ("checkpoint", checkpoint_protocol), ("native", native_protocol),
    ):
        if (
            isinstance(protocol["pixel_budget"], bool)
            or not isinstance(protocol["pixel_budget"], int)
            or protocol["pixel_budget"] <= 0
        ):
            denials.append(f"{role} pixel_budget is missing or invalid")
        if protocol["decoder_sha256"] is None:
            denials.append(f"{role} decoder settings are missing or invalid")
    if checkpoint_protocol["prompt_sha256"] == native_protocol["prompt_sha256"] and isinstance(
        checkpoint_protocol["prompt_sha256"], str,
    ):
        denials.append("native comparison requires distinct prompt-text digests")
    for field in ("model", "checkpoint", "checkpoint_sha256", "pixel_budget", "decoder_sha256"):
        left, right = checkpoint_protocol[field], native_protocol[field]
        # An absent/invalid setting is reported above, never treated as matched.
        if right is not None and left is not None and left != right:
            denials.append(f"native comparison is not matched for {field}")
    return denials


def paired_native_comparison(
    checkpoint: dict[str, Any], native: dict[str, Any],
) -> dict[str, Any]:
    """Compare only identical source annotations; retain partial-run coverage."""
    if not checkpoint["full_split_certified"]:
        return comparison_denied(
            ["checkpoint does not satisfy the full-split acceptance gate"], "blocked",
        )
    denials = matched_protocol_denials(checkpoint, native)
    if native["status"] == "invalid":
        denials.append("native run cannot be used as a valid comparison")
    if denials:
        return comparison_denied(denials)

    def row_provenance(artifact: dict[str, Any]) -> dict[tuple[str, str], tuple[Any, ...]]:
        return {
            (row["split"], row["annotation_id"]): (
                row["app"], row["os"], row["image_sha256"],
                row["instruction_sha256"], tuple(row["image_size_px"]), tuple(row["bbox_xywh"]),
            )
            for row in artifact["rows"]
        }

    checkpoint_rows = row_provenance(checkpoint["_artifact"])
    native_rows = row_provenance(native["_artifact"])
    if any(checkpoint_rows[key] != native_rows[key] for key in checkpoint_rows.keys() & native_rows):
        return comparison_denied([
            "shared annotations must have identical app/OS, image, instruction and converted bbox",
        ])
    shared = sorted(checkpoint_rows.keys() & native_rows)
    if not shared:
        return comparison_denied([
            "checkpoint and native runs have no overlapping source annotations",
        ], "blocked")

    def accuracy(artifact: dict[str, Any]) -> float:
        selected = {
            (row["split"], row["annotation_id"]): row
            for row in artifact["rows"]
        }
        return sum(selected[key]["hit"] for key in shared) / len(shared)

    checkpoint_accuracy = accuracy(checkpoint["_artifact"])
    native_accuracy = accuracy(native["_artifact"])
    missing = len(checkpoint_rows.keys() - native_rows)
    unexpected = len(native_rows.keys() - checkpoint_rows)
    complete = native["full_split_certified"] and not missing and not unexpected
    return {
        "status": "complete" if complete else "partial",
        # Only a complete matched denominator populates the acceptance delta.
        "checkpoint_native_paired_pp": (
            (checkpoint_accuracy - native_accuracy) * 100 if complete else None
        ),
        "paired_sample_count": len(shared),
        "paired_checkpoint_accuracy_xywh_hit_rate": checkpoint_accuracy,
        "paired_native_accuracy_xywh_hit_rate": native_accuracy,
        "native_missing_predictions": missing,
        "native_unexpected_predictions": unexpected,
        "denials": list(native["denials"]),
    }


def protocol_identity(artifact: dict[str, Any]) -> dict[str, Any]:
    """Record the fields on which a native-prompt comparison depends."""
    rows = artifact["rows"]
    output_spaces = {
        row.get("prediction_space") for row in rows if isinstance(row, dict)
    }
    parsers = {
        row.get("output_parser") for row in rows if isinstance(row, dict)
    }
    checkpoint = artifact.get("checkpoint")
    if not isinstance(checkpoint, str) or not checkpoint:
        checkpoint = None
    checkpoint_sha256 = artifact.get("checkpoint_sha256")
    if not isinstance(checkpoint_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", checkpoint_sha256):
        checkpoint_sha256 = None
    decoder = artifact.get("decoder")
    try:
        decoder_sha256 = _sha(json.dumps(
            decoder, sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode()) if isinstance(decoder, dict) and decoder else None
    except (ValueError, TypeError, OverflowError, RecursionError):
        decoder_sha256 = None
    return {
        "model": artifact.get("model"),
        "checkpoint": checkpoint,
        "checkpoint_sha256": checkpoint_sha256,
        "prompt_mode": artifact.get("prompt_mode"),
        "prompt_sha256": artifact.get("prompt_sha256"),
        "pixel_budget": artifact.get("pixel_budget"),
        "decoder": artifact.get("decoder"),
        "decoder_sha256": decoder_sha256,
        "output_parser": sorted(str(value) for value in parsers),
        "prediction_space": sorted(str(value) for value in output_spaces),
    }


def evaluate(
    checkpoint_path: Path,
    native_paths: list[Path] = (),
    expected_manifest_path: Path | None = None,
) -> dict[str, Any]:
    """Evaluate persisted files; the explicit manifest path is the gate's trust input."""
    inputs = [checkpoint_path, *native_paths]
    for index, path in enumerate(inputs):
        for other in inputs[:index]:
            if path.samefile(other):
                raise ValidationError("checkpoint and native artifacts must be separate inputs")
    if expected_manifest_path is not None:
        for path in inputs:
            if expected_manifest_path.samefile(path):
                raise ValidationError("expected manifest must not alias a prediction artifact")
    manifest = (
        load_expected_manifest(expected_manifest_path)
        if expected_manifest_path is not None else None
    )
    artifact = load_prediction_rows(checkpoint_path)
    checkpoint = score_checkpoint_run(
        artifact, manifest=manifest, certify_manifest=manifest is not None,
    )
    checkpoint["protocol_identity"] = protocol_identity(artifact)
    checkpoint["_artifact"] = artifact
    natives = []
    for path in native_paths:
        native_artifact = load_prediction_rows(path)
        native = score_checkpoint_run(
            native_artifact, manifest=manifest, certify_manifest=manifest is not None,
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
    except (
        OSError, ValidationError, ValueError, TypeError, KeyError,
        AttributeError, OverflowError,
    ) as exc:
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
        except (OSError, ValidationError, ValueError, TypeError, OverflowError) as exc:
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
