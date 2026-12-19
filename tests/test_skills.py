"""Skills tests: frontmatter, loading, discovery, matching, rendering."""
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy import skills  # noqa: E402
from savvy.skills import (  # noqa: E402
    PROMPT_LIMIT,
    Skill,
    SkillRegistry,
    discover,
    load_skill,
    match,
    parse_frontmatter,
    render_for_prompt,
)


def make_skill(name, description="does something", keywords=(), path=None,
               body="Body."):
    return Skill(name=name, description=description,
                 path=Path(path or f"{name}/SKILL.md"), body=body,
                 keywords=tuple(keywords))


def write_skill(root, folder, text, filename="SKILL.md"):
    directory = Path(root) / folder
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    path.write_text(text, encoding="utf-8")
    return path


VALID = """\
---
name: {name}
description: {description}
{extra}---

# {name}

Body text for {name}.
"""


class FrontmatterTests(unittest.TestCase):
    def test_normal_block(self):
        text = "---\nname: alpha\ndescription: does things\n---\nBody here\n"
        meta, body = parse_frontmatter(text)
        self.assertEqual(meta, {"name": "alpha", "description": "does things"})
        self.assertEqual(body, "Body here")

    def test_missing_block_returns_text_unchanged(self):
        text = "# Title\n\nname: not-frontmatter\n"
        meta, body = parse_frontmatter(text)
        self.assertEqual(meta, {})
        self.assertEqual(body, text)

    def test_unclosed_block_raises(self):
        with self.assertRaises(ValueError):
            parse_frontmatter("---\nname: alpha\nno closing line\n")

    def test_quoted_values_are_stripped(self):
        text = "---\nname: \"quoted name\"\ndescription: 'single quoted'\n---\n"
        meta, _ = parse_frontmatter(text)
        self.assertEqual(meta["name"], "quoted name")
        self.assertEqual(meta["description"], "single quoted")

    def test_comments_and_blank_lines_ignored(self):
        text = ("---\n# a comment\n\nname: alpha\n# another\ndescription: d\n"
                "not a key value line\n---\nbody\n")
        meta, body = parse_frontmatter(text)
        self.assertEqual(meta, {"name": "alpha", "description": "d"})
        self.assertEqual(body, "body")

    def test_empty_block(self):
        meta, body = parse_frontmatter("---\n---\nbody\n")
        self.assertEqual(meta, {})
        self.assertEqual(body, "body")


class LoadSkillTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="savvy-skills-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_loads_fields_and_body(self):
        path = write_skill(self.root, "a", VALID.format(
            name="alpha", description="does things", extra=""))
        skill = load_skill(path)
        self.assertEqual(skill.name, "alpha")
        self.assertEqual(skill.description, "does things")
        self.assertEqual(skill.path, path)
        self.assertIn("# alpha", skill.body)
        self.assertIn("Body text for alpha.", skill.body)
        self.assertEqual(skill.keywords, ())

    def test_accepts_directory(self):
        write_skill(self.root, "a", VALID.format(
            name="alpha", description="d", extra=""))
        skill = load_skill(self.root / "a")
        self.assertEqual(skill.name, "alpha")

    def test_keywords_comma_separated(self):
        path = write_skill(self.root, "a", VALID.format(
            name="alpha", description="d", extra="keywords: screen, browser\n"))
        self.assertEqual(load_skill(path).keywords, ("screen", "browser"))

    def test_keywords_inline_list(self):
        path = write_skill(self.root, "a", VALID.format(
            name="alpha", description="d",
            extra="keywords: [screen, \"computer use\"]\n"))
        self.assertEqual(load_skill(path).keywords,
                         ("screen", "computer use"))

    def test_missing_name_raises(self):
        path = write_skill(self.root, "a", "---\ndescription: d\n---\nbody\n")
        with self.assertRaises(ValueError):
            load_skill(path)

    def test_missing_description_raises(self):
        path = write_skill(self.root, "a", "---\nname: alpha\n---\nbody\n")
        with self.assertRaises(ValueError):
            load_skill(path)

    def test_no_frontmatter_raises(self):
        path = write_skill(self.root, "a", "# just markdown\n")
        with self.assertRaises(ValueError):
            load_skill(path)


class DiscoverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="savvy-discover-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_sorts_by_name_and_finds_nested(self):
        write_skill(self.root, "z", VALID.format(name="zeta", description="z", extra=""))
        write_skill(self.root, "a", VALID.format(name="alpha", description="a", extra=""))
        write_skill(self.root, "nested/deep",
                    VALID.format(name="middle", description="m", extra=""))
        found = discover(self.root)
        self.assertEqual([s.name for s in found], ["alpha", "middle", "zeta"])

    def test_skips_malformed_with_warning(self):
        write_skill(self.root, "good", VALID.format(name="good", description="g", extra=""))
        write_skill(self.root, "bad", "---\nname: broken\n---\nbody\n")
        write_skill(self.root, "unclosed", "---\nname: half\n")
        err = StringIO()
        with redirect_stderr(err):
            found = discover(self.root)
        self.assertEqual([s.name for s in found], ["good"])
        warnings = err.getvalue()
        self.assertEqual(warnings.count("warning"), 2)
        self.assertIn("bad", warnings)
        self.assertIn("unclosed", warnings)

    def test_missing_root_is_empty(self):
        self.assertEqual(discover(self.root / "does-not-exist"), [])

    def test_cap_limits_number_of_skills(self):
        for index in range(3):
            write_skill(self.root, f"s{index}", VALID.format(
                name=f"skill-{index}", description="d", extra=""))
        with mock.patch.object(skills, "MAX_SKILLS", 2):
            found = discover(self.root)
        self.assertEqual(len(found), 2)


class MatchTests(unittest.TestCase):
    def test_empty_intent_returns_nothing(self):
        skills_list = [make_skill("alpha", "screen helper")]
        self.assertEqual(match(skills_list, ""), [])
        self.assertEqual(match(skills_list, "   "), [])

    def test_keyword_hit_outranks_description_overlap(self):
        keyword_skill = make_skill("kw", "unrelated words", keywords=("deploy",))
        description_skill = make_skill("desc", "deploy helper")
        ranked = match([description_skill, keyword_skill], "deploy the app")
        self.assertEqual([s.name for s in ranked], ["kw", "desc"])

    def test_multiword_keyword_needs_all_words(self):
        skill = make_skill("multi", "x", keywords=("computer use",))
        self.assertEqual([s.name for s in match([skill], "use the computer")],
                         ["multi"])
        self.assertEqual(match([skill], "use only"), [])

    def test_deterministic_tie_breaks_by_name(self):
        delta = make_skill("delta", "screen tool")
        charlie = make_skill("charlie", "screen tool")
        first = match([delta, charlie], "screen")
        second = match([charlie, delta], "screen")
        self.assertEqual([s.name for s in first], ["charlie", "delta"])
        self.assertEqual([s.name for s in first], [s.name for s in second])

    def test_limit_and_no_match(self):
        skills_list = [make_skill(f"s{n}", "screen tool") for n in range(5)]
        self.assertEqual(len(match(skills_list, "screen", limit=2)), 2)
        self.assertEqual(match(skills_list, "quantum"), [])
        self.assertEqual(match(skills_list, "screen", limit=0), [])


class RenderTests(unittest.TestCase):
    def test_empty_renders_nothing(self):
        self.assertEqual(render_for_prompt([]), "")

    def test_listing_has_name_description_and_hint(self):
        text = render_for_prompt([make_skill("alpha", "does a"), make_skill("beta", "does b")])
        self.assertIn("alpha: does a", text)
        self.assertIn("beta: does b", text)
        self.assertIn("use <name>", text)

    def test_capped_at_prompt_limit(self):
        long_skills = [make_skill(f"skill-{n:03d}", "word " * 60) for n in range(100)]
        text = render_for_prompt(long_skills)
        self.assertLessEqual(len(text), PROMPT_LIMIT)
        self.assertTrue(text.endswith("..."))
        self.assertIn("skill-000", text)


class RegistryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="savvy-registry-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        write_skill(self.root, "a", VALID.format(name="alpha", description="screen tool", extra=""))
        write_skill(self.root, "z", VALID.format(name="zeta", description="other", extra=""))

    def test_load_names_get(self):
        registry = SkillRegistry.load(self.root)
        self.assertEqual(registry.names(), ["alpha", "zeta"])
        self.assertEqual(len(registry), 2)
        self.assertEqual(registry.get("zeta").name, "zeta")
        self.assertIsNone(registry.get("missing"))

    def test_match_and_empty(self):
        registry = SkillRegistry.load(self.root)
        self.assertEqual([s.name for s in registry.match("screen")], ["alpha"])
        self.assertEqual(registry.match(""), [])

    def test_direct_construction(self):
        registry = SkillRegistry([make_skill("b", "x"), make_skill("a", "y")])
        self.assertEqual(registry.names(), ["a", "b"])


if __name__ == "__main__":
    unittest.main()
