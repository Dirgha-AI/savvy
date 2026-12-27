"""Tests for savvy.native_actions (stdlib only, no model, no network)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.gate import GateDecision, Risk, classify  # noqa: E402
from savvy.native_actions import (  # noqa: E402
    NativeAction,
    parse_native_action,
    split_thought_action,
)

UI_TARS = "ui-tars-1.5-7b"
QWEN3 = "qwen3-vl-4b"
QWEN25 = "qwen2.5-vl-7b"
FARA = "fara1.5-9b"


class UiTarsActionParseTests(unittest.TestCase):
    def test_click_box_token_with_thought(self):
        raw = ("Thought: I need to click the search box.\n"
               "Action: click(start_box='<|box_start|>(177,549)<|box_end|>')")
        action = parse_native_action(raw, UI_TARS)
        self.assertIsNotNone(action)
        self.assertEqual(action.name, "click")
        self.assertEqual(action.point, (0.177, 0.549))
        self.assertEqual(action.thought, "I need to click the search box.")

    def test_four_number_box_uses_centre(self):
        raw = "Action: click(start_box='<|box_start|>(100,200,300,400)<|box_end|>')"
        action = parse_native_action(raw, UI_TARS)
        self.assertEqual(action.point, (0.2, 0.3))

    def test_skip_special_tokens_stripped_form(self):
        raw = "Thought: click it\nAction: click(start_box='(279,81)')"
        self.assertEqual(parse_native_action(raw, UI_TARS).point, (0.279, 0.081))

    def test_doubao_point_forms(self):
        for raw in ("Action: click(point=' 510 150 ')",
                    "Action: click(point='<point>510 150</point>')"):
            with self.subTest(raw=raw):
                self.assertEqual(parse_native_action(raw, UI_TARS).point, (0.51, 0.15))

    def test_click_xy_kwargs_and_bare_click(self):
        self.assertEqual(parse_native_action("Action: click(x=154, y=214)", UI_TARS).point,
                         (0.154, 0.214))
        self.assertEqual(parse_native_action("Action: click(154,154)", UI_TARS).point,
                         (0.154, 0.154))

    def test_both_values_le_1_treated_as_normalized(self):
        raw = "Action: click(start_box='<|box_start|>(0.25,0.75)<|box_end|>')"
        self.assertEqual(parse_native_action(raw, UI_TARS).point, (0.25, 0.75))

    def test_out_of_range_and_placeholder_rejected(self):
        for raw in (
            "Action: click(start_box='<|box_start|>(1500,500)<|box_end|>')",
            "Action: click(start_box='<|box_start|>(-5,500)<|box_end|>')",
            "Action: click(start_box='<|box_start|>(100,200,300,1200)<|box_end|>')",
            "Action: click(start_box='<|box_start|>(x1,y1)<|box_end|>')",
        ):
            with self.subTest(raw=raw):
                self.assertIsNone(parse_native_action(raw, UI_TARS))

    def test_malformed_and_unknown_fail_closed(self):
        for raw in ("", "   ", "Thought: nothing to do.", "Action: teleport(x=1)",
                    "Action: click(start_box='<|box_start|>(100,200,300)<|box_end|>')",
                    None, 42):
            with self.subTest(raw=repr(raw)):
                self.assertIsNone(parse_native_action(raw, UI_TARS))

    def test_left_double_right_single_left_single(self):
        self.assertEqual(parse_native_action(
            "Action: left_double(start_box='<|box_start|>(100,200)<|box_end|>')", UI_TARS).name,
            "double")
        self.assertEqual(parse_native_action(
            "Action: right_single(start_box='<|box_start|>(100,200)<|box_end|>')", UI_TARS).name,
            "right_click")
        self.assertEqual(parse_native_action(
            "Action: left_single(start_box='<|box_start|>(100,200)<|box_end|>')", UI_TARS).name,
            "click")

    def test_drag_start_and_end(self):
        raw = ("Action: drag(start_box='<|box_start|>(100,200)<|box_end|>', "
               "end_box='<|box_start|>(300,400)<|box_end|>')")
        action = parse_native_action(raw, UI_TARS)
        self.assertEqual(action.name, "drag")
        self.assertEqual(action.point, (0.1, 0.2))
        self.assertEqual(action.end_point, (0.3, 0.4))
        self.assertIsNone(parse_native_action(
            "Action: drag(start_box='<|box_start|>(100,200)<|box_end|>')", UI_TARS))

    def test_drag_positional_four_numbers(self):
        action = parse_native_action("Action: drag(100,200,300,400)", UI_TARS)
        self.assertEqual(action.name, "drag")
        self.assertEqual(action.point, (0.1, 0.2))
        self.assertEqual(action.end_point, (0.3, 0.4))

    def test_scroll_requires_valid_direction(self):
        raw = ("Action: scroll(start_box='<|box_start|>(500,500)<|box_end|>', "
               "direction='down')")
        action = parse_native_action(raw, UI_TARS)
        self.assertEqual(action.name, "scroll")
        self.assertEqual(action.text, "down")
        self.assertEqual(action.point, (0.5, 0.5))
        self.assertIsNone(parse_native_action(
            "Action: scroll(start_box='<|box_start|>(500,500)<|box_end|>', direction='sideways')",
            UI_TARS))
        self.assertIsNone(parse_native_action(
            "Action: scroll(start_box='<|box_start|>(500,500)<|box_end|>')", UI_TARS))

    def test_type_unescapes_and_rejects_empty(self):
        action = parse_native_action("Action: type(content='it\\'s a\\nline')", UI_TARS)
        self.assertEqual(action.name, "type")
        self.assertEqual(action.text, "it's a\nline")
        self.assertIsNone(parse_native_action("Action: type(content='')", UI_TARS))
        self.assertIsNone(parse_native_action("Action: type(content='   ')", UI_TARS))
        self.assertIsNone(parse_native_action("Action: type()", UI_TARS))

    def test_hotkey_maps_to_press(self):
        action = parse_native_action("Action: hotkey(key='ctrl c')", UI_TARS)
        self.assertEqual(action.name, "press")
        self.assertEqual(action.text, "ctrl c")

    def test_terminal_actions(self):
        self.assertEqual(parse_native_action("Action: wait()", UI_TARS).name, "wait")
        done = parse_native_action("Action: finished(content='All set')", UI_TARS)
        self.assertEqual((done.name, done.text), ("done", "All set"))
        self.assertEqual(parse_native_action("Action: finished()", UI_TARS).name, "done")
        call = parse_native_action("Action: call_user(content='need login')", UI_TARS)
        self.assertEqual((call.name, call.text), ("call_user", "need login"))
        self.assertEqual(parse_native_action("Action: call_user()", UI_TARS).name, "call_user")

    def test_mobile_and_app_actions(self):
        self.assertEqual(parse_native_action(
            "Action: long_press(point='<point>100 200</point>')", UI_TARS).name, "long_press")
        app = parse_native_action("Action: open_app(app_name='Chrome')", UI_TARS)
        self.assertEqual((app.name, app.text), ("launch", "Chrome"))
        self.assertEqual(parse_native_action("Action: press_home()", UI_TARS).name, "home")
        self.assertEqual(parse_native_action("Action: press_back()", UI_TARS).name, "back")
        enter = parse_native_action("Action: press_enter()", UI_TARS)
        self.assertEqual((enter.name, enter.text), ("key", "enter"))

    def test_hybrid_sdk_actions(self):
        run = parse_native_action("Action: run(command='echo hi')", UI_TARS)
        self.assertEqual((run.name, run.text), ("script", "echo hi"))
        shell = parse_native_action("Action: shell(command='ls -la')", UI_TARS)
        self.assertEqual((shell.name, shell.text), ("script", "ls -la"))
        tool = parse_native_action(
            "Action: tool(name='search', arguments='{\"q\": \"x\"}')", UI_TARS)
        self.assertEqual(tool.name, "api")
        self.assertEqual(tool.text, '{"arguments": {"q": "x"}, "name": "search"}')
        literal = parse_native_action(
            "Action: tool(name='search', arguments=\"{'q': 'x'}\")", UI_TARS)
        self.assertEqual(literal.text, '{"arguments": {"q": "x"}, "name": "search"}')
        self.assertIsNone(parse_native_action("Action: tool(arguments='{}')", UI_TARS))
        self.assertIsNone(parse_native_action("Action: run(command='')", UI_TARS))


class JsonAndOtherFamilyParseTests(unittest.TestCase):
    def test_json_action_objects(self):
        click = parse_native_action('{"action": "click", "x": 100, "y": 200}', QWEN3)
        self.assertEqual((click.name, click.point), ("click", (0.1, 0.2)))
        point = parse_native_action('{"point_2d": [250, 750], "label": "target"}', QWEN3)
        self.assertEqual((point.name, point.point), ("click", (0.25, 0.75)))
        typed = parse_native_action('{"action": "type", "text": "hello"}', QWEN3)
        self.assertEqual((typed.name, typed.text), ("type", "hello"))
        key = parse_native_action('{"action": "key", "key": "enter"}', QWEN3)
        self.assertEqual((key.name, key.text), ("key", "enter"))
        done = parse_native_action('{"action": "done", "text": "ok"}', QWEN3)
        self.assertEqual((done.name, done.text), ("done", "ok"))
        scroll = parse_native_action(
            '{"action": "scroll", "direction": "down", "x": 500, "y": 500}', QWEN3)
        self.assertEqual((scroll.name, scroll.text, scroll.point), ("scroll", "down", (0.5, 0.5)))
        drag = parse_native_action(
            '{"action": "drag", "x": 100, "y": 100, "end": [300, 300]}', QWEN3)
        self.assertEqual((drag.name, drag.point, drag.end_point), ("drag", (0.1, 0.1), (0.3, 0.3)))

    def test_fara_tool_call_forms(self):
        click = parse_native_action(
            '<tool_call>{"name": "computer_use", "arguments": '
            '{"action": "left_click", "coordinate": [500, 500]}}</tool_call>', FARA)
        self.assertEqual((click.name, click.point), ("click", (0.5, 0.5)))
        typed = parse_native_action(
            '<tool_call>{"name": "computer_use", "arguments": '
            '{"action": "type", "text": "hello"}}</tool_call>', FARA)
        self.assertEqual((typed.name, typed.text), ("type", "hello"))
        done = parse_native_action(
            '<tool_call>{"name": "computer_use", "arguments": '
            '{"action": "terminate", "answer": "done"}}</tool_call>', FARA)
        self.assertEqual((done.name, done.text), ("done", "done"))
        ask = parse_native_action(
            '<tool_call>{"name": "computer_use", "arguments": '
            '{"action": "ask_user_question", "question": "Which account?"}}</tool_call>', FARA)
        self.assertEqual((ask.name, ask.text), ("call_user", "Which account?"))
        tool = parse_native_action(
            '<tool_call>{"name": "search", "arguments": {"q": "x"}}</tool_call>', FARA)
        self.assertEqual(tool.name, "api")
        self.assertIn('"name": "search"', tool.text)

    def test_qwen25_absolute_pixels_need_frame_size(self):
        raw = "Action: click(start_box='(100,200)')"
        self.assertIsNone(parse_native_action(raw, QWEN25))
        action = parse_native_action(raw, QWEN25, width=1280, height=800)
        self.assertEqual(action.point, (100 / 1280, 200 / 800))
        self.assertIsNone(parse_native_action(
            "Action: click(start_box='(2000,200)')", QWEN25, width=1280, height=800))

    def test_split_thought_action(self):
        thought, action = split_thought_action(
            "Thought: click the button\nAction: click(start_box='<|box_start|>(10,20)<|box_end|>')")
        self.assertEqual(thought, "click the button")
        self.assertEqual(action, "click(start_box='<|box_start|>(10,20)<|box_end|>')")


class ActionMappingAndGateTests(unittest.TestCase):
    def test_to_action_pixel_targets_when_size_known(self):
        action = parse_native_action(
            "Action: click(start_box='<|box_start|>(500,500)<|box_end|>')", UI_TARS)
        self.assertEqual(action.to_action(1280, 800).target, "640,400")
        self.assertEqual(action.to_action().target, "0.5000,0.5000")

    def test_to_action_shapes(self):
        drag = parse_native_action(
            "Action: drag(start_box='<|box_start|>(100,200)<|box_end|>', "
            "end_box='<|box_start|>(300,400)<|box_end|>')", UI_TARS)
        self.assertEqual(drag.to_action(1280, 800).target, "128,160,384,320")
        scroll = parse_native_action(
            "Action: scroll(start_box='<|box_start|>(500,500)<|box_end|>', direction='up')",
            UI_TARS)
        mapped = scroll.to_action(1280, 800)
        self.assertEqual((mapped.kind, mapped.text, mapped.target), ("scroll", "up", "640,400"))
        typed = parse_native_action("Action: type(content='hello')", UI_TARS).to_action()
        self.assertEqual((typed.kind, typed.text), ("type", "hello"))
        press = parse_native_action("Action: hotkey(key='ctrl c')", UI_TARS).to_action()
        self.assertEqual((press.kind, press.text), ("press", "ctrl c"))
        done = parse_native_action("Action: finished(content='ok')", UI_TARS).to_action()
        self.assertEqual((done.kind, done.text), ("done", "ok"))
        call = parse_native_action("Action: call_user(content='login')", UI_TARS).to_action()
        self.assertEqual((call.kind, call.text), ("call_user", "login"))
        script = parse_native_action("Action: run(command='echo hi')", UI_TARS).to_action()
        self.assertEqual((script.kind, script.text), ("script", "echo hi"))

    def test_gate_classification_of_mapped_actions(self):
        cases = [
            ("Action: click(start_box='<|box_start|>(500,500)<|box_end|>')", Risk.WRITE,
             GateDecision.ALLOW),
            ("Action: right_single(start_box='<|box_start|>(500,500)<|box_end|>')", Risk.WRITE,
             GateDecision.ALLOW),
            ("Action: hotkey(key='ctrl c')", Risk.WRITE, GateDecision.ALLOW),
            ("Action: wait()", Risk.READ, GateDecision.ALLOW),
            ("Action: finished()", Risk.READ, GateDecision.ALLOW),
            ("Action: call_user()", Risk.READ, GateDecision.ALLOW),
            ("Action: open_app(app_name='Chrome')", Risk.WRITE, GateDecision.ALLOW),
            ("Action: type(content='password: hunter2')", Risk.DESTRUCTIVE, GateDecision.BLOCK),
            ("Action: run(command='sudo rm -rf /')", Risk.DESTRUCTIVE, GateDecision.BLOCK),
            ("Action: run(command='rm -rf /tmp/x')", Risk.DESTRUCTIVE, GateDecision.BLOCK),
            ("Action: run(command='echo hi')", Risk.WRITE, GateDecision.ALLOW),
        ]
        for raw, risk, decision in cases:
            with self.subTest(raw=raw):
                action = parse_native_action(raw, UI_TARS).to_action(1280, 800)
                got_risk, got_decision, _reason = classify(action)
                self.assertIs(got_risk, risk)
                self.assertIs(got_decision, decision)

    def test_native_action_to_dict(self):
        action = parse_native_action(
            "Thought: click\nAction: click(start_box='<|box_start|>(100,200)<|box_end|>')",
            UI_TARS)
        payload = action.to_dict()
        self.assertEqual(payload["name"], "click")
        self.assertEqual(payload["point"], [0.1, 0.2])
        self.assertEqual(payload["thought"], "click")
        self.assertIsInstance(NativeAction(name="wait").to_dict()["params"], dict)


if __name__ == "__main__":
    unittest.main()
