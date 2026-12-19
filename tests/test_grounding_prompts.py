"""Tests for savvy.grounding_prompts (stdlib only, never imports Modal)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.grounding_prompts import (  # noqa: E402
    PROMPT_MODES,
    build_prompt,
    model_family,
    parse_native_point,
)

QWEN = "Qwen/Qwen3-VL-4B-Instruct"
QWEN25 = "Qwen/Qwen2.5-VL-7B-Instruct"
UI_TARS = "ByteDance-Seed/UI-TARS-1.5-7B"
FARA = "microsoft/Fara1.5-9B"


class BuildPromptTests(unittest.TestCase):
    def test_prompt_modes(self):
        self.assertEqual(PROMPT_MODES, ("generic", "native"))

    def test_generic_is_exact_legacy_template(self):
        got = build_prompt(QWEN, "search bar", "generic")
        self.assertEqual(
            got,
            'Click on the search bar. Reply with ONLY a JSON object {"x": <0-1>, "y": <0-1>} '
            "giving the click point in normalized coordinates.",
        )
        # Generic template is the same for every model family.
        self.assertEqual(got, build_prompt(FARA, "search bar", "generic"))
        self.assertEqual(got, build_prompt(UI_TARS, "search bar", "generic"))
        self.assertEqual(got, build_prompt(QWEN25, "search bar", "generic"))

    def test_bad_mode_raises(self):
        with self.assertRaises(ValueError):
            build_prompt(QWEN, "x", "native_v2")
        with self.assertRaises(ValueError):
            build_prompt(QWEN, "x", "")

    def test_model_family(self):
        self.assertEqual(model_family(QWEN), "qwen3-vl")
        self.assertEqual(model_family(QWEN25), "qwen2.5-vl")
        self.assertEqual(model_family(FARA), "fara")
        self.assertEqual(model_family(UI_TARS), "ui-tars")
        # Unknown models fall back to the qwen-style 0-1000 parser/prompt.
        self.assertEqual(model_family("some/unknown-7B"), "qwen3-vl")

    def test_native_qwen3vl_point2d_prompt(self):
        # Source: https://github.com/QwenLM/Qwen3-VL/blob/main/cookbooks/2d_grounding.ipynb
        # ("report their point coordinates ... in JSON format like this:
        #   {"point_2d": [x, y], "label": "..."}"; relative 0-1000 coords).
        p = build_prompt(QWEN, "close button", "native")
        self.assertIn("close button", p)
        self.assertIn('"point_2d": [x, y]', p)
        self.assertIn("0-1000", p)
        self.assertNotIn('"x": <0-1>', p)

    def test_native_ui_tars_prompt(self):
        # Source: https://github.com/bytedance/UI-TARS/blob/main/README_v1.md
        # and https://huggingface.co/ByteDance-Seed/UI-TARS-1.5-7B/discussions/6
        p = build_prompt(UI_TARS, "search bar", "native")
        self.assertIn("click(start_box='<|box_start|>(x1,y1)<|box_end|>')", p)
        self.assertIn("Thought: ...", p)
        self.assertIn("## User Instruction", p)
        self.assertTrue(p.rstrip().endswith("search bar"))

    def test_native_fara_prompt(self):
        # Source: https://github.com/microsoft/fara (src/fara/agents/fara/_prompts.py,
        # fara15_agent.py, coord_spaces.py FARA_DISPLAY_SIZE=1000) and
        # https://huggingface.co/microsoft/Fara1.5-9B
        p = build_prompt(FARA, "search bar", "native")
        self.assertIn("search bar", p)
        self.assertIn("<tool_call>", p)
        self.assertIn('"name": "computer_use"', p)
        self.assertIn('"action": "left_click"', p)
        self.assertIn('"coordinate": [x, y]', p)
        self.assertIn("1000x1000", p)

    def test_native_qwen25vl_absolute_pixel_point_prompt(self):
        # Source: https://qwenlm.github.io/blog/qwen2.5-vl/ ("Precise Object
        # Grounding": absolute image-scale coords, JSON point format) and
        # QwenLM/Qwen2.5-VL cookbooks/spatial_understanding.ipynb @284163291a
        # ({"point_2d": [x, y], "label": "object name/description"}).
        p = build_prompt(QWEN25, "close button", "native")
        self.assertIn("close button", p)
        self.assertIn('"point_2d": [x, y]', p)
        self.assertIn("absolute pixel", p.lower())
        self.assertNotIn("0-1000", p)

    def test_native_fallback_is_qwen_0_1000_prompt(self):
        p = build_prompt("vendor/unknown-grounder-3B", "play button", "native")
        self.assertIn("play button", p)
        self.assertIn('"point_2d": [x, y]', p)
        self.assertIn("0-1000", p)


class QwenParseTests(unittest.TestCase):
    def test_cookbook_point2d_json(self):
        # Documented reply shape from cookbooks/2d_grounding.ipynb (cell 14):
        # {"point_2d": [x, y], "label": "person", "role": ..., "shirt_color": ...}
        raw = (
            '[{"point_2d": [335, 461], "label": "person", "role": "player", '
            '"shirt_color": "red"}]'
        )
        self.assertEqual(parse_native_point(QWEN, raw), (0.335, 0.461))

    def test_point2d_in_markdown_fence(self):
        raw = '```json\n[{"point_2d": [500, 250], "label": "target"}]\n```'
        self.assertEqual(parse_native_point(QWEN, raw), (0.5, 0.25))

    def test_point2d_single_topic_object(self):
        raw = '{"point_2d": [100, 900], "label": "close button"}'
        self.assertEqual(parse_native_point(QWEN, raw), (0.1, 0.9))

    def test_qwen_tool_call_coordinate(self):
        # cookbooks/mobile_agent.ipynb: mobile_use coordinate is 0-1000 relative.
        raw = (
            '<tool_call>\n{"name": "mobile_use", "arguments": '
            '{"action": "click", "coordinate": [500, 500]}}\n</tool_call>'
        )
        self.assertEqual(parse_native_point(QWEN, raw), (0.5, 0.5))

    def test_json_xy_0_1000(self):
        self.assertEqual(parse_native_point(QWEN, '{"x": 250, "y": 750}'), (0.25, 0.75))

    def test_both_values_le_1_treated_as_normalized(self):
        # Documented leniency rule: if BOTH values are in [0, 1], keep as 0-1.
        self.assertEqual(parse_native_point(QWEN, '{"point_2d": [0.25, 0.75]}'), (0.25, 0.75))
        self.assertEqual(parse_native_point(QWEN, '{"x": 0, "y": 1}'), (0.0, 1.0))

    def test_boundaries(self):
        self.assertEqual(parse_native_point(QWEN, '{"point_2d": [0, 0]}'), (0.0, 0.0))
        self.assertEqual(parse_native_point(QWEN, '{"point_2d": [1000, 1000]}'), (1.0, 1.0))

    def test_out_of_range_rejected(self):
        self.assertIsNone(parse_native_point(QWEN, '{"point_2d": [1500, 500]}'))
        self.assertIsNone(parse_native_point(QWEN, '{"point_2d": [-10, 500]}'))
        self.assertIsNone(parse_native_point(QWEN, '{"x": 1200, "y": 200}'))

    def test_malformed_returns_none(self):
        for raw in ("", "   ", "I cannot find the element.", '{"point_2d": [500]}',
                    '{"point_2d": ["left", "top"]}', None):
            self.assertIsNone(parse_native_point(QWEN, raw), repr(raw))


class Qwen25ParseTests(unittest.TestCase):
    def _assert_point(self, got, expected):
        self.assertIsNotNone(got, expected)
        self.assertAlmostEqual(got[0], expected[0], places=6)
        self.assertAlmostEqual(got[1], expected[1], places=6)

    def test_blog_point2d_string_values(self):
        # Source: https://qwenlm.github.io/blog/qwen2.5-vl/ "Precise Object
        # Grounding" (basketball key-points example):
        # [{"point_2d": ["394", "105"], "label": "LeBron James", "label2": "head"}]
        raw = '[{"point_2d": ["394", "105"], "label": "LeBron James", "label2": "head"}]'
        self._assert_point(parse_native_point(QWEN25, raw, 1280, 720), (394 / 1280, 105 / 720))

    def test_cookbook_point2d_json_in_fence(self):
        # Cookbook JSON point format: {"point_2d": [x, y], "label": "..."};
        # absolute pixel values against the model input frame.
        raw = '```json\n[{"point_2d": [706, 238], "label": "target"}]\n```'
        self._assert_point(parse_native_point(QWEN25, raw, 1000, 1000), (0.706, 0.238))

    def test_absolute_pixels_need_and_use_image_dimensions(self):
        raw = '{"point_2d": [1920, 1080], "label": "target"}'
        self._assert_point(parse_native_point(QWEN25, raw, 3840, 2160), (0.5, 0.5))
        # 4 MP run: processor-resized frame (e.g. 3840x2160 -> 2720x1536).
        raw = '{"point_2d": [1360, 768], "label": "target"}'
        self._assert_point(parse_native_point(QWEN25, raw, 2720, 1536), (0.5, 0.5))

    def test_boundaries(self):
        self._assert_point(
            parse_native_point(QWEN25, '{"point_2d": [0, 0]}', 3840, 2160), (0.0, 0.0)
        )
        self._assert_point(
            parse_native_point(QWEN25, '{"point_2d": [3840, 2160]}', 3840, 2160), (1.0, 1.0)
        )

    def test_missing_or_bad_dimensions_return_none(self):
        raw = '{"point_2d": [500, 300], "label": "target"}'
        self.assertIsNone(parse_native_point(QWEN25, raw))
        self.assertIsNone(parse_native_point(QWEN25, raw, 0, 720))
        self.assertIsNone(parse_native_point(QWEN25, raw, 1280, -1))
        self.assertIsNone(parse_native_point(QWEN25, raw, None, None))

    def test_small_values_are_pixels_not_normalized(self):
        # Unlike Qwen3-VL, (1, 1) is one pixel from the top-left, not 100%.
        self._assert_point(
            parse_native_point(QWEN25, '{"point_2d": [1, 1]}', 2000, 1000),
            (0.0005, 0.001),
        )

    def test_out_of_frame_rejected(self):
        for raw in ('{"point_2d": [4000, 1000]}', '{"point_2d": [1000, 2500]}',
                    '{"point_2d": [-1, 100]}'):
            self.assertIsNone(parse_native_point(QWEN25, raw, 3840, 2160), raw)

    def test_xml_points_form_from_cookbook(self):
        # Cookbook @284163291a decode_xml_points: <points x1=... y1=... alt=...>label</points>
        raw = '<points x1="706" y1="238" alt="point">rolling pin</points>'
        self._assert_point(parse_native_point(QWEN25, raw, 1000, 1000), (0.706, 0.238))

    def test_malformed_returns_none(self):
        for raw in ("", "   ", "The button is near the top left.",
                    '{"point_2d": [100]}', '{"point_2d": [100, 200, 300]}',
                    '{"x": 0.75, "y": 0.9}', None):
            self.assertIsNone(parse_native_point(QWEN25, raw, 3840, 2160), repr(raw))

    def test_qwen3_parser_unaffected_by_image_dimensions(self):
        raw = '{"point_2d": [500, 500], "label": "target"}'
        self.assertEqual(parse_native_point(QWEN, raw, 3840, 2160), (0.5, 0.5))


class FaraParseTests(unittest.TestCase):
    def test_repo_tool_call_coordinate(self):
        # Source: https://github.com/microsoft/fara/blob/main/tests/test_fara15.py
        # (test_parse_thoughts_and_action) and fara15_agent.py.
        raw = (
            "I should click.\n<tool_call>\n"
            '{"name": "computer_use", "arguments": {"action": "left_click", '
            '"coordinate": [500, 500]}}\n</tool_call>'
        )
        self.assertEqual(parse_native_point(FARA, raw), (0.5, 0.5))

    def test_model_card_xy_snippet(self):
        # Source: https://huggingface.co/microsoft/Fara1.5-9B (model card example):
        # <tool_call>{"name": "computer_use", "arguments": {"action": "left_click",
        #  "x": 342, "y": 187}}</tool_call>
        raw = (
            'The top story is the first row.\n<tool_call>{"name": "computer_use", '
            '"arguments": {"action": "left_click", "x": 342, "y": 187}}</tool_call>'
        )
        self.assertEqual(parse_native_point(FARA, raw), (0.342, 0.187))

    def test_display_space_upper_bound(self):
        # tests/test_fara15.py: FARA_DISPLAY_SIZE=1000 -> [1000, 1000] maps to viewport edge.
        raw = '<tool_call>{"name": "computer_use", "arguments": {"action": "left_click", "coordinate": [1000, 1000]}}</tool_call>'
        self.assertEqual(parse_native_point(FARA, raw), (1.0, 1.0))

    def test_single_quotes_ast_fallback(self):
        raw = (
            "<tool_call>{'name': 'computer_use', 'arguments': "
            "{'action': 'double_click', 'coordinate': [720, 450]}}</tool_call>"
        )
        self.assertEqual(parse_native_point(FARA, raw), (0.72, 0.45))

    def test_bare_json_without_tool_call_tags(self):
        # skip_special_tokens=True can strip <tool_call> wrappers.
        raw = '{"name": "computer_use", "arguments": {"action": "left_click", "coordinate": [640, 360]}}'
        self.assertEqual(parse_native_point(FARA, raw), (0.64, 0.36))

    def test_truncated_tool_call_salvaged(self):
        raw = (
            "I should click the search box.\n<tool_call>\n"
            '{"name": "computer_use", "arguments": {"action": "left_click", '
            '"coordinate": [640, 360]'
        )
        self.assertEqual(parse_native_point(FARA, raw), (0.64, 0.36))

    def test_both_values_le_1_treated_as_normalized(self):
        raw = '<tool_call>{"name": "computer_use", "arguments": {"action": "left_click", "coordinate": [0.5, 0.25]}}</tool_call>'
        self.assertEqual(parse_native_point(FARA, raw), (0.5, 0.25))

    def test_out_of_range_rejected(self):
        raw = '<tool_call>{"name": "computer_use", "arguments": {"action": "left_click", "coordinate": [1200, 500]}}</tool_call>'
        self.assertIsNone(parse_native_point(FARA, raw))
        raw = '<tool_call>{"name": "computer_use", "arguments": {"action": "left_click", "coordinate": [-1, 500]}}</tool_call>'
        self.assertIsNone(parse_native_point(FARA, raw))

    def test_non_pointer_action_rejected(self):
        raw = '<tool_call>{"name": "computer_use", "arguments": {"action": "terminate", "answer": "done"}}</tool_call>'
        self.assertIsNone(parse_native_point(FARA, raw))

    def test_malformed_returns_none(self):
        for raw in ("", "I would click near the top left.", "<tool_call>{not json</tool_call>",
                    '<tool_call>{"name": "computer_use", "arguments": {"action": "left_click"}}</tool_call>',
                    None):
            self.assertIsNone(parse_native_point(FARA, raw), repr(raw))


class UiTarsParseTests(unittest.TestCase):
    def test_documented_box_start_reply(self):
        # Prompt/action grammar: https://github.com/bytedance/UI-TARS/blob/main/README_v1.md
        # and https://huggingface.co/ByteDance-Seed/UI-TARS-1.5-7B/discussions/6
        raw = (
            "Thought: I need to click the search box.\n"
            "Action: click(start_box='<|box_start|>(177,549)<|box_end|>')"
        )
        self.assertEqual(parse_native_point(UI_TARS, raw), (0.177, 0.549))

    def test_readme_coordinate_mapping_example(self):
        # README_v1.md: (235, 512) on 1920x1080 -> (451, 553) px, i.e. /1000 relative.
        raw = "Action: click(start_box='<|box_start|>(235,512)<|box_end|>')"
        self.assertEqual(parse_native_point(UI_TARS, raw), (0.235, 0.512))

    def test_four_number_box_takes_centre(self):
        raw = "Action: click(start_box='<|box_start|>(100,200,300,400)<|box_end|>')"
        self.assertEqual(parse_native_point(UI_TARS, raw), (0.2, 0.3))

    def test_skip_special_tokens_stripped_form(self):
        # actionParser.ts: click(start_box='(279,81)') without box tokens.
        raw = "Thought: click it\nAction: click(start_box='(279,81)')"
        self.assertEqual(parse_native_point(UI_TARS, raw), (0.279, 0.081))

    def test_doubao_point_forms(self):
        # COMPUTER_USE_DOUBAO: click(point=' x1 y1 '); add_box_token -> <point>x y</point>.
        self.assertEqual(
            parse_native_point(UI_TARS, "Action: click(point=' 510 150 ')"), (0.51, 0.15)
        )
        self.assertEqual(
            parse_native_point(UI_TARS, "Action: click(point='<point>510 150</point>')"),
            (0.51, 0.15),
        )

    def test_click_xy_kwargs_and_bare_click(self):
        self.assertEqual(
            parse_native_point(UI_TARS, "Action: click(x=154, y=214)"), (0.154, 0.214)
        )
        self.assertEqual(parse_native_point(UI_TARS, "Action: click(154,154)"), (0.154, 0.154))

    def test_both_values_le_1_treated_as_normalized(self):
        raw = "Action: click(start_box='<|box_start|>(0.25,0.75)<|box_end|>')"
        self.assertEqual(parse_native_point(UI_TARS, raw), (0.25, 0.75))

    def test_out_of_range_rejected(self):
        for raw in (
            "Action: click(start_box='<|box_start|>(1500,500)<|box_end|>')",
            "Action: click(start_box='<|box_start|>(-5,500)<|box_end|>')",
            "Action: click(start_box='<|box_start|>(100,200,300,1200)<|box_end|>')",
        ):
            self.assertIsNone(parse_native_point(UI_TARS, raw), raw)

    def test_malformed_returns_none(self):
        for raw in ("", "Thought: nothing to do.", "Action: finished()",
                    "Action: click(start_box='<|box_start|>(100,200,300)<|box_end|>')",
                    None):
            self.assertIsNone(parse_native_point(UI_TARS, raw), repr(raw))


class UnknownModelFallbackParseTests(unittest.TestCase):
    def test_unknown_model_uses_qwen_parser(self):
        raw = '{"point_2d": [250, 750], "label": "target"}'
        self.assertEqual(parse_native_point("vendor/unknown-7B", raw), (0.25, 0.75))
        self.assertIsNone(parse_native_point("vendor/unknown-7B", "no coordinates here"))


if __name__ == "__main__":
    unittest.main()
