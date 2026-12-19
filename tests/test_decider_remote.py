"""Unit tests for RemoteDecider / FakeDeciderTransport (no network)."""
import json
import unittest
from unittest import mock

from savvy.decider import ModelCalibration
from savvy.decider_remote import RemoteDecider


class FakeDeciderTransport:
    """Scripted transport: pops replies in order and records every request."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def complete(self, messages, model, max_tokens=64):
        self.calls.append({"messages": messages, "model": model, "max_tokens": max_tokens})
        if not self.replies:
            raise AssertionError("FakeDeciderTransport ran out of scripted replies")
        return self.replies.pop(0)


def reply(choice="open", probability=0.9, reason="matches"):
    return json.dumps({"choice": choice, "probability": probability, "reason": reason})


class RemoteDeciderTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("network call in unit test"),
        )
        self.urlopen = patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.urlopen.assert_not_called)

    def make(self, *replies, calibration=ModelCalibration()):
        transport = FakeDeciderTransport(replies)
        return RemoteDecider(transport, "vendor:model", calibration=calibration), transport

    # --- valid output -------------------------------------------------------

    def test_valid_json_returns_calibrated_judgment(self):
        decider, transport = self.make(reply("open", 0.9, "matches"))
        j = decider.judge("Which option?", ["open", "close"])
        self.assertTrue(j.value)
        self.assertEqual(j.name, "judge")
        self.assertAlmostEqual(j.confidence, 0.9)
        self.assertIn("matches", j.reason)
        self.assertEqual(decider.calls, 1)
        self.assertEqual(decider.errors, 0)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0]["model"], "vendor:model")
        self.assertEqual(transport.calls[0]["max_tokens"], 64)
        self.assertEqual(decider.last_raw, reply("open", 0.9, "matches"))

    def test_low_probability_is_false(self):
        decider, _ = self.make(reply("open", 0.1, "weak"))
        j = decider.judge("Which option?", ["open", "close"])
        self.assertFalse(j.value)
        self.assertAlmostEqual(j.confidence, 0.1)

    # --- strict validation: fail closed ------------------------------------

    def assert_fails_closed(self, raw):
        decider, _ = self.make(raw)
        j = decider.judge("Which option?", ["open", "close"])
        self.assertFalse(j.value)
        self.assertEqual(j.name, "judge")
        self.assertEqual(j.reason, "invalid judge output; fail closed")
        self.assertIsNone(j.confidence)
        self.assertEqual(decider.errors, 1)
        self.assertEqual(decider.calls, 1)

    def test_invalid_json_fails_closed(self):
        self.assert_fails_closed("not json at all")

    def test_unknown_choice_fails_closed(self):
        self.assert_fails_closed(reply("delete-everything", 0.9, "off list"))

    def test_probability_out_of_range_fails_closed(self):
        self.assert_fails_closed(reply("open", 2.0, "overconfident"))

    def test_missing_reason_fails_closed(self):
        self.assert_fails_closed(json.dumps({"choice": "open", "probability": 0.9}))

    def test_non_object_json_fails_closed(self):
        self.assert_fails_closed(json.dumps(["open", 0.9, "matches"]))

    def test_empty_options_fails_closed_without_calling_transport(self):
        decider, transport = self.make()
        j = decider.judge("Which option?", [])
        self.assertFalse(j.value)
        self.assertEqual(j.reason, "invalid judge output; fail closed")
        self.assertEqual(decider.errors, 1)
        self.assertEqual(decider.calls, 0)
        self.assertEqual(transport.calls, [])

    def test_transport_exception_fails_closed(self):
        class Exploding:
            def complete(self, messages, model, max_tokens=64):
                raise RuntimeError("connection refused")

        decider = RemoteDecider(Exploding(), "vendor:model")
        j = decider.judge("Which option?", ["open"])
        self.assertFalse(j.value)
        self.assertEqual(j.reason, "invalid judge output; fail closed")
        self.assertEqual(decider.errors, 1)

    # --- calibration --------------------------------------------------------

    def test_calibration_shrinks_confidence(self):
        decider, _ = self.make(reply("open", 0.9, "matches"), calibration=ModelCalibration(temperature=2.0))
        j = decider.judge("Which option?", ["open", "close"])
        self.assertAlmostEqual(j.confidence, 0.75, places=6)
        self.assertLess(j.confidence, 0.9)

    # --- yes/no questions ---------------------------------------------------

    def test_speech_for_me_maps_yes_and_no(self):
        decider, _ = self.make(reply("yes", 0.9), reply("no", 0.9))
        self.assertTrue(decider.speech_for_me("Savvy, open settings").value)
        self.assertFalse(decider.speech_for_me("just chatting to a friend").value)
        self.assertEqual(decider.calls, 2)
        self.assertEqual(decider.errors, 0)

    def test_is_risky_maps_yes_and_no(self):
        decider, _ = self.make(reply("yes", 0.9), reply("no", 0.9))
        self.assertTrue(decider.is_risky("delete the production database").value)
        self.assertFalse(decider.is_risky("read the clock").value)

    # --- bookkeeping --------------------------------------------------------

    def test_calls_and_errors_accumulate(self):
        decider, transport = self.make(reply("open", 0.9), "garbage", reply("close", 0.9))
        decider.judge("q", ["open", "close"])
        decider.judge("q", ["open", "close"])
        decider.judge("q", ["open", "close"])
        self.assertEqual(decider.calls, 3)
        self.assertEqual(decider.errors, 1)
        self.assertEqual(len(transport.calls), 3)

    def test_last_raw_truncated_to_300_chars(self):
        decider, _ = self.make("x" * 400)
        decider.judge("q", ["open"])
        self.assertEqual(len(decider.last_raw), 300)
        self.assertEqual(decider.last_raw, "x" * 300)

    # --- prompt builder -----------------------------------------------------

    def test_prompt_is_deterministic_and_strict(self):
        decider, _ = self.make()
        first = decider._prompt("Which option?", ["open", "close"])
        second = decider._prompt("Which option?", ["open", "close"])
        self.assertEqual(first, second)
        self.assertNotEqual(first, decider._prompt("Other question?", ["open", "close"]))
        self.assertEqual([m["role"] for m in first], ["system", "user"])
        self.assertIn("JSON", first[0]["content"])
        self.assertIn("Which option?", first[1]["content"])
        self.assertIn("- open", first[1]["content"])
        self.assertIn("- close", first[1]["content"])


if __name__ == "__main__":
    unittest.main()
