"""Help docs tests: grouping, dedupe, Markdown, search ranking, persistence.

Fake Elements only -- no driver, no screen, no PowerShell.
"""
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.helpdocs import (  # noqa: E402
    DISCLAIMER, AppHelp, ControlDoc, HelpIndex, build_app_help, load,
    render_markdown, save,
)
from savvy.locate import Element  # noqa: E402


def el(ref, role, name, bounds=(0, 0, 10, 10), **extra):
    """A fake fused Element; extra keys emulate optional driver fields."""
    element = Element(ref=ref, source="uia", role=role, name=name,
                      bounds=bounds, enabled=True, score=1.0)
    for key, value in extra.items():
        setattr(element, key, value)
    return element


def control(ref, name, purpose="likely does something unrelated"):
    return ControlDoc(ref=ref, name=name, role="Button", kind="button",
                      purpose=purpose, rect=(0, 0, 10, 10))


class BuildTests(unittest.TestCase):
    def test_groups_by_driver_section(self):
        help = build_app_help(
            [el(1, "Button", "Save", group="Toolbar"),
             el(2, "Button", "Open", group="Toolbar"),
             el(3, "Text", "Ready", group="Status bar")],
            app="Notepad", window="Untitled", captured_at="2026-01-01T00:00:00Z")
        self.assertEqual(help.sections,
                         {"Toolbar": [1, 2], "Status bar": [3]})
        self.assertEqual([c.ref for c in help.controls], [1, 2, 3])

    def test_groups_by_kind_without_sections(self):
        help = build_app_help(
            [el(1, "Button", "Save"), el(2, "Edit", "Filename"),
             el(3, "Button", "Open")],
            app="Notepad", window="Untitled")
        self.assertEqual(help.sections, {"button": [1, 3], "input": [2]})

    def test_mixed_section_and_kind(self):
        help = build_app_help(
            [el(1, "Button", "Save", group="Toolbar"),
             el(2, "Button", "Open")],
            app="Notepad", window="Untitled")
        self.assertEqual(help.sections, {"Toolbar": [1], "button": [2]})

    def test_dedupe_identical_controls(self):
        help = build_app_help(
            [el(1, "Button", "Save", (0, 0, 10, 10)),
             el(2, "Button", "Save", (0, 0, 10, 10)),
             el(3, "Button", "Save", (0, 50, 10, 10))],
            app="Notepad", window="Untitled")
        self.assertEqual([c.ref for c in help.controls], [1, 3])
        self.assertEqual(help.sections["button"], [1, 3])

    def test_purpose_is_a_prefixed_guess_and_capture_is_iso_utc(self):
        help = build_app_help([el(1, "Button", "Save")], app="A", window="W")
        self.assertTrue(help.controls[0].purpose.startswith("likely"))
        self.assertRegex(help.captured_at,
                         re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"))

    def test_empty_elements(self):
        help = build_app_help([], app="A", window="W")
        self.assertEqual((help.controls, help.sections), ([], {}))


class MarkdownTests(unittest.TestCase):
    def test_each_control_once_plus_disclaimer(self):
        help = build_app_help(
            [el(1, "Button", "Save"), el(2, "Edit", "Filename"),
             el(3, "Button", "Open")],
            app="Notepad", window="Untitled - Notepad",
            captured_at="2026-01-01T00:00:00Z")
        text = render_markdown(help)
        self.assertIn("# Notepad help", text)
        self.assertIn("Captured: 2026-01-01T00:00:00Z", text)
        self.assertIn("Sections seen: button, input", text)
        self.assertIn(DISCLAIMER, text)
        self.assertIn("accessibility snapshot", text)
        for item in help.controls:
            self.assertEqual(text.count(f"#{item.ref} "), 1, item)
            self.assertEqual(text.count(f"**{item.name}**"), 1, item)


class SearchTests(unittest.TestCase):
    def index(self):
        doc = AppHelp(app="A", window="W", captured_at="2026-01-01T00:00:00Z",
                      controls=[control(1, "Save file"),
                                control(2, "File save dialog"),
                                control(3, "Save")],
                      sections={"button": [1, 2, 3]})
        return HelpIndex([doc])

    def test_ranking_exact_then_all_tokens_then_any(self):
        results = self.index().search("save file")
        self.assertEqual([ref for ref, _, _ in results], [1, 2, 3])
        self.assertAlmostEqual(results[0][2], 3.0)
        self.assertAlmostEqual(results[1][2], 2.2)
        self.assertAlmostEqual(results[2][2], 1.0)

    def test_ties_break_by_ref(self):
        doc = AppHelp(app="A", window="W", captured_at="t",
                      controls=[control(5, "Save"), control(2, "Save")],
                      sections={})
        results = HelpIndex([doc]).search("save")
        self.assertEqual([ref for ref, _, _ in results], [2, 5])

    def test_purpose_matches_half_weight(self):
        doc = AppHelp(app="A", window="W", captured_at="t",
                      controls=[control(1, "Export",
                                        purpose='likely opens "save file"'),
                                control(2, "Close")],
                      sections={})
        results = HelpIndex([doc]).search("save file")
        self.assertEqual([ref for ref, _, _ in results], [1])

    def test_empty_query_and_limit(self):
        index = self.index()
        self.assertEqual(index.search(""), [])
        self.assertEqual(index.search("   "), [])
        self.assertEqual(index.search("save", limit=0), [])
        self.assertEqual(len(index.search("save", limit=1)), 1)


class PersistenceTests(unittest.TestCase):
    def build(self):
        return build_app_help(
            [el(1, "Button", "Save", (10, 10, 50, 20)),
             el(2, "Edit", "Filename", (10, 40, 200, 20))],
            app="Notepad", window="Untitled - Notepad",
            captured_at="2026-01-01T00:00:00Z")

    def test_save_load_roundtrip(self):
        help_doc = self.build()
        with tempfile.TemporaryDirectory() as tmp:
            path = save(Path(tmp), help_doc)
            self.assertEqual(path.name, "notepad.json")
            index = load(Path(tmp))
        self.assertEqual(len(index.docs), 1)
        loaded = index.docs[0]
        self.assertEqual(loaded, help_doc)
        self.assertEqual(loaded.controls[0].rect, (10, 10, 50, 20))
        results = index.search("filename")
        self.assertEqual((results[0][0], results[0][1]), (2, "Filename"))

    def test_load_missing_dir_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            index = load(Path(tmp) / "nope")
        self.assertEqual(index.docs, [])

    def test_load_rejects_missing_top_level_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "broken.json"
            path.write_text(json.dumps({"app": "A", "window": "W",
                                        "captured_at": "t", "sections": {}}),
                            encoding="utf-8")
            with self.assertRaises(ValueError) as caught:
                load(Path(tmp))
        self.assertIn("controls", str(caught.exception))

    def test_load_rejects_broken_control(self):
        good = self.build()
        payload = {"app": good.app, "window": good.window,
                   "captured_at": good.captured_at,
                   "controls": [{"ref": 1, "name": "Save", "role": "Button",
                                 "kind": "button", "purpose": "likely x"}],
                   "sections": {}}
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "broken.json").write_text(json.dumps(payload),
                                                   encoding="utf-8")
            with self.assertRaises(ValueError) as caught:
                load(Path(tmp))
        self.assertIn("rect", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
