"""Regression tests for the B1.9 offline checkpoint/native comparison."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1] / "evals" / "checkpoint_eval.py"
SPEC = importlib.util.spec_from_file_location("checkpoint_eval", MODULE)
assert SPEC and SPEC.loader
checkpoint_eval = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = checkpoint_eval
SPEC.loader.exec_module(checkpoint_eval)


def annotation_id(index: int) -> str:
    return f"official-record-{index:04d}"


def fixture_manifest() -> dict:
    return {
        "schema": checkpoint_eval.MANIFEST_SCHEMA,
        "dataset": "ScreenSpot-Pro",
        "dataset_revision": "git-sha1:" + "e" * 40,
        "expected_split_counts": {"app_os": 2},
        "expected_annotation_ids_sha256": checkpoint_eval.annotation_ids_sha256(
            {"app_os": [annotation_id(0), annotation_id(1)]}
        ),
    }


def row(index: int = 0, raw: str | None = None, **changes) -> dict:
    result = {
        "annotation_id": annotation_id(index),
        "split": "app_os",
        "app": "app",
        "os": "os",
        "image_size_px": [100, 60],
        "image_sha256": "c" * 64,
        "instruction_sha256": "d" * 64,
        "bbox": [12, 14, 34, 36],
        "bbox_space": "xyxy_pixels",
        "prediction_space": "normalized_0_1000",
        "output_parser": "json_point_v1",
        "raw_prediction": raw or '{"point":"[230,400]"}',
    }
    result.update(changes)
    return result


def artifact(**changes) -> dict:
    result = {
        "schema": checkpoint_eval.PREDICTION_SCHEMA,
        "model": "example-model-for-fixture-only",
        "checkpoint": "fixture-checkpoint",
        "checkpoint_sha256": "a" * 64,
        "prompt_mode": "savvy_structured_v1",
        "prompt_sha256": "f" * 64,
        "pixel_budget": 4_194_304,
        "decoder": {"temperature": 0, "max_tokens": 64},
        "rows": [row(), row(1)],
        "manifest": fixture_manifest(),
    }
    result.update(changes)
    result["input_sha256"] = checkpoint_eval._sha(
        json.dumps(result, sort_keys=True, separators=(",", ":")).encode()
    )
    return result


def native_artifact(**changes) -> dict:
    rows = changes.pop("rows", None)
    if rows is None:
        rows = [
            row(0, raw='{"point_2d":[230,400],"label":"target"}', output_parser="qwen_native_v1"),
            row(1, raw='{"point_2d":[230,400],"label":"target"}', output_parser="qwen_native_v1"),
        ]
    settings = {
        "prompt_mode": "native_qwen_v1",
        "prompt_sha256": "0" * 64,
        "rows": rows,
    }
    settings.update(changes)
    return artifact(**settings)


class CheckpointEvaluationTest(unittest.TestCase):
    def score(self, value: dict) -> dict:
        return checkpoint_eval.score_checkpoint_run(
            value, manifest=fixture_manifest(), certify_manifest=True
        )

    def result(self, value: dict) -> dict:
        return self.score(value) | {
            "_artifact": value,
            "protocol_identity": checkpoint_eval.protocol_identity(value),
        }

    def test_full_split_fixture_gate_and_pairing(self) -> None:
        complete = self.score(artifact())
        self.assertTrue(complete["full_split_certified"])
        self.assertEqual(complete["accuracy_xywh_hit_rate"], 1.0)
        self.assertEqual(complete["parse_hit_rate"], 1.0)
        delta = checkpoint_eval.paired_native_comparison(
            self.result(artifact()), self.result(native_artifact()),
        )
        self.assertEqual(delta["checkpoint_native_paired_pp"], 0.0)

    def test_partial_split_never_certifies(self) -> None:
        incomplete = artifact(rows=[row()])
        scored = self.score(incomplete)
        self.assertEqual(scored["status"], "partial")
        self.assertEqual(scored["sample_count"], 1)
        self.assertFalse(scored["full_split_certified"])
        self.assertIn("expected 2, scored 1", scored["denials"][0])

    def test_duplicate_id_is_invalid_not_deduplicated(self) -> None:
        scored = self.score(artifact(rows=[row(), row()]))
        self.assertEqual(scored["status"], "invalid")
        self.assertEqual(scored["unique_annotation_count"], 1)
        self.assertFalse(scored["full_split_certified"])
        self.assertIn("duplicate annotation", scored["denials"][0])

    def test_parse_miss_stays_in_denominator(self) -> None:
        scored = self.score(artifact(rows=[row(raw='{"point_2d":"[230,400]"}'), row(1)]))
        self.assertEqual(scored["sample_count"], 2)
        self.assertEqual(scored["parse_miss_count"], 1)
        self.assertEqual(scored["accuracy_xywh_hit_rate"], 0.5)

    def test_screen_spot_xyxy_converts_to_scoring_xywh_explicitly(self) -> None:
        scored = self.score(artifact())
        self.assertEqual(scored["status"], "valid")
        for row_value in artifact()["rows"]:
            self.assertEqual(row_value["bbox_space"], "xyxy_pixels")
        scored_result = self.result(artifact())
        for row_value in scored_result["_artifact"]["rows"]:
            self.assertEqual(row_value["bbox_space"], "xywh_pixels")
            self.assertEqual(row_value["bbox"], [12, 14, 22, 22])
            self.assertEqual(row_value["bbox_xywh"], [12, 14, 22, 22])
            self.assertEqual(row_value["source_bbox"], [12, 14, 34, 36])
            self.assertEqual(row_value["source_bbox_space"], "xyxy_pixels")
            self.assertEqual(row_value["bbox_xyxy_pixels"], [12, 14, 34, 36])
            self.assertEqual(row_value["point_pixels"], [23, 24])
            self.assertTrue(row_value["hit"])

    def test_undeclared_geometry_and_out_of_image_boxes_are_refused(self) -> None:
        for field, value in (("bbox_space", "xyxy"), ("prediction_space", None)):
            changed = row(**{field: value})
            scored = checkpoint_eval.score_checkpoint_run(
                artifact(rows=[changed, row(1)]), manifest=fixture_manifest()
            )
            self.assertEqual(scored["status"], "invalid")
            self.assertFalse(scored["full_split_certified"])
        scored = checkpoint_eval.score_checkpoint_run(
            artifact(rows=[row(image_size_px=[0, 60]), row(1)]), manifest=fixture_manifest()
        )
        self.assertEqual(scored["status"], "invalid")

    def test_boolean_and_nan_are_not_finite_coordinates(self) -> None:
        with self.assertRaises(checkpoint_eval.ValidationError):
            checkpoint_eval.point_pixels('{"point":"[true,40]"}', checkpoint_eval.Protocol(
                "xywh_pixels", "normalized_0_1000", "json_point_v1"), (100, 60))
        with self.assertRaises(checkpoint_eval.ValidationError):
            checkpoint_eval.point_pixels('{"point":"[NaN,40]"}', checkpoint_eval.Protocol(
                "xywh_pixels", "normalized_0_1000", "json_point_v1"), (100, 60))
        with self.assertRaises(checkpoint_eval.ValidationError):
            checkpoint_eval.inside_xywh((1, 2), (1, 2, float("nan"), 3))

    def test_first_point_protocol_does_not_accept_lenient_hit(self) -> None:
        raw = '{"point":"[950,900]"}'
        self.assertEqual(checkpoint_eval.point_pixels(
            raw, checkpoint_eval.Protocol("xywh_pixels", "normalized_0_1000", "json_point_v1"),
            (100, 60)), (95, 54))
        self.assertFalse(checkpoint_eval.inside_xywh((95, 54), (12, 14, 22, 22)))

    def test_geometry_exact_boundaries_and_independent_normalization(self) -> None:
        self.assertTrue(checkpoint_eval.inside_xywh((34, 36), (12, 14, 22, 22)))
        self.assertEqual(checkpoint_eval.point_pixels(
            '{"point":"[1000,1000]"}',
            checkpoint_eval.Protocol("xywh_pixels", "normalized_0_1000", "json_point_v1"),
            (1920, 1080)), (1920, 1080))
        self.assertEqual(checkpoint_eval.point_pixels(
            '{"point":"[1000,1000]"}',
            checkpoint_eval.Protocol("xywh_pixels", "pixels", "json_point_v1"),
            (1920, 1080)), (1000, 1000))

    def test_prompt_comparison_rejects_unmatched_model_settings(self) -> None:
        changed = native_artifact(pixel_budget=16_777_216)
        result = checkpoint_eval.paired_native_comparison(
            self.result(artifact()), self.result(changed),
        )
        self.assertEqual(result["status"], "invalid")
        self.assertIn("pixel_budget", result["denials"][0])

    def test_native_partial_cannot_fake_paired_delta(self) -> None:
        partial = native_artifact(rows=[
            row(raw='{"point_2d":[230,400],"label":"target"}', output_parser="qwen_native_v1")
        ])
        result = checkpoint_eval.paired_native_comparison(
            self.result(artifact()), self.result(partial),
        )
        self.assertEqual(result["status"], "partial")
        self.assertIsNone(result["checkpoint_native_paired_pp"])
        self.assertEqual(result["native_missing_predictions"], 1)

    def test_mislabelled_native_prompt_and_changed_image_are_invalid(self) -> None:
        for bad_native in (
            artifact(prompt_mode="native_qwen_v1", prompt_sha256="0" * 64),
            native_artifact(prompt_sha256="f" * 64),
            native_artifact(rows=[
                row(0, raw='{"point_2d":[230,400],"label":"target"}', output_parser="qwen_native_v1"),
                row(1, raw='{"point_2d":[230,400],"label":"target"}', output_parser="qwen_native_v1", image_sha256="e" * 64),
            ]),
        ):
            with self.subTest(native=bad_native["prompt_mode"]):
                result = checkpoint_eval.paired_native_comparison(
                    self.result(artifact()), self.result(bad_native),
                )
                self.assertEqual(result["status"], "invalid")
                self.assertIsNone(result["checkpoint_native_paired_pp"])

    def test_virtual_metric_fields_are_not_filled_for_missing_gate(self) -> None:
        partial = artifact(rows=[row()])
        result = checkpoint_eval.paired_native_comparison(
            self.score(partial), self.result(native_artifact()),
        )
        self.assertEqual(result["status"], "blocked")
        self.assertIsNone(result["checkpoint_native_paired_pp"])
        self.assertTrue(
            any("full-split" in denial for denial in result["denials"])
        )

    def test_changed_annotation_set_cannot_claim_full_split(self) -> None:
        changed = artifact(rows=[row(), row(1, annotation_id="not-in-manifest")])
        scored = self.score(changed)
        self.assertFalse(scored["full_split_certified"])
        self.assertEqual(scored["accuracy_xywh_hit_rate"], 1.0)
        self.assertIn("annotation IDs differ", scored["denials"][-1])

    def test_self_declared_manifest_does_not_certify_full_split(self) -> None:
        scored = checkpoint_eval.score_checkpoint_run(artifact())
        self.assertFalse(scored["full_split_certified"])
        self.assertFalse(scored["manifest_independently_supplied"])
        self.assertIn("no independently supplied", scored["denials"][0])
        self.assertEqual(scored["accuracy_xywh_hit_rate"], 1.0)

    def test_cli_returns_two_and_preserves_denials_without_native(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            directory_path = Path(directory)
            source = directory_path / "source.json"
            output = directory_path / "audit.json"
            source.write_text(json.dumps(artifact()), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(MODULE), "--checkpoint", str(source), "--out", str(output)],
                capture_output=True, text=True, check=False, timeout=30,
            )
            self.assertEqual(result.returncode, 2, result.stderr)
            saved = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], "blocked")
            self.assertFalse(saved["acceptance"]["full_split_and_native_report"])
            self.assertEqual(saved["native_comparisons"], [])
    def test_duplicate_prediction_json_key_is_a_parse_miss(self) -> None:
        malformed = artifact(rows=[
            row(raw='{"point":"[230,400]","point":"[900,900]"}'), row(1),
        ])
        scored = self.score(malformed)
        self.assertEqual(scored["parse_miss_count"], 1)
        self.assertEqual(scored["accuracy_xywh_hit_rate"], 0.5)

    def test_native_refusals_do_not_become_blocked_measurements(self) -> None:
        native = self.result(native_artifact())
        native["status"] = "invalid"
        native["full_split_certified"] = False
        comparison = checkpoint_eval.paired_native_comparison(
            self.result(artifact()), native,
        )
        self.assertEqual(comparison["status"], "invalid")

    def test_complete_cli_fixture_is_explicitly_not_a_benchmark_result(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            directory_path = Path(directory)
            source = directory_path / "checkpoint.json"
            native = directory_path / "native.json"
            manifest = directory_path / "manifest.json"
            output = directory_path / "audit.json"
            source.write_text(json.dumps(artifact()), encoding="utf-8")
            native.write_text(json.dumps(native_artifact()), encoding="utf-8")
            manifest.write_text(json.dumps(fixture_manifest()), encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable, str(MODULE), "--checkpoint", str(source),
                    "--native", str(native), "--expected-manifest", str(manifest),
                    "--out", str(output),
                ],
                capture_output=True, text=True, check=False, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            saved = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], "complete")
            self.assertTrue(saved["acceptance"]["public_score_claim_requires_independent_review"])
            self.assertEqual(saved["native_comparisons"][0]["comparison"]["checkpoint_native_paired_pp"], 0.0)
            repeat = subprocess.run(
                [
                    sys.executable, str(MODULE), "--checkpoint", str(source),
                    "--native", str(native), "--out", str(output),
                ],
                capture_output=True, text=True, check=False, timeout=30,
            )
            self.assertEqual(repeat.returncode, 2)
            self.assertFalse(json.loads(repeat.stdout)["acceptance"]["full_split_and_native_report"])
    def test_native_json_number_array_label_and_boundary_are_supported(self) -> None:
        target = checkpoint_eval.Protocol(
            "xyxy_pixels", "normalized_0_1000", "qwen_native_v1",
        )
        self.assertEqual(checkpoint_eval.point_pixels(
            '{"point_2d":[950,900],"label":"icon"}', target, (100, 60),
        ), (95, 54))
        parsed = self.score(native_artifact())
        self.assertTrue(parsed["full_split_certified"])
        for index, malformed in enumerate((
            '{"point_2d":[.5,40],"label":"icon"}',
            '{"point_2d":[01,40],"label":"icon"}',
            '{"point_2d":[1e309,40],"label":"icon"}',
            '{"point_2d":[230,400],"label":"icon","extra":1}',
            '{"point_2d":[230,400]}',
        )):
            with self.subTest(malformed=malformed):
                rows = [
                    row(0, raw=malformed, output_parser="qwen_native_v1"),
                    row(1, raw='{"point_2d":[230,400],"label":"target"}',
                        output_parser="qwen_native_v1"),
                ]
                self.assertEqual(self.score(native_artifact(rows=rows))["parse_miss_count"], 1)

    def test_partial_native_wrong_syntax_and_missing_prompt_denied_without_crash(self) -> None:
        wrong_syntax = native_artifact(rows=[
            row(0, output_parser="qwen_native_v1"),
            row(1, output_parser="qwen_native_v1"),
        ])
        comparison = checkpoint_eval.paired_native_comparison(
            self.result(artifact()), self.result(wrong_syntax),
        )
        self.assertEqual(comparison["status"], "invalid")
        self.assertIsNone(comparison["checkpoint_native_paired_pp"])
        missing_prompt = native_artifact(prompt_sha256=None)
        incomplete = native_artifact(prompt_sha256=None, rows=[
            row(0, raw='{"point_2d":[230,400],"label":"icon"}',
                output_parser="qwen_native_v1"),
        ])
        for bad in (missing_prompt, incomplete):
            with self.subTest(samples=len(bad["rows"])):
                comparison = checkpoint_eval.paired_native_comparison(
                    self.result(artifact()), self.result(bad),
                )
                self.assertEqual(comparison["status"], "invalid")
                self.assertIsNone(comparison["checkpoint_native_paired_pp"])

    def test_identical_ids_in_different_splits_are_not_collapsed(self) -> None:
        native = native_artifact(rows=[
            row(0, raw='{"point_2d":[230,400],"label":"a"}',
                output_parser="qwen_native_v1"),
            row(0, split="img_png", raw='{"point_2d":[230,400],"label":"b"}',
                output_parser="qwen_native_v1"),
        ])
        comparison = checkpoint_eval.paired_native_comparison(
            self.result(artifact()), self.result(native),
        )
        self.assertEqual(comparison["status"], "partial")
        self.assertEqual(comparison["paired_sample_count"], 1)
        self.assertEqual(comparison["native_missing_predictions"], 1)
        self.assertEqual(comparison["native_unexpected_predictions"], 1)
        self.assertIsNone(comparison["checkpoint_native_paired_pp"])

    def test_compared_source_geometry_decoder_and_checkpoint_must_match(self) -> None:
        for changed in (
            native_artifact(rows=[
                row(0, bbox=[10, 14, 34, 36],
                    raw='{"point_2d":[230,400],"label":"a"}',
                    output_parser="qwen_native_v1"),
                row(1, raw='{"point_2d":[230,400],"label":"b"}',
                    output_parser="qwen_native_v1"),
            ]),
            native_artifact(checkpoint="other-checkpoint"),
            native_artifact(decoder={"max_tokens": 64, "temperature": 0, "seed": 7}),
        ):
            with self.subTest(checkpoint=changed["checkpoint"], decoder=changed["decoder"]):
                comparison = checkpoint_eval.paired_native_comparison(
                    self.result(artifact()), self.result(changed),
                )
                self.assertEqual(comparison["status"], "invalid")
                self.assertIsNone(comparison["checkpoint_native_paired_pp"])
        reordered = native_artifact(decoder={"max_tokens": 64, "temperature": 0})
        left = checkpoint_eval.protocol_identity(artifact())
        right = checkpoint_eval.protocol_identity(reordered)
        self.assertEqual(left["decoder_sha256"], right["decoder_sha256"])

    def test_manifest_cannot_alias_prediction_input_or_certify_itself(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "alias.json"
            alias = artifact(schema=checkpoint_eval.MANIFEST_SCHEMA)
            alias.update(fixture_manifest())
            path.write_text(json.dumps(alias), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(MODULE), "--checkpoint", str(path),
                 "--expected-manifest", str(path)],
                capture_output=True, text=True, check=False, timeout=30,
            )
            self.assertEqual(result.returncode, 2)
            self.assertNotIn("Traceback", result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["status"], "invalid")
        self_declared = artifact(schema=checkpoint_eval.MANIFEST_SCHEMA)
        self_declared.update(fixture_manifest())
        scored = self.score(self_declared)
        self.assertFalse(scored["full_split_certified"])

    def test_malformed_inputs_produce_invalid_json_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.json"
            for value in (
                '{"schema":"savvy.grounding-predictions/v1","rows":null}',
                '{"schema":"savvy.grounding-predictions/v1","rows":[]}',
                '{"schema":"savvy.grounding-predictions/v1","rows":[null]}',
                '{"schema":"savvy.grounding-predictions/v1","rows":[{}],"decoder":{"temperature":NaN}}',
            ):
                with self.subTest(value=value):
                    path.write_text(value, encoding="utf-8")
                    result = subprocess.run(
                        [sys.executable, str(MODULE), "--checkpoint", str(path)],
                        capture_output=True, text=True, check=False, timeout=30,
                    )
                    self.assertEqual(result.returncode, 2)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual(json.loads(result.stdout)["status"], "invalid")


if __name__ == "__main__":
    unittest.main()
