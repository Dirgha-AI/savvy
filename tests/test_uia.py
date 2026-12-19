"""UIA driver tests: pure parser, find, element table, injected dump function.

No real Windows automation: UiaDriver takes dump_fn so tests never spawn
PowerShell.
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.drivers.uia import (  # noqa: E402
    MAX_ELEMENTS, UiaDriver, _PS_SCRIPT, find, parse_dump,
)

ELEMENTS = [
    {"ref": 1, "role": "Window", "name": "Untitled - Notepad",
     "bounds": [0, 0, 800, 600], "enabled": True, "offscreen": False},
    {"ref": 2, "role": "Edit", "name": "Text Editor",
     "bounds": [10, 40, 780, 500], "enabled": True, "offscreen": False},
    {"ref": 3, "role": "Button", "name": "Save",
     "bounds": [700, 10, 60, 24], "enabled": False, "offscreen": False},
]


class ParseDumpTests(unittest.TestCase):
    def test_plain_array(self):
        tree = parse_dump(json.dumps(ELEMENTS))
        self.assertEqual([e["ref"] for e in tree], [1, 2, 3])
        self.assertEqual(tree[2]["role"], "Button")
        self.assertFalse(tree[2]["enabled"])
        self.assertEqual(tree[0]["bounds"], [0, 0, 800, 600])

    def test_banner_line_and_single_object(self):
        text = ("Windows PowerShell\nCopyright (C) Microsoft Corporation.\n"
                + json.dumps(ELEMENTS[0]))
        tree = parse_dump(text)
        self.assertEqual(len(tree), 1)
        self.assertEqual(tree[0]["name"], "Untitled - Notepad")

    def test_type_coercion_and_missing_fields(self):
        text = json.dumps([
            {"role": "Button", "name": 7, "bounds": ["1", 2.9, None, "bad"],
             "enabled": "true", "offscreen": 0},
            {"role": "Edit", "bounds": {"x": 1, "y": 2, "w": 3, "h": 4}},
        ])
        tree = parse_dump(text)
        self.assertEqual(tree[0]["ref"], 1)
        self.assertEqual(tree[0]["name"], "7")
        self.assertEqual(tree[0]["bounds"], [1, 2, 0, 0])
        self.assertTrue(tree[0]["enabled"])
        self.assertFalse(tree[0]["offscreen"])
        self.assertEqual(tree[1]["ref"], 2)
        self.assertEqual(tree[1]["name"], "")
        self.assertEqual(tree[1]["bounds"], [1, 2, 3, 4])
        self.assertFalse(tree[1]["enabled"])

    def test_bad_and_duplicate_refs_are_renumbered(self):
        tree = parse_dump(json.dumps([
            {"role": "A", "ref": "x"},
            {"role": "B"},
            {"role": "C", "ref": 2},
            {"role": "D"},
        ]))
        self.assertEqual([e["ref"] for e in tree], [1, 2, 3, 4])

    def test_drops_entries_without_role(self):
        tree = parse_dump(json.dumps([
            {"name": "ghost"}, {"role": "   "}, {"role": "Button", "name": "ok"},
        ]))
        self.assertEqual(len(tree), 1)
        self.assertEqual(tree[0]["name"], "ok")

    def test_caps_at_max_elements(self):
        rows = [{"role": "Button", "name": f"b{i}"} for i in range(MAX_ELEMENTS + 5)]
        self.assertEqual(len(parse_dump(json.dumps(rows))), MAX_ELEMENTS)

    def test_malformed_returns_empty(self):
        for text in ("", "not json", "[{bad json", None, json.dumps({"no": "array"})):
            with self.subTest(text=text):
                self.assertEqual(parse_dump(text), [])


class FindTests(unittest.TestCase):
    def setUp(self):
        self.tree = parse_dump(json.dumps(ELEMENTS))

    def test_find_by_name_case_insensitive(self):
        self.assertEqual(find(self.tree, "save")["ref"], 3)
        self.assertEqual(find(self.tree, "  SAVE ")["ref"], 3)

    def test_find_by_role(self):
        self.assertEqual(find(self.tree, "save", role="button")["ref"], 3)
        self.assertIsNone(find(self.tree, "save", role="Edit"))
        self.assertIsNone(find(self.tree, "nope"))

    def test_find_handles_garbage_tree(self):
        self.assertIsNone(find(None, "save"))
        self.assertIsNone(find([None, "x", {}], "save"))


class DriverTests(unittest.TestCase):
    def _driver(self, result=None, error=None, calls=None):
        def fake_dump(**kwargs):
            if calls is not None:
                calls.append(kwargs)
            if error is not None:
                raise error
            return result
        return UiaDriver(dump_fn=fake_dump)

    def test_refresh_snapshot_describe_and_table(self):
        calls = []
        drv = self._driver(parse_dump(json.dumps(ELEMENTS)), calls=calls)
        tree = drv.refresh()
        self.assertEqual(len(tree), 3)
        self.assertEqual(calls, [{"max_depth": 4, "timeout_s": 30}])
        self.assertIsNone(drv.last_error)
        self.assertEqual(drv.to_element_table(), {1, 2, 3})
        self.assertIn("Button", drv.describe(3))
        self.assertIn("Save", drv.describe(3))
        self.assertIn("disabled", drv.describe(3))
        self.assertEqual(drv.describe(99), "#99 not found")

    def test_max_depth_is_passed_through(self):
        calls = []
        drv = UiaDriver(dump_fn=lambda **kw: calls.append(kw) or [],
                        max_depth=1, timeout_s=5)
        drv.refresh()
        self.assertEqual(calls, [{"max_depth": 1, "timeout_s": 5}])

    def test_failure_fails_closed(self):
        drv = self._driver(error=RuntimeError("boom"))
        self.assertEqual(drv.refresh(), [])
        self.assertEqual(drv.tree, [])
        self.assertIn("boom", drv.last_error)

    def test_non_list_dump_fails_closed(self):
        drv = self._driver(result="nonsense")
        self.assertEqual(drv.refresh(), [])
        self.assertEqual(drv.to_element_table(), set())
        self.assertIn("list", drv.last_error)

    def test_last_error_clears_after_success(self):
        state = {"fail": True}

        def flaky(**kwargs):
            if state["fail"]:
                raise OSError("no powershell")
            return parse_dump(json.dumps(ELEMENTS))

        drv = UiaDriver(dump_fn=flaky)
        drv.refresh()
        self.assertIsNotNone(drv.last_error)
        state["fail"] = False
        drv.refresh()
        self.assertIsNone(drv.last_error)
        self.assertEqual(drv.to_element_table(), {1, 2, 3})

    def test_ps_script_is_read_only(self):
        self.assertIn("System.Windows.Automation", _PS_SCRIPT)
        self.assertIn("ConvertTo-Json", _PS_SCRIPT)
        self.assertNotIn("InvokePattern", _PS_SCRIPT)


if __name__ == "__main__":
    unittest.main()
