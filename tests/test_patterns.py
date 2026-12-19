"""Lifted-pattern tests: grammar, providers, perception, calibration, modes, supersede."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy import (  # noqa: E402
    Action, ActuationMode, GateDecision, LineParser, ModelCalibration,
    SessionMachine, SessionState, calibrate, changed_regions, classify,
    is_credential_text, judged, mode_allows, parse_decider, parse_line,
    parse_provider, timing_payload,
)
from savvy.perception import Rect  # noqa: E402


class GrammarTests(unittest.TestCase):
    def test_lenient_forms(self):
        self.assertEqual(parse_line("click(10, 20)").coords, (10, 20))
        self.assertEqual(parse_line("- click 10, 20").coords, (10, 20))
        self.assertEqual(parse_line("1. type \"hi 123\"").args, ("hi 123",))
        self.assertEqual(parse_line("hotkey ctrl+space").verb, "press")

    def test_element_validation(self):
        self.assertIsNone(parse_line("press #3", element_ids={1, 2}))  # never shown -> refuse
        ok = parse_line("press #2", element_ids={1, 2})
        self.assertIsNotNone(ok)
        self.assertEqual(ok.element_id, 2)
        self.assertIsNone(parse_line("press #2"))  # no table shown at all -> refuse

    def test_streaming_and_prose(self):
        p = LineParser(element_ids={1})
        out = p.feed("thinking out loud\ncli")
        self.assertEqual(out, [])
        out = p.feed("ck 5 6\npress #1\n")
        self.assertEqual([c.verb for c in out], ["click", "press"])
        self.assertEqual(p.prose, ["thinking out loud"])


class ProviderTests(unittest.TestCase):
    def test_parse(self):
        ref = parse_provider("openrouter:anthropic/claude-haiku-5.5")
        self.assertEqual((ref.vendor, ref.model), ("openrouter", "anthropic/claude-haiku-5.5"))
        with self.assertRaises(ValueError):
            parse_provider("nosuch:model")
        self.assertEqual(parse_decider("local").kind, "local")
        self.assertEqual(parse_decider("structured:ollama:qwen3:4b").provider.model, "qwen3:4b")
        self.assertEqual(parse_decider("nemotron:nemotron-3.5-decision").kind, "nemotron")
        jev = parse_decider("jev:openrouter:typesafe/jev-1.14")
        self.assertEqual((jev.kind, jev.model), ("jev", "typesafe/jev-1.14"))


class PerceptionTests(unittest.TestCase):
    def test_changed_and_excluded(self):
        prev = bytes(128 * 128)
        cur = bytearray(prev)
        cur[64 * 128 + 64] = 255  # inside block (64,64) with block=64
        regions = changed_regions(prev, bytes(cur), 128, 128, block=64)
        self.assertEqual(regions, [(64, 64)])
        excluded = changed_regions(prev, bytes(cur), 128, 128, block=64,
                                   exclude=(Rect(64, 64, 64, 64),))
        self.assertEqual(excluded, [])


class ModeGateTests(unittest.TestCase):
    def test_modes(self):
        click = Action(kind="click", text="")
        elem = Action(kind="press", text="", target="element")
        self.assertFalse(mode_allows(ActuationMode.GUIDE, click))
        self.assertTrue(mode_allows(ActuationMode.GUIDE, Action(kind="point")))
        self.assertFalse(mode_allows(ActuationMode.BACKGROUND, click))
        self.assertTrue(mode_allows(ActuationMode.BACKGROUND, elem))

    def test_credential_never_typed(self):
        self.assertTrue(is_credential_text("my password is x"))
        _, decision, _ = classify(Action(kind="type", text="password: hunter2"))
        self.assertEqual(decision, GateDecision.BLOCK)


class DeciderCalibrationTests(unittest.TestCase):
    def test_temperature_shrinks_confidence(self):
        self.assertLess(calibrate(0.99, temperature=2.0), 0.99)
        self.assertGreater(calibrate(0.99, temperature=2.0), 0.5)

    def test_abstain_band(self):
        j = judged(0.5, ModelCalibration(temperature=1.0, accept=0.9, reject=0.1))
        self.assertFalse(j.value)  # abstains -> False (fall back), never guesses True
        self.assertIn("abstain", j.reason)


class SupersedeTests(unittest.TestCase):
    def test_supersede_mid_task(self):
        m = SessionMachine()
        for ev in ("session.start", "notice.ack", "consent.granted", "speech.heard", "plan.ready"):
            m.transition(ev)
        self.assertEqual(m.state, SessionState.ACTING)
        self.assertTrue(m.supersede())
        self.assertEqual(m.state, SessionState.LISTENING)
        self.assertEqual(m.superseded_count, 1)
        self.assertFalse(m.supersede())  # no-op outside task states


class TimingTests(unittest.TestCase):
    def test_timing_payload(self):
        p = timing_payload(observe=1.23456, inference=42)
        self.assertEqual(p["observe"], 1.235)
        with self.assertRaises(ValueError):
            timing_payload(bogus=1)


if __name__ == "__main__":
    unittest.main()
