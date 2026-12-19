"""GUI-Actor verifier tests: tolerant JSON parsing, threshold boundaries,
risk guards, no-model fallback and guarded_click composition.

A scripted fake transport stands in for the model; no network, no screen.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.gate import Action, GateDecision, Risk, classify  # noqa: E402
from savvy.gui_actor_verify import (  # noqa: E402
    ClickCandidate, GuiActorVerifier, NoModelVerifier, guard_click, guarded_click,
)
from savvy.locate import Element  # noqa: E402


class FakeTransport:
    """Scripted stream chunks; records the prompt it was given."""

    def __init__(self, *chunks):
        self.chunks = chunks
        self.calls = []

    def stream(self, messages, model):
        self.calls.append((messages, model))
        yield from self.chunks


def element(bounds=(10, 10, 100, 40), enabled=True, ref=3):
    return Element(ref=ref, source="uia", role="Button", name="Pay",
                   bounds=bounds, enabled=enabled, score=1.0)


_DEFAULT_ELEMENT = object()


def candidate(kind="click", text="", instruction="click the Pay button",
              elem=_DEFAULT_ELEMENT, point=(50, 20), target="element"):
    if elem is _DEFAULT_ELEMENT:
        elem = element()
    return ClickCandidate(instruction=instruction, element=elem, point=point,
                          action=Action(kind=kind, text=text, target=target))


def verifier(reply_text, threshold=0.5):
    return GuiActorVerifier(FakeTransport(reply_text), "fake:model", threshold)


class ParsingTests(unittest.TestCase):
    def test_plain_json_accepts(self):
        verdict = verifier('{"match": 0.9, "reason": "point on the Pay button"}') \
            .verify(candidate())
        self.assertTrue(verdict.ok)
        self.assertEqual(verdict.confidence, 0.9)
        self.assertIn("Pay button", verdict.reason)
        self.assertEqual(verdict.element_ref, 3)

    def test_fenced_json_is_parsed(self):
        text = '```json\n{"match": 0.8, "reason": "fenced"}\n```'
        self.assertTrue(verifier(text).verify(candidate()).ok)

    def test_prose_wrapped_json_is_parsed(self):
        text = 'Sure. Verdict:\n{"match": 0.7, "reason": "prose"}\nDone.'
        verdict = verifier(text).verify(candidate())
        self.assertTrue(verdict.ok)
        self.assertAlmostEqual(verdict.confidence, 0.7)

    def test_garbage_fails_closed(self):
        verdict = verifier("I think it probably matches?").verify(candidate())
        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.confidence, 0.0)

    def test_malformed_match_fails_closed(self):
        for text in ('{"match": "high"}', '{"match": true}',
                     '{"reason": "no score"}', '{"match": NaN}',
                     '{"match": 1.5}'):
            with self.subTest(text=text):
                self.assertFalse(verifier(text).verify(candidate()).ok)

    def test_transport_error_fails_closed(self):
        class Boom:
            def stream(self, messages, model):
                raise RuntimeError("offline")

        verdict = GuiActorVerifier(Boom(), "fake:model").verify(candidate())
        self.assertFalse(verdict.ok)
        self.assertIn("offline", verdict.reason)

    def test_prompt_carries_instruction_element_and_point(self):
        transport = FakeTransport('{"match": 1.0, "reason": "ok"}')
        GuiActorVerifier(transport, "fake:model") \
            .verify(candidate(instruction="click Pay at (50, 20)"))
        messages, model = transport.calls[0]
        joined = " ".join(message["content"] for message in messages)
        self.assertIn("click Pay", joined)
        self.assertIn('"Pay"', joined)
        self.assertIn("(50, 20)", joined)
        self.assertEqual(model, "fake:model")


class ThresholdTests(unittest.TestCase):
    def test_exactly_at_threshold_accepts(self):
        verdict = verifier('{"match": 0.5, "reason": "edge"}', threshold=0.5) \
            .verify(candidate())
        self.assertTrue(verdict.ok)

    def test_below_threshold_rejects_with_reason(self):
        verdict = verifier('{"match": 0.49, "reason": "wrong button"}',
                           threshold=0.5).verify(candidate())
        self.assertFalse(verdict.ok)
        self.assertIn("wrong button", verdict.reason)


class RiskGuardTests(unittest.TestCase):
    def test_spend_with_failing_verifier_never_allows(self):
        spend = candidate(text="pay the invoice")
        self.assertIs(classify(spend.action)[0], Risk.SPEND)
        verdict = verifier('{"match": 0.1, "reason": "wrong target"}').verify(spend)
        self.assertFalse(verdict.ok)
        self.assertIn("spend", verdict.reason)
        self.assertIs(guarded_click(spend, NoModelVerifier()), GateDecision.BLOCK)

    def test_destructive_with_unparseable_reply_never_allows(self):
        destructive = candidate(kind="script", text="delete everything")
        self.assertIs(classify(destructive.action)[0], Risk.DESTRUCTIVE)
        verdict = verifier("no idea").verify(destructive)
        self.assertFalse(verdict.ok)
        self.assertIn("destructive", verdict.reason)

    def test_spend_with_accepting_verifier_passes_verification(self):
        spend = candidate(text="pay the invoice")
        self.assertTrue(
            verifier('{"match": 0.9, "reason": "Pay button"}').verify(spend).ok)


class NoModelTests(unittest.TestCase):
    def test_read_passes_without_a_model(self):
        read = ClickCandidate("what is on screen", None, None, Action(kind="read"))
        self.assertTrue(NoModelVerifier().verify(read).ok)

    def test_write_is_refused_without_a_model(self):
        for action in (Action(kind="click", target="element"),
                       Action(kind="type", text="hello"),
                       Action(kind="api", text="charge card")):
            with self.subTest(action=action):
                verdict = NoModelVerifier().verify(
                    ClickCandidate("do it", element(), (50, 20), action))
                self.assertFalse(verdict.ok)
                self.assertIn(classify(action)[0].value, verdict.reason)

    def test_gui_actor_without_transport_fails_closed(self):
        self.assertFalse(GuiActorVerifier(None, "fake:model").verify(candidate()).ok)


class GuardedClickTests(unittest.TestCase):
    def test_hard_rule_blocks_regardless_of_verifier(self):
        dangerous = candidate(kind="script", text="sudo rm -rf /")
        self.assertIs(classify(dangerous.action)[1], GateDecision.BLOCK)
        permissive = verifier('{"match": 1.0, "reason": "looks fine"}')
        self.assertIs(guarded_click(dangerous, permissive), GateDecision.BLOCK)

    def test_write_requires_ok_verdict(self):
        write = candidate()
        self.assertIs(classify(write.action)[0], Risk.WRITE)
        self.assertIsNot(
            guarded_click(write, verifier('{"match": 0.2, "reason": "wrong"}')),
            GateDecision.ALLOW)
        self.assertIs(
            guarded_click(write, verifier('{"match": 0.9, "reason": "right"}')),
            GateDecision.ALLOW)

    def test_confirm_stays_confirm_when_verified(self):
        spend = candidate(text="pay the invoice")
        result = guard_click(
            spend, verifier('{"match": 0.9, "reason": "Pay button"}'))
        self.assertIs(result.decision, GateDecision.CONFIRM)

    def test_failed_verifier_on_confirm_blocks(self):
        spend = candidate(text="pay the invoice")
        result = guard_click(spend, verifier('{"match": 0.1, "reason": "wrong"}'))
        self.assertIs(result.decision, GateDecision.BLOCK)
        self.assertIn("wrong", result.reason)

    def test_read_needs_no_verifier_call(self):
        read = ClickCandidate("read", None, None, Action(kind="read"))

        class NeverCalled:
            def verify(self, candidate):
                raise AssertionError("read must not hit the verifier")

        self.assertIs(guarded_click(read, NeverCalled()), GateDecision.ALLOW)


class MismatchTests(unittest.TestCase):
    def test_element_point_mismatch_reason_is_surfaced(self):
        text = '{"match": 0.2, "reason": "click point is outside the Pay button"}'
        verdict = verifier(text, threshold=0.5).verify(candidate(point=(500, 500)))
        self.assertFalse(verdict.ok)
        self.assertIn("outside", verdict.reason)


if __name__ == "__main__":
    unittest.main()
