"""Planner tests: line streaming, fail-closed transport, prompt building."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.grammar import LineParser  # noqa: E402
from savvy.planner import (  # noqa: E402
    LinePlanner,
    PlannerError,
    build_plan_prompt,
)

SYSTEM = "You are Savvy's planner."


class FakeTransport:
    """Scripted transport: yields chunks, records what the planner sent."""

    def __init__(self, chunks=(), error=None):
        self.chunks = list(chunks)
        self.error = error
        self.messages = None
        self.model = None
        self.calls = 0

    def stream(self, messages, model):
        self.messages = messages
        self.model = model
        self.calls += 1
        for chunk in self.chunks:
            yield chunk
        if self.error is not None:
            raise self.error


def make_planner(chunks=(), error=None, parser=None, elements=None):
    transport = FakeTransport(chunks, error=error)
    planner = LinePlanner(transport, "fake:scripted", SYSTEM,
                          parser=parser, element_ids=elements)
    return planner, transport


class LinePlannerStreamTests(unittest.TestCase):
    def test_chunk_boundaries_split_mid_line(self):
        planner, _ = make_planner(["click 1", "0 20\nsay ", "hello\n"])
        commands = list(planner.plan("click and speak"))
        self.assertEqual([c.verb for c in commands], ["click", "say"])
        self.assertEqual(commands[0].coords, (10, 20))
        self.assertEqual(commands[1].args, ("hello",))

    def test_command_order_preserved(self):
        planner, _ = make_planner(["move 1 1\nclick 2 2\n", "type hi\n"])
        self.assertEqual([c.verb for c in planner.plan("do things")],
                         ["move", "click", "type"])

    def test_prose_ignored(self):
        planner, _ = make_planner(["I'll click the button now.\nclick 5 5\n"])
        commands = list(planner.plan("click"))
        self.assertEqual([c.verb for c in commands], ["click"])
        self.assertEqual(planner.parser.prose, ["I'll click the button now."])

    def test_element_refs_validated_when_table_given(self):
        parser = LineParser(element_ids={1, 2})
        planner, _ = make_planner(["press #1\npress #9\nfocus #2\n"], parser=parser)
        commands = list(planner.plan("press things"))
        self.assertEqual([(c.verb, c.element_id) for c in commands],
                         [("press", 1), ("focus", 2)])

    def test_last_raw_accumulates(self):
        chunks = ["click 1 1\n", "say hi\n"]
        planner, _ = make_planner(chunks)
        list(planner.plan("go"))
        self.assertEqual(planner.last_raw, "".join(chunks))

    def test_flush_parses_trailing_line_without_newline(self):
        planner, _ = make_planner(["say hi"])
        commands = list(planner.plan("speak"))
        self.assertEqual([(c.verb, c.args) for c in commands], [("say", ("hi",))])

    def test_messages_built_from_system_and_intent_with_context(self):
        planner, transport = make_planner(["say ok\n"])
        list(planner.plan("open settings", context="window: Settings"))
        self.assertEqual(transport.model, "fake:scripted")
        self.assertEqual(transport.messages, [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": "open settings\n\nContext:\nwindow: Settings"},
        ])

    def test_command_count_tracks_yielded_commands(self):
        planner, _ = make_planner(["move 1 1\nclick 2 2\n"])
        list(planner.plan("go"))
        self.assertEqual(planner.command_count, 2)


class LinePlannerFailClosedTests(unittest.TestCase):
    def test_empty_plan_raises(self):
        planner, _ = make_planner(["Just prose, no commands.\n"])
        with self.assertRaises(PlannerError) as caught:
            list(planner.plan("do nothing useful"))
        self.assertEqual(str(caught.exception), "empty plan")
        self.assertEqual(planner.command_count, 0)

    def test_empty_plan_allowed(self):
        planner, _ = make_planner(["Just prose.\n"])
        self.assertEqual(list(planner.plan("chat", allow_empty=True)), [])
        self.assertEqual(planner.command_count, 0)

    def test_transport_error_wrapped_in_planner_error(self):
        planner, _ = make_planner(["click 1 1\n"], error=ConnectionError("boom"))
        with self.assertRaises(PlannerError) as caught:
            list(planner.plan("click"))
        error = caught.exception
        self.assertIsInstance(error, RuntimeError)
        self.assertIn("fake", str(error))
        self.assertIn("boom", str(error))
        self.assertIsInstance(error.__cause__, ConnectionError)


class BuildPlanPromptTests(unittest.TestCase):
    def test_contains_intent_and_grammar(self):
        prompt = build_plan_prompt("open settings and enable dark mode")
        self.assertIn("open settings and enable dark mode", prompt)
        self.assertIn("one command per line", prompt)

    def test_includes_skills_listing(self):
        prompt = build_plan_prompt("scroll down", skills="- scroll: scroll the page")
        self.assertIn("scroll: scroll the page", prompt)

    def test_element_hint_only_when_elements_given(self):
        self.assertNotIn("Element table", build_plan_prompt("press save"))
        prompt = build_plan_prompt("press save", elements={3, 1})
        self.assertIn("Element table", prompt)
        self.assertIn("#1", prompt)
        self.assertIn("#3", prompt)


if __name__ == "__main__":
    unittest.main()
