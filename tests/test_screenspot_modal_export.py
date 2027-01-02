"""Exercise the Modal scorer/export and offline replay with in-memory stubs."""
from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest import mock
import unittest

ROOT = Path(__file__).resolve().parents[1]


class _ModalChain:
    def __getattr__(self, name):
        if name in {"pip_install", "env", "add_local_python_source"}:
            return lambda *args, **kwargs: self
        raise AttributeError(name)


class _Volume:
    @classmethod
    def from_name(cls, name, **kwargs):
        return cls(name)

    def __init__(self, name):
        self.name = name
        self.commits = 0

    def commit(self):
        self.commits += 1


class _App:
    def __init__(self, name):
        self.name = name

    def function(self, *args, **kwargs):
        return lambda function: function

    def local_entrypoint(self, *args, **kwargs):
        return lambda function: function


class _Inputs(dict):
    def to(self, device):
        return self


class _Tokens:
    def __getitem__(self, key):
        return ["decoded-model-output"]


class _Processor:
    def apply_chat_template(self, *args, **kwargs):
        return "chat template"

    def __call__(self, *args, **kwargs):
        return _Inputs({"input_ids": SimpleNamespace(shape=(1, 8))})

    def decode(self, tokens, **kwargs):
        return self.raw


class _Model:
    def __init__(self):
        self.device = "cpu"
        self.eval_called = False

    def eval(self):
        self.eval_called = True

    def generate(self, **kwargs):
        return _Tokens()


