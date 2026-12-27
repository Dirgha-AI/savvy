"""Embodied (robot) action classification tests plus pointer/keyboard regressions.

Robot actuation uses the ``embodied.`` namespace so a physical command can
never inherit the risk class of a same-named pointer or overlay verb. The
shared TSV fixture is also read by ``rust/tests/gate_embodied.rs``.
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from savvy.gate import (  # noqa: E402
    EMBODIED_KINDS, EMBODIED_PREFIX, Action, ActuationMode, GateDecision, Risk,
    classify, classify_json, mode_allows,
)

FIXTURE = ROOT / "tests" / "fixtures" / "gate_embodied.tsv"
RISKS = {
    "read": Risk.READ,
    "write": Risk.WRITE,
    "spend": Risk.SPEND,
    "destructive": Risk.DESTRUCTIVE,
}
DECISIONS = {
    "allow": GateDecision.ALLOW,
    "confirm": GateDecision.CONFIRM,
    "block": GateDecision.BLOCK,
}
EXPECTED_EMBODIED = frozenset({
    "embodied.move", "embodied.grasp", "embodied.place",
    "embodied.release", "embodied.hold", "embodied.stop",
})


class EmbodiedClassificationTests(unittest.TestCase):
    def test_embodied_kind_set_and_prefix(self):
        self.assertEqual(EMBODIED_KINDS, EXPECTED_EMBODIED)
        self.assertEqual(EMBODIED_PREFIX, "embodied.")
        for kind in EMBODIED_KINDS:
            self.assertTrue(kind.startswith(EMBODIED_PREFIX))

    def test_every_embodied_kind_is_write_allow_not_read(self):
        for kind in sorted(EMBODIED_KINDS):
            with self.subTest(kind=kind):
                risk, decision, reason = classify(Action(kind=kind))
                self.assertIs(risk, Risk.WRITE)
                self.assertIs(decision, GateDecision.ALLOW)
                self.assertIn("embodied actuation", reason)
                self.assertNotIn("non-mutating observation", reason)

    def test_robot_move_is_not_read_allow(self):
        risk, decision, reason = classify(
            Action(kind="embodied.move", text="arm to waypoint A")
        )
        self.assertIs(risk, Risk.WRITE)
        self.assertIs(decision, GateDecision.ALLOW)
        self.assertNotIn("non-mutating", reason)

    def test_kind_normalization_folds_case_and_width(self):
        for kind in ("EMBODIED.MOVE", " Embodied.Grasp ", "ｅｍｂｏｄｉｅｄ．ｐｌａｃｅ"):
            with self.subTest(kind=kind):
                risk, decision, reason = classify(Action(kind=kind))
                self.assertIs(risk, Risk.WRITE)
                self.assertIs(decision, GateDecision.ALLOW)
                self.assertIn("embodied actuation", reason)

    def test_unknown_embodied_kinds_fail_closed(self):
        for kind in (
            "embodied.teleport", "embodied.flip", "embodied.jump",
            "embodied.", "embodied.move.fast", "embodied. move",
        ):
            with self.subTest(kind=kind):
                risk, decision, reason = classify(Action(kind=kind, text="x"))
                self.assertIs(risk, Risk.DESTRUCTIVE)
                self.assertIs(decision, GateDecision.BLOCK)
                self.assertIn("fail-closed", reason)
                self.assertIn("unsupported embodied action kind", reason)

    def test_bare_embodied_verb_names_are_not_accepted(self):
        for kind in ("embodied", "embodied_move", "robot.move"):
            with self.subTest(kind=kind):
                risk, decision, reason = classify(Action(kind=kind, text="x"))
                self.assertIs(risk, Risk.DESTRUCTIVE)
                self.assertIs(decision, GateDecision.BLOCK)
                self.assertIn("fail-closed", reason)
                self.assertIn("unsupported action kind", reason)

    def test_hard_rules_and_confirm_surfaces_still_apply(self):
        cases = (
            (Action(kind="embodied.move", text="sudo rm -rf /"),
             Risk.DESTRUCTIVE, GateDecision.BLOCK, "hard rule"),
            (Action(kind="embodied.grasp", target="../../etc/passwd"),
             Risk.DESTRUCTIVE, GateDecision.BLOCK, "path traversal"),
            (Action(kind="embodied.place", text="cat ~/.ssh/id_rsa"),
             Risk.DESTRUCTIVE, GateDecision.BLOCK, "secret"),
            (Action(kind="embodied.move", target="http://127.0.0.1/"),
             Risk.DESTRUCTIVE, GateDecision.BLOCK, "domain guard"),
            (Action(kind="embodied.move", text="pay invoice"),
             Risk.SPEND, GateDecision.CONFIRM, "human confirmation"),
            (Action(kind="embodied.place", text="send message"),
             Risk.DESTRUCTIVE, GateDecision.CONFIRM, "human confirmation"),
            (Action(kind="embodied.stop", text="delete everything"),
             Risk.DESTRUCTIVE, GateDecision.CONFIRM, "human confirmation"),
        )
        for action, risk, decision, needle in cases:
            with self.subTest(action=action):
                got_risk, got_decision, reason = classify(action)
                self.assertIs(got_risk, risk, reason)
                self.assertIs(got_decision, decision, reason)
                self.assertIn(needle, reason)

    def test_classify_json_embodied(self):
        risk, decision, reason = classify_json(
            '{"kind": "embodied.move", "text": "arm to A"}'
        )
        self.assertIs(risk, Risk.WRITE)
        self.assertIs(decision, GateDecision.ALLOW)
        self.assertIn("embodied actuation", reason)
        risk, decision, reason = classify_json('{"kind": "embodied.teleport"}')
        self.assertIs(risk, Risk.DESTRUCTIVE)
        self.assertIs(decision, GateDecision.BLOCK)
        self.assertIn("fail-closed", reason)


class EmbodiedModeTests(unittest.TestCase):
    def test_embodied_actions_only_plan_or_drive(self):
        action = Action(kind="embodied.move", text="arm to A")
        self.assertTrue(mode_allows(ActuationMode.DRY_RUN, action))
        self.assertTrue(mode_allows(ActuationMode.DRIVE, action))
        self.assertFalse(mode_allows(ActuationMode.GUIDE, action))
        self.assertFalse(mode_allows(ActuationMode.BACKGROUND, action))

    def test_embodied_actions_never_ride_the_element_table(self):
        element = Action(kind="embodied.grasp", target="element")
        self.assertFalse(mode_allows(ActuationMode.BACKGROUND, element))
        self.assertFalse(mode_allows(ActuationMode.GUIDE, element))

    def test_mode_check_folds_kind_case(self):
        self.assertFalse(mode_allows(ActuationMode.BACKGROUND, Action(kind="EMBODIED.MOVE")))
        self.assertTrue(mode_allows(ActuationMode.DRIVE, Action(kind="EMBODIED.MOVE")))


class ExistingVerbRegressionTests(unittest.TestCase):
    def test_bare_move_stays_pointer_observation(self):
        risk, decision, reason = classify(Action(kind="move"))
        self.assertIs(risk, Risk.READ)
        self.assertIs(decision, GateDecision.ALLOW)
        self.assertIn("non-mutating observation", reason)

    def test_bare_hold_and_release_stay_mouse_write_verbs(self):
        for kind in ("hold", "release"):
            with self.subTest(kind=kind):
                risk, decision, _ = classify(Action(kind=kind))
                self.assertIs(risk, Risk.WRITE)
                self.assertIs(decision, GateDecision.ALLOW)

    def test_bare_robot_verbs_stay_unsupported(self):
        for kind in ("grasp", "place", "stop"):
            with self.subTest(kind=kind):
                risk, decision, reason = classify(Action(kind=kind, text="x"))
                self.assertIs(risk, Risk.DESTRUCTIVE)
                self.assertIs(decision, GateDecision.BLOCK)
                self.assertIn("fail-closed", reason)
                self.assertIn("unsupported action kind", reason)

    def test_pointer_and_keyboard_write_verbs_unchanged(self):
        for kind in (
            "click", "tap", "double", "right_click", "drag", "scroll", "type",
            "key", "press", "focus", "open", "copy", "swipe", "long_press",
            "tap_text", "launch", "back", "home", "script", "api", "navigate",
        ):
            with self.subTest(kind=kind):
                risk, decision, reason = classify(Action(kind=kind, text="hello"))
                self.assertIs(risk, Risk.WRITE, reason)
                self.assertIs(decision, GateDecision.ALLOW, reason)

    def test_read_and_overlay_verbs_unchanged(self):
        for kind in (
            "read", "observe", "inspect", "wait", "say", "done", "point", "note",
            "answer", "card", "label", "step", "clear", "task", "circle", "arrow",
            "highlight", "box", "erase", "pen", "marker", "stroke", "text", "line",
            "ellipse", "locate", "readback", "call_user",
        ):
            with self.subTest(kind=kind):
                risk, decision, reason = classify(Action(kind=kind))
                self.assertIs(risk, Risk.READ, reason)
                self.assertIs(decision, GateDecision.ALLOW, reason)

    def test_pointer_modes_unchanged(self):
        self.assertTrue(mode_allows(ActuationMode.GUIDE, Action(kind="point")))
        self.assertFalse(mode_allows(ActuationMode.GUIDE, Action(kind="click")))
        self.assertTrue(mode_allows(ActuationMode.BACKGROUND, Action(kind="press", target="element")))
        self.assertFalse(mode_allows(ActuationMode.BACKGROUND, Action(kind="click")))


class EmbodiedParityFixtureTests(unittest.TestCase):
    def test_python_matches_fixture(self):
        rows = 0
        for raw in FIXTURE.read_text(encoding="utf-8").splitlines():
            if not raw or raw.startswith("kind\t"):
                continue
            fields = raw.split("\t")
            self.assertEqual(len(fields), 4, raw)
            kind, text, risk_name, decision_name = fields
            rows += 1
            with self.subTest(kind=kind, text=text):
                risk, decision, reason = classify(Action(kind=kind, text=text))
                self.assertIs(risk, RISKS[risk_name], reason)
                self.assertIs(decision, DECISIONS[decision_name], reason)
        self.assertGreaterEqual(rows, 16)


if __name__ == "__main__":
    unittest.main()
