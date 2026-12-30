"""Perception/action wire schema tests: payloads, validation, gate binding.

Everything is in-memory: observations are built from Element rows and byte
frames, no screen, no OS, no network.
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.gate import ActuationMode, GateDecision, Risk  # noqa: E402
from savvy.locate import Element  # noqa: E402
from savvy.observe import Observation  # noqa: E402
from savvy.protocol import (  # noqa: E402
    ACTION_SCHEMA,
    MAX_BATCH,
    PERCEPTION_SCHEMA,
    ActionError,
    bind_action,
    bind_batch,
    parse_action,
    perception_payload,
    perception_text,
)

W, H = 1280, 800


def element(ref, role, name, bounds=(100, 100, 80, 24), source="uia", enabled=True):
    return Element(ref=ref, source=source, role=role, name=name, bounds=bounds,
                   enabled=enabled, score=1.0)


def observation(elements=None, frame=b"\x01" * 16, seq=1, judge=None, error=None):
    return Observation(
        frame=frame, width=W, height=H, changed=[(0, 0), (64, 0)],
        elements=elements if elements is not None else [
            element(1, "button", "Save"),
            element(2, "button", "Delete"),
            element(3, "textbox", "Search", bounds=None),
            element(4, "button", "Greyed", enabled=False),
        ],
        seq=seq, judge=judge, error=error,
    )


def action(kind, obs, **fields):
    payload = {"schema_version": ACTION_SCHEMA, "observation_id": obs_id(obs),
               "kind": kind}
    payload.update(fields)
    return payload


def obs_id(obs):
    return perception_payload(obs)["observation_id"]


class PerceptionPayloadTests(unittest.TestCase):
    def test_payload_shape_and_channels(self):
        obs = observation(judge={"prompt_injection_detected": True})
        payload = perception_payload(obs)
        self.assertEqual(payload["schema_version"], PERCEPTION_SCHEMA)
        self.assertTrue(payload["observation_id"].startswith("obs_"))
        self.assertEqual(payload["frame"]["width"], W)
        self.assertEqual(payload["frame"]["height"], H)
        self.assertEqual(payload["frame"]["changed_count"], 2)
        self.assertEqual(len(payload["frame"]["sha256"]), 64)
        self.assertEqual(payload["frame"]["channels"], ["screenshot", "uia"])
        self.assertEqual([e["ref"] for e in payload["elements"]], [1, 2, 3, 4])
        self.assertTrue(payload["elements"][0]["interactable"])
        self.assertFalse(payload["elements"][2]["interactable"])  # no bounds
        self.assertTrue(payload["flags"]["prompt_injection"])
        self.assertTrue(payload["flags"]["flagged"])
    def test_payload_never_carries_raw_frame_and_redacts_secrets(self):
        obs = observation(elements=[element(1, "textbox", "token sk-SECRET123")])
        payload = perception_payload(obs, secrets=("sk-SECRET123",))
        text = json.dumps(payload)
        self.assertNotIn("SECRET123", text)
        self.assertNotIn("\u0001", text)
    def test_observation_id_is_deterministic_and_tracks_frame(self):
        self.assertEqual(obs_id(observation()), obs_id(observation()))
        self.assertNotEqual(obs_id(observation()), obs_id(observation(frame=b"\x02" * 16)))
    def test_perception_text_lists_elements(self):
        payload = perception_payload(observation())
        text = perception_text(payload)
        self.assertIn(f"{W}x{H}", text)
        self.assertIn("#1 button Save [uia] at (100,100) 80x24", text)
        self.assertIn("#3 textbox Search [uia] no bounds (not interactable)", text)


class ParseActionTests(unittest.TestCase):
    def setUp(self):
        self.obs = observation()
    def test_click_element_and_point_parse(self):
        parsed = parse_action(action("click", self.obs, target={"type": "element", "ref": 1}), self.obs)
        self.assertEqual(parsed.kind, "click")
        self.assertEqual(parsed.element["ref"], 1)
        parsed = parse_action(action("move", self.obs, target={"type": "point", "x": 0.5, "y": 0.25}), self.obs)
        self.assertEqual(parsed.target["x"], 0.5)
    def test_parse_accepts_dict_observation(self):
        payload = perception_payload(self.obs)
        parsed = parse_action(
            {"schema_version": ACTION_SCHEMA, "observation_id": payload["observation_id"],
             "kind": "click", "target": {"type": "element", "ref": 2}}, payload)
        self.assertEqual(parsed.element["name"], "Delete")
    def test_drag_type_scroll_key_shapes(self):
        drag = parse_action(action("drag", self.obs, target={"type": "point", "x": 0.1, "y": 0.1},
                                   to={"type": "point", "x": 0.9, "y": 0.9}), self.obs)
        self.assertEqual(drag.to["x"], 0.9)
        typed = parse_action(action("type", self.obs, text="hello"), self.obs)
        self.assertEqual(typed.text, "hello")
        scroll = parse_action(action("scroll", self.obs, direction="down", amount=3), self.obs)
        self.assertEqual((scroll.direction, scroll.amount), ("down", 3))
        hotkey = parse_action(action("hotkey", self.obs, keys=["CTRL", "S"]), self.obs)
        self.assertEqual(hotkey.keys, ("CTRL", "S"))
    def test_done_and_wait_need_no_observation(self):
        self.assertEqual(parse_action({"schema_version": ACTION_SCHEMA, "kind": "done"}).kind, "done")
    def test_bad_payloads_fail_closed(self):
        cases = [
            ("not an object", "not_an_object"),
            ({"schema_version": "savvy.action.v0", "kind": "click"}, "bad_schema"),
            ({"schema_version": ACTION_SCHEMA, "kind": "click", "extra": 1}, "unknown_field"),
            ({"schema_version": ACTION_SCHEMA, "kind": "teleport"}, "unknown_kind"),
            ({"schema_version": ACTION_SCHEMA, "kind": "click",
              "target": {"type": "magic"}}, "bad_target"),
            (action("click", self.obs), "missing_target"),
            ({"schema_version": ACTION_SCHEMA, "kind": "click",
              "target": {"type": "element", "ref": 1}}, "missing_observation_id"),
            ({"schema_version": ACTION_SCHEMA, "observation_id": "obs_other",
              "kind": "click", "target": {"type": "element", "ref": 1}}, "stale_observation"),
            (action("click", self.obs, target={"type": "element", "ref": 99}), "unknown_ref"),
            (action("click", self.obs, target={"type": "element", "ref": 4}), "disabled_target"),
            (action("click", self.obs, target={"type": "element", "ref": 3}), "no_bounds"),
            (action("click", self.obs, target={"type": "element", "ref": True}), "bad_target"),
            (action("click", self.obs, target={"type": "point", "x": 1.5, "y": 0.2}), "bad_target"),
            (action("click", self.obs, target={"type": "point", "x": -0.1, "y": 0.2}), "bad_target"),
            (action("click", self.obs, target={"type": "point", "x": float("nan"), "y": 0.2}), "bad_target"),
            (action("click", self.obs, target={"type": "point", "x": 0.2, "y": 0.2}, to={"type": "point", "x": 0.3, "y": 0.3}), "unexpected_field"),
            (action("drag", self.obs, target={"type": "point", "x": 0.2, "y": 0.2}), "missing_target"),
            (action("type", self.obs, text="  "), "empty_text"),
            (action("type", self.obs, text="hi", keys=["A"]), "unexpected_keys"),
            (action("click", self.obs, target={"type": "element", "ref": 1}, text="x"), "unexpected_text"),
            (action("key", self.obs), "missing_keys"),
            (action("key", self.obs, keys=["A", "B"]), "bad_keys"),
            (action("scroll", self.obs, direction="sideways", amount=1), "bad_direction"),
            (action("scroll", self.obs, direction="down", amount=0), "bad_amount"),
            (action("scroll", self.obs, direction="down", amount=MAX_BATCH * 10), "bad_amount"),
            (action("click", self.obs, target={"type": "element", "ref": 1}, direction="down"), "unexpected_field"),
        ]
        for payload, code in cases:
            with self.subTest(code=code, payload=payload):
                with self.assertRaises(ActionError) as caught:
                    parse_action(payload, self.obs)
                self.assertEqual(caught.exception.code, code)


class BindActionTests(unittest.TestCase):
    def setUp(self):
        self.obs = observation()
    def test_click_on_safe_element_is_allowed_write(self):
        bound = bind_action(action("click", self.obs, target={"type": "element", "ref": 1}), self.obs)
        self.assertEqual(bound.decision, GateDecision.ALLOW)
        self.assertEqual(bound.risk, Risk.WRITE)
        self.assertTrue(bound.allowed)
        self.assertEqual(bound.action.kind, "click")
        self.assertEqual(bound.action.target, "140,112")  # element centre in pixels
    def test_click_on_destructive_label_requires_confirmation(self):
        bound = bind_action(action("click", self.obs, target={"type": "element", "ref": 2}), self.obs)
        self.assertEqual(bound.decision, GateDecision.CONFIRM)
        self.assertEqual(bound.risk, Risk.DESTRUCTIVE)
        self.assertFalse(bound.allowed)

    def test_point_click_resolves_pixels(self):
        bound = bind_action(action("click", self.obs, target={"type": "point", "x": 0.5, "y": 0.25}), self.obs)
        self.assertEqual(bound.action.target, "640,200")
        self.assertEqual(bound.decision, GateDecision.ALLOW)

    def test_credential_typing_is_blocked(self):
        bound = bind_action(action("type", self.obs, text="my password is hunter2"), self.obs)
        self.assertEqual(bound.decision, GateDecision.BLOCK)
        self.assertFalse(bound.allowed)

    def test_parse_error_fails_closed_to_block(self):
        bound = bind_action({"schema_version": ACTION_SCHEMA, "kind": "click"}, self.obs)
        self.assertEqual(bound.decision, GateDecision.BLOCK)
        self.assertIsNone(bound.action)
        self.assertIsNone(bound.parsed)
        self.assertTrue(bound.reason.startswith("fail-closed:"))

    def test_stale_observation_is_blocked(self):
        first = perception_payload(self.obs)
        moved = observation(frame=b"\x07" * 16, seq=2)
        payload = {"schema_version": ACTION_SCHEMA, "observation_id": first["observation_id"],
                   "kind": "click", "target": {"type": "element", "ref": 1}}
        bound = bind_action(payload, moved)
        self.assertEqual(bound.decision, GateDecision.BLOCK)
        self.assertIn("stale_observation", bound.reason)

    def test_mapping_observation_pixels_and_clamped_point(self):
        payload = perception_payload(self.obs)
        bound = bind_action({"schema_version": ACTION_SCHEMA, "observation_id": payload["observation_id"],
                             "kind": "click", "target": {"type": "element", "ref": 1}}, payload)
        self.assertEqual(bound.action.target, "140,112")
        edge = bind_action(action("move", self.obs, target={"type": "point", "x": 1.0, "y": 1.0}), self.obs)
        self.assertEqual(edge.action.target, f"{W - 1},{H - 1}")

    def test_malformed_bounds_and_target_on_text_fail_closed(self):
        payload = perception_payload(self.obs)
        payload["elements"][0]["bounds"] = ["a", "b", "c", "d"]
        bad = {"schema_version": ACTION_SCHEMA, "observation_id": payload["observation_id"],
               "kind": "click", "target": {"type": "element", "ref": 1}}
        self.assertEqual(bind_action(bad, payload).decision, GateDecision.BLOCK)
        typed = action("type", self.obs, text="hi", target={"type": "point", "x": 0.1, "y": 0.1})
        self.assertEqual(bind_action(typed, self.obs).decision, GateDecision.BLOCK)

    def test_modes_filter_action_kinds(self):
        element_click = action("click", self.obs, target={"type": "element", "ref": 1})
        point_click = action("click", self.obs, target={"type": "point", "x": 0.5, "y": 0.5})
        done = {"schema_version": ACTION_SCHEMA, "kind": "done"}
        self.assertFalse(bind_action(element_click, self.obs, mode=ActuationMode.GUIDE).allowed)
        self.assertTrue(bind_action(done, self.obs, mode=ActuationMode.GUIDE).allowed)
        self.assertTrue(bind_action(element_click, self.obs, mode=ActuationMode.BACKGROUND).allowed)
        self.assertEqual(bind_action(point_click, self.obs, mode=ActuationMode.BACKGROUND).decision, GateDecision.BLOCK)
        self.assertTrue(bind_action(point_click, self.obs, mode=ActuationMode.DRY_RUN).allowed)


class BindBatchTests(unittest.TestCase):
    def setUp(self):
        self.obs = observation()

    def test_valid_batch_returns_one_bound_action_per_step(self):
        batch = [
            action("click", self.obs, target={"type": "element", "ref": 1}),
            action("type", self.obs, text="hello"),
        ]
        bound = bind_batch(batch, self.obs)
        self.assertEqual([b.decision for b in bound], [GateDecision.ALLOW, GateDecision.ALLOW])
        self.assertTrue(all(b.allowed for b in bound))

    def test_one_bad_step_blocks_the_whole_batch(self):
        batch = [
            action("click", self.obs, target={"type": "element", "ref": 1}),
            action("scroll", self.obs, direction="up", amount=99),
        ]
        bound = bind_batch(batch, self.obs)
        self.assertEqual(len(bound), 2)
        self.assertTrue(all(b.decision is GateDecision.BLOCK and b.action is None for b in bound))
        self.assertIn("step 1", bound[0].reason)

    def test_batch_shape_limits(self):
        self.assertEqual(bind_batch("nope", self.obs)[0].decision, GateDecision.BLOCK)
        too_many = [{"schema_version": ACTION_SCHEMA, "kind": "done"}] * (MAX_BATCH + 1)
        self.assertEqual(bind_batch(too_many, self.obs)[0].decision, GateDecision.BLOCK)


if __name__ == "__main__":
    unittest.main()
