"""Voice-command grammar tests: 100-utterance corpus, slots, ambiguity, negation.

Pure parser tests; no audio, no model, no network.
"""
import json
import sys
import unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.gate import Action, GateDecision, Risk, classify  # noqa: E402
from savvy.voice_grammar import (  # noqa: E402
    CONFIDENCE_THRESHOLD,
    INTENTS,
    command_to_action,
    parse_voice_command,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "voice_utterances.jsonl"


def load_corpus() -> list[dict]:
    return [
        json.loads(line)
        for line in FIXTURE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


class CorpusTests(unittest.TestCase):
    """The S13 gate: 100 labelled utterances, at least 95% intent accuracy."""

    def test_corpus_has_100_labelled_utterances(self):
        rows = load_corpus()
        self.assertEqual(len(rows), 100)
        counts = Counter(row["intent"] for row in rows)
        self.assertEqual(set(counts), set(INTENTS))
        self.assertTrue(all(count == 10 for count in counts.values()))
        for row in rows:
            self.assertIn("id", row)
            self.assertIn("utterance", row)
            self.assertIn("slots", row)

    def test_intent_accuracy_at_least_95_percent(self):
        rows = load_corpus()
        correct = 0
        intent_failures = []
        slot_failures = []
        for row in rows:
            command = parse_voice_command(row["utterance"])
            if command.intent == row["intent"]:
                correct += 1
            else:
                intent_failures.append(
                    (row["id"], row["intent"], command.intent, command.clarification)
                )
            for key, expected in row["slots"].items():
                if command.slots.get(key) != expected:
                    slot_failures.append(
                        (row["id"], key, expected, command.slots.get(key))
                    )
        accuracy = correct / len(rows)
        print(
            f"\nvoice command intent accuracy: {correct}/{len(rows)} = {accuracy:.1%}; "
            f"slot mismatches: {len(slot_failures)}"
        )
        self.assertGreaterEqual(
            accuracy, 0.95,
            f"intent accuracy {accuracy:.1%} below 95%; failures={intent_failures}",
        )
        self.assertEqual(intent_failures, [])
        self.assertEqual(slot_failures, [])


class SlotTests(unittest.TestCase):
    def test_numbers_currency_units(self):
        spend = parse_voice_command("pay twenty five dollars to alice")
        self.assertEqual(spend.intent, "spend")
        self.assertEqual(spend.slots["amount"], 25)
        self.assertEqual(spend.slots["currency"], "USD")
        self.assertEqual(spend.slots["target"], "alice")

        scaled = parse_voice_command("spend 1.5k rupees on hosting")
        self.assertEqual(scaled.slots["amount"], 1500)
        self.assertEqual(scaled.slots["currency"], "INR")
        self.assertEqual(scaled.slots["target"], "hosting")

        scroll = parse_voice_command("scroll down 2 pages")
        self.assertEqual(scroll.slots, {"direction": "down", "amount": 2, "unit": "page"})

        pixels = parse_voice_command("scroll up 500 pixels")
        self.assertEqual(pixels.slots, {"direction": "up", "amount": 500, "unit": "pixel"})

    def test_click_count_and_button(self):
        double = parse_voice_command("double click the folder")
        self.assertEqual(double.slots, {"count": 2, "target": "folder"})
        right = parse_voice_command("right click the desktop")
        self.assertEqual(right.slots, {"button": "right", "target": "desktop"})
        repeated = parse_voice_command("click save 3 times")
        self.assertEqual(repeated.slots, {"count": 3, "target": "save"})

    def test_type_text_and_target(self):
        quoted = parse_voice_command('type "Hello, World!" into the name field')
        self.assertEqual(quoted.slots["text"], "Hello, World!")
        self.assertEqual(quoted.slots["target"], "name field")
        plain = parse_voice_command("type hello world")
        self.assertEqual(plain.slots, {"text": "hello world"})

    def test_open_preserves_url_target(self):
        command = parse_voice_command("open https://example.com/docs")
        self.assertEqual(command.intent, "open")
        self.assertEqual(command.slots["target"], "https://example.com/docs")

    def test_multilingual_normalization(self):
        upper = parse_voice_command("ÉCRIS Bonjour")
        self.assertEqual(upper.intent, "type")
        self.assertEqual(upper.slots["text"], "Bonjour")

        german = parse_voice_command("LÖSCHE die Datei")
        self.assertEqual(german.intent, "delete")
        self.assertEqual(german.slots["target"].lower(), "datei")

        hindi = parse_voice_command("हटाओ रिपोर्ट")
        self.assertEqual(hindi.intent, "delete")
        self.assertEqual(hindi.slots["target"], "रिपोर्ट")

        spanish = parse_voice_command("abre la calculadora")
        self.assertEqual(spanish.intent, "open")
        self.assertEqual(spanish.slots["target"], "calculadora")


class ClarificationTests(unittest.TestCase):
    def test_missing_required_slots_clarify(self):
        cases = {
            "open": "open",
            "click": "click",
            "type": "type",
            "scroll": "scroll",
            "run": "run",
            "spend": "pay alice",
            "delete": "delete",
            "confirm": "confirm",
        }
        for intent, utterance in cases.items():
            with self.subTest(intent=intent):
                command = parse_voice_command(utterance)
                self.assertEqual(command.intent, intent)
                self.assertTrue(command.clarification)
                self.assertLess(command.confidence, CONFIDENCE_THRESHOLD)
                self.assertTrue(command.needs_clarification)

    def test_disjunction_is_ambiguous(self):
        command = parse_voice_command("open or run the report")
        self.assertEqual(command.intent, "open")
        self.assertEqual(command.alternatives, ("open", "run"))
        self.assertLess(command.confidence, CONFIDENCE_THRESHOLD)
        self.assertIn("open", command.clarification)
        self.assertIn("run", command.clarification)
        self.assertTrue(command.needs_clarification)

        other = parse_voice_command("click or type save")
        self.assertEqual(other.alternatives, ("click", "type"))
        self.assertLess(other.confidence, CONFIDENCE_THRESHOLD)

    def test_unknown_utterance_fails_closed(self):
        command = parse_voice_command("purple elephant")
        self.assertEqual(command.intent, "unknown")
        self.assertEqual(command.confidence, 0.0)
        self.assertTrue(command.needs_clarification)
        self.assertTrue(command.clarification)

        empty = parse_voice_command("   ")
        self.assertEqual(empty.intent, "unknown")
        self.assertTrue(empty.needs_clarification)

    def test_payload_containing_or_is_not_ambiguous(self):
        command = parse_voice_command("type open or closed")
        self.assertEqual(command.intent, "type")
        self.assertFalse(command.needs_clarification)
        self.assertEqual(command.slots["text"], "open or closed")


class NegationTests(unittest.TestCase):
    def test_negated_commands_become_cancel(self):
        for utterance, action in (
            ("don't delete that file", "delete"),
            ("do not pay alice", "spend"),
            ("never remove backup", "delete"),
        ):
            with self.subTest(utterance=utterance):
                command = parse_voice_command(utterance)
                self.assertEqual(command.intent, "cancel")
                self.assertTrue(command.slots["negated"])
                self.assertEqual(command.slots["action"], action)
                self.assertFalse(command.needs_clarification)

    def test_cancel_words(self):
        for utterance in ("cancel", "stop", "abort", "never mind"):
            with self.subTest(utterance=utterance):
                command = parse_voice_command(utterance)
                self.assertEqual(command.intent, "cancel")
                self.assertFalse(command.needs_clarification)


class GateMappingTests(unittest.TestCase):
    def test_command_to_action_goes_through_gate_classes(self):
        spend_action = command_to_action(parse_voice_command("pay 20 dollars to alice"))
        risk, decision, _ = classify(spend_action)
        self.assertEqual(risk, Risk.SPEND)
        self.assertEqual(decision, GateDecision.CONFIRM)

        delete_action = command_to_action(parse_voice_command("delete report.pdf"))
        risk, decision, _ = classify(delete_action)
        self.assertEqual(risk, Risk.DESTRUCTIVE)
        self.assertEqual(decision, GateDecision.CONFIRM)

        run_action = command_to_action(parse_voice_command("run rm -rf /"))
        self.assertEqual(run_action.kind, "script")
        self.assertEqual(classify(run_action)[1], GateDecision.BLOCK)

        credential_action = command_to_action(
            parse_voice_command("type my password is hunter2")
        )
        self.assertEqual(credential_action.kind, "type")
        self.assertEqual(classify(credential_action)[1], GateDecision.BLOCK)

        open_action = command_to_action(parse_voice_command("open settings"))
        self.assertEqual(open_action, Action(kind="open", text="settings", target=""))
        self.assertEqual(classify(open_action)[1], GateDecision.ALLOW)

        click_action = command_to_action(parse_voice_command("click save"))
        risk, decision, _ = classify(click_action)
        self.assertEqual(risk, Risk.WRITE)
        self.assertEqual(decision, GateDecision.ALLOW)


if __name__ == "__main__":
    unittest.main()