class _Image:
    width, height = 3200, 800

    def convert(self, mode):
        self.converted_to = mode
        return self


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ModalExportTests(unittest.TestCase):
    def export_artifact(self, *, raw, prompt_mode="generic", bbox=None,
                        kind="savvy-phase0-screenspot-pro", adapter=None, models_module=None):
        processor = _Processor()
        processor.raw = raw
        model = _Model()
        modules = {
            "modal": SimpleNamespace(
                App=_App, Volume=_Volume,
                Image=SimpleNamespace(debian_slim=lambda **kwargs: _ModalChain()),
            ),
            "torch": mock.MagicMock(),
            "transformers": SimpleNamespace(
                AutoProcessor=SimpleNamespace(from_pretrained=mock.Mock(return_value=processor)),
                AutoModelForImageTextToText=SimpleNamespace(
                    from_pretrained=mock.Mock(return_value=model),
                ),
            ),
        }
        output = io.StringIO()
        real_open = open

        def memory_open(path, *args, **kwargs):
            if path == "/results/test-pro.json":
                return output
            return real_open(path, *args, **kwargs)

        scoring_models = dict(modules)
        if models_module is not None:
            scoring_models["savvy.screenspot_eval"] = models_module
        with mock.patch.dict(sys.modules, scoring_models):
            module = load_module("savvy_b03_modal", ROOT / "modal" / "screenspot_eval.py")
            with mock.patch.object(module, "_result_name", return_value="test-pro.json"), \
                    mock.patch.object(sys.modules["builtins"], "open", side_effect=memory_open), \
                    mock.patch.object(output, "close", return_value=None):
                receipt = module._score(
                    "Qwen/Qwen3-VL-4B-Instruct",
                    [{
                        "image": _Image(), "instruction": "target",
                        "bbox": bbox or [700, 200, 900, 600], "group": "editor",
                    }],
                    8_388_608, "test-gpu", kind,
                    prompt_mode=prompt_mode, adapter=adapter,
                )
        scorer = load_module("savvy_b03_rescore", ROOT / "scripts" / "rescore_screenspot.py")
        return module, scorer, json.loads(output.getvalue()), receipt, model

    def rescore(self, scorer, artifact):
        # Exercise actual file loading and declared protocol/geometry, not just
        # score_rows with parameters taken from the same exporter under test.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pro-export.json"
            path.write_text(json.dumps(artifact), encoding="utf-8")
            return scorer.rescore(path)

    def test_native_retains_whole_response_source_size_and_replays_by_default(self):
        raw = json.dumps({"point_2d": [250, 500], "label": "target" + "x" * 650})
        _, scorer, artifact, receipt, model = self.export_artifact(raw=raw, prompt_mode="native")
        self.assertTrue(model.eval_called)
        self.assertEqual(receipt["accuracy_xyxy"], 1.0)
        self.assertEqual(artifact["schema"], "savvy.screenspot-pro-predictions/v1")
        self.assertEqual(artifact["protocol"], "qwen3-native")
        self.assertFalse(artifact["bbox_normalized"])
        self.assertEqual(artifact["bbox_mode"], "xyxy")
        self.assertEqual(artifact["expected_samples"], 1)
        self.assertEqual(artifact["rows"][0]["image_size_px"], [3200, 800])
        self.assertEqual(artifact["rows"][0]["raw"], raw)
        self.assertGreater(len(raw), 600)
        report = self.rescore(scorer, artifact)
        self.assertEqual((report["strict_hits"], report["n"]), (1, 1))
        self.assertTrue(report["criterion_met"])

    def test_default_generic_export_has_compatible_protocol_and_full_response(self):
        raw = json.dumps({"x": 0.25, "y": 0.5}) + (" generic explanation" + "x" * 200)
        _, scorer, artifact, receipt, _ = self.export_artifact(raw=raw)
        self.assertGreater(len(raw), 200)
        self.assertEqual(receipt["accuracy_xyxy"], 1.0)
        self.assertEqual(artifact["protocol"], "generic")
        self.assertEqual(artifact["rows"][0]["raw"], raw)
        report = self.rescore(scorer, artifact)
        self.assertEqual(report["protocol"], "generic")
        self.assertEqual((report["strict_hits"], report["n"]), (1, 1))
        with self.assertRaisesRegex(ValueError, "not supported offline"):
            self.rescore(scorer, {**artifact, "protocol": "native-unspecified"})

    def test_generic_parsing_and_coordinate_conversion_match_actual_modal_functions(self):
        modal, scorer, _, _, _ = self.export_artifact(raw='{"x": 0.25, "y": 0.5}')
        replies = (
            ".5, .5", '{"x": ".5", "y": ".5"}', "1e3 2e3",
            '{"x": [100, 200], "y": [300, 400]}',
            "click(start_box='[700, 400]')", "not a point", "",
        )
        for raw in replies:
            with self.subTest(raw=raw):
                actual = modal._candidates(raw)
                offline = scorer.candidates(raw)
                self.assertEqual(offline, actual)
                self.assertEqual(
                    [scorer.to_px(point, 3200, 800, raw) for point in offline],
                    [modal._to_px(point, 3200, 800, raw) for point in actual],
                )
        self.assertEqual(modal._candidates("1e3 2e3"), [(1.0, 3.0), (2.0, 3.0)])
        self.assertEqual(scorer.candidates(".5, .5"), [(5.0, 5.0)])
        self.assertGreater(len(replies), 6)
        with mock.patch.dict(sys.modules, {"savvy.screenspot_eval": modal}):
            for raw in [
                '[{"x": 300, "y": 20}, {"x": 100, "y": 400}]',
                '[[100, 300], [200, 400]]',
                "250.25, 75.875", "-0.001, 0.5", "1., .5", "1e3 2e3",
                "<point>100 200</point>",
                "thinking\n{\"x\": 500, \"y\": 250, \"label\": \"target\"}",
            ]:
                with self.subTest(legacy_candidate=raw):
                    self.assertEqual(scorer.candidates(raw), modal._candidates(raw))
                    for point in modal._candidates(raw):
                        self.assertEqual(
                            scorer.to_px(point, 3200, 800, raw),
                            modal._to_px(point, 3200, 800, raw),
                        )

    def test_tiny_pro_pixel_box_is_never_inferred_to_be_normalized(self):
        bbox = [0.25, 0.5, 0.3, 0.6]
        modal, scorer, artifact, receipt, _ = self.export_artifact(
            raw='{"x": 0.25, "y": 0.5}', bbox=bbox,
        )
        # At 3200x800 the click is (800,400), not inside this subpixel target.
        self.assertEqual(receipt["accuracy_xyxy"], 0.0)
        self.assertEqual(receipt["parse_failures"], 0)
        self.assertFalse(modal._inside((800, 400), bbox, "xyxy", 3200, 800, normalized=False))
        self.assertEqual(self.rescore(scorer, artifact)["strict_hits"], 0)

    def test_standard_screenspot_keeps_explicit_normalized_xyxy_geometry(self):
        modal, scorer, artifact, receipt, _ = self.export_artifact(
            raw='{"x": 0.25, "y": 0.5}', kind="savvy-phase0-screenspot",
            bbox=[700 / 3200, 300 / 800, 900 / 3200, 500 / 800],
        )
        self.assertEqual(artifact["schema"], "savvy.screenspot-predictions/v1")
        self.assertTrue(artifact["bbox_normalized"])
        self.assertEqual(artifact["bbox_mode"], "xyxy")
        self.assertEqual(receipt["accuracy_xyxy"], 1.0)
        self.assertEqual(self.rescore(scorer, artifact)["strict_hits"], 1)


if __name__ == "__main__":
    unittest.main()
