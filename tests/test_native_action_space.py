"""Tests for full UI-TARS action-space parity and pyautogui interop (CU-59)."""
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy import native_cli  # noqa: E402
from savvy.gate import GateDecision, Risk, classify  # noqa: E402
from savvy.native_actions import (  # noqa: E402
    NativeAction,
    parse_native_action,
    to_pyautogui,
)

UI_TARS = "ui-tars-1.5-7b"
QWEN3 = "qwen3-vl-4b"


def run_cli(func, argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = func(argv)
    return code, out.getvalue(), err.getvalue()


class ActionSpaceParityTests(unittest.TestCase):
    def test_select_maps_to_drag(self):
        raw = ("Action: select(start_box='<|box_start|>(100,200)<|box_end|>', "
               "end_box='<|box_start|>(300,400)<|box_end|>')")
        action = parse_native_action(raw, UI_TARS)
        self.assertIsNotNone(action)
        self.assertEqual(action.name, "drag")
        self.assertEqual(action.point, (0.1, 0.2))
        self.assertEqual(action.end_point, (0.3, 0.4))
        mapped = action.to_action(1280, 800)
        self.assertEqual((mapped.kind, mapped.target), ("drag", "128,160,384,320"))

    def test_select_point_form(self):
        raw = ("Action: select(start_point='<point>100 200</point>', "
               "end_point='<point>300 400</point>')")
        action = parse_native_action(raw, UI_TARS)
        self.assertEqual((action.name, action.point, action.end_point),
                         ("drag", (0.1, 0.2), (0.3, 0.4)))

    def test_keydown_keyup_release_map_to_hold_and_release(self):
        down = parse_native_action("Action: keydown(key='shift')", UI_TARS)
        self.assertEqual((down.name, down.text), ("hold", "shift"))
        up = parse_native_action("Action: keyup(key='shift')", UI_TARS)
        self.assertEqual((up.name, up.text), ("release", "shift"))
        rel = parse_native_action("Action: release(key='shift')", UI_TARS)
        self.assertEqual((rel.name, rel.text), ("release", "shift"))
        hold = parse_native_action("Action: hold(key='ctrl')", UI_TARS)
        self.assertEqual((hold.name, hold.text), ("hold", "ctrl"))

    def test_keydown_rejects_empty_key(self):
        for raw in ("Action: keydown()", "Action: keydown(key='')",
                    "Action: keyup(key='   ')", "Action: release()"):
            with self.subTest(raw=raw):
                self.assertIsNone(parse_native_action(raw, UI_TARS))

    def test_press_is_a_single_key_and_hotkey_is_a_chord(self):
        press = parse_native_action("Action: press(key='enter')", UI_TARS)
        self.assertEqual((press.name, press.text), ("key", "enter"))
        self.assertEqual(press.to_action().kind, "key")
        press_alt = parse_native_action("Action: press(press='escape')", UI_TARS)
        self.assertEqual((press_alt.name, press_alt.text), ("key", "escape"))
        hotkey = parse_native_action("Action: hotkey(key='ctrl c')", UI_TARS)
        self.assertEqual((hotkey.name, hotkey.text), ("press", "ctrl c"))
        self.assertEqual(hotkey.to_action().kind, "press")

    def test_json_forms_for_new_actions(self):
        down = parse_native_action('{"action": "keydown", "key": "shift"}', QWEN3)
        self.assertEqual((down.name, down.text), ("hold", "shift"))
        up = parse_native_action('{"action": "keyup", "key": "shift"}', QWEN3)
        self.assertEqual((up.name, up.text), ("release", "shift"))
        press = parse_native_action('{"action": "press", "key": "enter"}', QWEN3)
        self.assertEqual((press.name, press.text), ("key", "enter"))
        select = parse_native_action(
            '{"action": "select", "x": 100, "y": 100, "end": [300, 300]}', QWEN3)
        self.assertEqual((select.name, select.point, select.end_point),
                         ("drag", (0.1, 0.1), (0.3, 0.3)))
        self.assertIsNone(parse_native_action('{"action": "keydown"}', QWEN3))

    def test_to_action_shapes_for_new_kinds(self):
        down = parse_native_action("Action: keydown(key='shift')", UI_TARS).to_action()
        self.assertEqual((down.kind, down.text, down.target), ("hold", "shift", ""))
        up = parse_native_action("Action: keyup(key='shift')", UI_TARS).to_action()
        self.assertEqual((up.kind, up.text, up.target), ("release", "shift", ""))
        hover = parse_native_action(
            "Action: hover(start_box='<|box_start|>(500,500)<|box_end|>')", UI_TARS)
        self.assertEqual(hover.to_action(1280, 800).kind, "move")

    def test_gate_classifies_new_kinds_as_write_allow(self):
        cases = [
            "Action: select(start_box='<|box_start|>(100,200)<|box_end|>', "
            "end_box='<|box_start|>(300,400)<|box_end|>')",
            "Action: keydown(key='shift')",
            "Action: keyup(key='shift')",
            "Action: release(key='shift')",
            "Action: press(key='enter')",
        ]
        for raw in cases:
            with self.subTest(raw=raw):
                action = parse_native_action(raw, UI_TARS).to_action(1280, 800)
                risk, decision, _reason = classify(action)
                self.assertIs(risk, Risk.WRITE)
                self.assertIs(decision, GateDecision.ALLOW)

    def test_hover_is_read_only(self):
        action = parse_native_action(
            "Action: hover(start_box='<|box_start|>(500,500)<|box_end|>')",
            UI_TARS).to_action(1280, 800)
        risk, decision, _reason = classify(action)
        self.assertIs(risk, Risk.READ)
        self.assertIs(decision, GateDecision.ALLOW)


class PyautoguiInteropTests(unittest.TestCase):
    def render(self, raw, width=1280, height=800, **kwargs):
        action = parse_native_action(raw, UI_TARS)
        self.assertIsNotNone(action, raw)
        return to_pyautogui(action, width, height, **kwargs)

    def test_click_family(self):
        self.assertEqual(
            self.render("Action: click(start_box='<|box_start|>(500,500)<|box_end|>')"),
            "pyautogui.click(640.0, 400.0, button='left')")
        self.assertEqual(
            self.render("Action: left_double(start_box='<|box_start|>(500,500)<|box_end|>')"),
            "pyautogui.doubleClick(640.0, 400.0, button='left')")
        self.assertEqual(
            self.render("Action: right_single(start_box='<|box_start|>(500,500)<|box_end|>')"),
            "pyautogui.click(640.0, 400.0, button='right')")
        self.assertEqual(
            self.render("Action: hover(start_box='<|box_start|>(500,500)<|box_end|>')"),
            "pyautogui.moveTo(640.0, 400.0)")
        self.assertEqual(
            self.render("Action: long_press(point='<point>500 500</point>')"),
            "pyautogui.mouseDown(640.0, 400.0)\ntime.sleep(0.5)\npyautogui.mouseUp(640.0, 400.0)")

    def test_drag_and_select(self):
        expected = ("pyautogui.moveTo(128.0, 160.0)\n"
                    "pyautogui.dragTo(384.0, 320.0, duration=1.0)")
        self.assertEqual(self.render(
            "Action: drag(start_box='<|box_start|>(100,200)<|box_end|>', "
            "end_box='<|box_start|>(300,400)<|box_end|>')"), expected)
        self.assertEqual(self.render(
            "Action: select(start_box='<|box_start|>(100,200)<|box_end|>', "
            "end_box='<|box_start|>(300,400)<|box_end|>')"), expected)

    def test_scroll_directions(self):
        self.assertEqual(self.render(
            "Action: scroll(start_box='<|box_start|>(500,500)<|box_end|>', direction='up')"),
            "pyautogui.scroll(5, x=640.0, y=400.0)")
        self.assertEqual(self.render(
            "Action: scroll(start_box='<|box_start|>(500,500)<|box_end|>', direction='down')"),
            "pyautogui.scroll(-5, x=640.0, y=400.0)")
        self.assertEqual(self.render(
            "Action: scroll(start_box='<|box_start|>(500,500)<|box_end|>', direction='left')"),
            "pyautogui.hscroll(-5, x=640.0, y=400.0)")
        self.assertEqual(self.render(
            "Action: scroll(start_box='<|box_start|>(500,500)<|box_end|>', direction='right')"),
            "pyautogui.hscroll(5, x=640.0, y=400.0)")

    def test_type_write_and_clipboard(self):
        self.assertEqual(
            self.render("Action: type(content='hello')"),
            "pyautogui.write('hello', interval=0.1)\ntime.sleep(0.5)")
        self.assertEqual(
            self.render("Action: type(content='hello')", input_swap=True),
            "import pyperclip\npyperclip.copy('hello')\n"
            "pyautogui.hotkey('ctrl', 'v')\ntime.sleep(0.5)")
        self.assertEqual(
            self.render("Action: type(content='hello\\n')"),
            "pyautogui.write('hello', interval=0.1)\ntime.sleep(0.5)\n"
            "pyautogui.press('enter')")
        self.assertEqual(
            self.render("Action: type(content='it\\'s a\\nline')"),
            "pyautogui.write('it\\'s a\\nline', interval=0.1)\ntime.sleep(0.5)")

    def test_keys_and_hotkeys(self):
        self.assertEqual(self.render("Action: hotkey(key='ctrl c')"),
                         "pyautogui.hotkey('ctrl', 'c')")
        self.assertEqual(self.render("Action: hotkey(key='ctrl arrowleft')"),
                         "pyautogui.hotkey('ctrl', 'left')")
        self.assertEqual(self.render("Action: hotkey(key='ctrl space')"),
                         "pyautogui.hotkey('ctrl', ' ')")
        self.assertEqual(self.render("Action: press(key='enter')"),
                         "pyautogui.press('enter')")
        self.assertEqual(self.render("Action: press_enter()"),
                         "pyautogui.press('enter')")
        self.assertEqual(self.render("Action: keydown(key='shift')"),
                         "pyautogui.keyDown('shift')")
        self.assertEqual(self.render("Action: keyup(key='shift')"),
                         "pyautogui.keyUp('shift')")

    def test_terminal_and_comment_actions(self):
        self.assertEqual(self.render("Action: wait()"), "time.sleep(5)")
        self.assertEqual(self.render("Action: finished(content='ok')"), "DONE")
        self.assertEqual(self.render("Action: call_user(content='need login')"),
                         "# call_user: need login")
        self.assertEqual(self.render("Action: open_app(app_name='Chrome')"),
                         "# open_app: Chrome")
        self.assertEqual(self.render("Action: run(command='echo hi')"),
                         "# script: echo hi")
        self.assertEqual(self.render("Action: press_home()"), "pyautogui.press('home')")
        self.assertEqual(self.render("Action: press_back()"),
                         "pyautogui.hotkey('alt', 'left')")

    def test_comment_text_is_single_line(self):
        action = NativeAction(name="call_user", text="line one\nline two")
        self.assertEqual(to_pyautogui(action, 1280, 800), "# call_user: line one line two")

    def test_missing_frame_size_renders_comment(self):
        action = parse_native_action(
            "Action: click(start_box='<|box_start|>(500,500)<|box_end|>')", UI_TARS)
        self.assertEqual(to_pyautogui(action, None, None), "# click: no pixel target")
        self.assertEqual(action.to_pyautogui(1280, 800),
                         "pyautogui.click(640.0, 400.0, button='left')")

    def test_unknown_action_renders_comment(self):
        self.assertEqual(to_pyautogui(NativeAction(name="teleport"), 1280, 800),
                         "# Unrecognized action type: teleport")

    def test_unknown_scroll_direction_renders_comment(self):
        action = NativeAction(name="scroll", text="diagonal", point=(0.5, 0.5))
        self.assertEqual(to_pyautogui(action, 1280, 800),
                         "# scroll: unknown direction diagonal")


class ParseCliPyautoguiTests(unittest.TestCase):
    def test_parse_native_with_pyautogui_json(self):
        raw = "Thought: click search.\nAction: click(start_box='<|box_start|>(500,500)<|box_end|>')"
        code, out, _err = run_cli(native_cli.cmd_parse, [
            raw, "--native", "--width", "1280", "--height", "800",
            "--pyautogui", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["pyautogui"], "pyautogui.click(640.0, 400.0, button='left')")

    def test_parse_native_with_pyautogui_text(self):
        code, out, _err = run_cli(native_cli.cmd_parse, [
            "Action: keydown(key='shift')", "--native", "--width", "1280",
            "--height", "800", "--pyautogui"])
        self.assertEqual(code, 0)
        self.assertIn("pyautogui:", out)
        self.assertIn("pyautogui.keyDown('shift')", out)

    def test_pyautogui_requires_frame_size(self):
        code, _out, err = run_cli(native_cli.cmd_parse, [
            "Action: click(start_box='<|box_start|>(500,500)<|box_end|>')",
            "--native", "--pyautogui"])
        self.assertEqual(code, 2)
        self.assertIn("--width and --height", err)


if __name__ == "__main__":
    unittest.main()
