"""AT-SPI smoke script tests: offline parse, malformed dumps, filtering, find.

No network and no display: every dump is a plain dict and the live serializer
is exercised with a fake accessible object, so gi/D-Bus is never imported.
"""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
for entry in (ROOT / "src", ROOT / "scripts"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

import atspi_smoke  # noqa: E402
from savvy.drivers.atspi import (  # noqa: E402
    find, parse_atspi_dump, to_elements,
)


def leaf(role, name="", description="", states=("SHOWING", "ENABLED"),
         extents=(0, 0, 10, 10)):
    return {"role": role, "name": name, "description": description,
            "states": list(states), "extents": list(extents)}


FIXTURE = {
    "app": "Smoke App",
    "role": "application",
    "name": "Smoke App",
    "states": ["SHOWING", "ENABLED"],
    "extents": [0, 0, 800, 600],
    "children": [
        {
            "role": "frame",
            "name": "Main",
            "states": ["SHOWING", "ENABLED"],
            "extents": [0, 0, 800, 600],
            "children": [
                leaf("push button", "OK"),
                leaf("label", "Hidden", states=["ENABLED"]),
                leaf("entry", "Name", description="Your name"),
            ],
        }
    ],
}


def run_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = atspi_smoke.main(argv)
    return code, out.getvalue(), err.getvalue()


class OfflineCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, name, text):
        path = Path(self.tmp.name) / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_dump_file_prints_summary_and_first_elements(self):
        path = self.write("dump.json", json.dumps(FIXTURE))
        code, out, err = run_main(["--dump-file", str(path), "--limit", "2"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("app: Smoke App", out)
        self.assertIn("nodes: 5", out)
        self.assertIn("elements: 4 visible / 5 total", out)
        self.assertIn("reasons: 0", out)
        element_lines = [line for line in out.splitlines()
                         if line.startswith("#")]
        self.assertEqual(len(element_lines), 2)
        self.assertTrue(element_lines[0].startswith("#1 application"))
        self.assertTrue(element_lines[1].startswith("#2 frame"))

    def test_invalid_json_returns_1(self):
        path = self.write("bad.json", "{not json")
        code, out, err = run_main(["--dump-file", str(path)])
        self.assertEqual(code, 1)
        self.assertIn("cannot read dump", err)
        self.assertEqual(out, "")

    def test_non_dict_dump_fails_closed_but_exits_0(self):
        path = self.write("list.json", "[]")
        code, out, _ = run_main(["--dump-file", str(path)])
        self.assertEqual(code, 0)
        self.assertIn("nodes: 1", out)
        self.assertIn("elements: 0 visible / 1 total", out)
        self.assertIn("reasons: 1", out)
        self.assertIn("expected object, got list", out)

    def test_missing_file_returns_1(self):
        code, _, err = run_main(
            ["--dump-file", str(Path(self.tmp.name) / "absent.json")])
        self.assertEqual(code, 1)
        self.assertIn("cannot read dump", err)

    def test_one_mode_is_required(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            atspi_smoke.main([])


class FakeState:
    def __init__(self, nick):
        self.value_nick = nick


class FakeAccessible:
    """The slice of Atspi.Accessible the serializer reads, without gi."""

    def __init__(self, role, name="", description="", states=(),
                 extents=(0, 0, 10, 10), children=()):
        self.role = role
        self.name = name
        self.description = description
        self.states = [FakeState(nick) for nick in states]
        self.extents = extents
        self.children = list(children)

    def get_role_name(self):
        return self.role

    def get_name(self):
        return self.name

    def get_description(self):
        return self.description

    def get_state_set(self):
        return SimpleNamespace(get_states=lambda: self.states)

    def get_extents(self, coord_type):
        assert coord_type == 0
        return self.extents

    def get_child_count(self):
        return len(self.children)

    def get_child_at_index(self, index):
        return self.children[index]


FAKE_ATSPI = SimpleNamespace(CoordType=SimpleNamespace(SCREEN=0))


class SerializeTests(unittest.TestCase):
    def test_live_node_round_trips_through_the_driver(self):
        app = FakeAccessible(
            "application", "Fake App", states=("showing", "enabled"),
            extents=(0, 0, 400, 300),
            children=[
                FakeAccessible("push button", "Go",
                               states=("showing", "enabled"),
                               extents=(10, 20, 60, 24)),
                FakeAccessible("label", "Dead", states=("enabled",),
                               extents=(0, 0, 0, 0)),
            ])
        dump = atspi_smoke.serialize_accessible(app, FAKE_ATSPI)
        self.assertEqual(dump["states"], ["SHOWING", "ENABLED"])
        self.assertEqual(dump["extents"], [0, 0, 400, 300])
        self.assertEqual(len(dump["children"]), 2)

        snapshot = parse_atspi_dump(dump)
        self.assertEqual(snapshot.reasons, ())
        self.assertEqual([e.name for e in to_elements(snapshot)],
                         ["Fake App", "Go"])

    def test_depth_cap_stops_the_walk(self):
        deep = FakeAccessible("label", "deep")
        for index in range(4):
            deep = FakeAccessible("panel", f"p{index}", children=[deep])
        dump = atspi_smoke.serialize_accessible(deep, FAKE_ATSPI, max_depth=2)
        self.assertEqual(dump["children"][0]["children"][0]["role"], "panel")
        self.assertNotIn("children",
                         dump["children"][0]["children"][0])

    def test_node_budget_stops_the_walk(self):
        app = FakeAccessible("application", "root", children=[
            FakeAccessible("button", f"b{i}") for i in range(5)])
        dump = atspi_smoke.serialize_accessible(
            app, FAKE_ATSPI, budget=[2])
        self.assertEqual(len(dump.get("children", ())), 1)

    def test_defunct_child_is_skipped_not_raised(self):
        class Defunct(FakeAccessible):
            def get_child_count(self):
                raise RuntimeError("gone")

        app = FakeAccessible("application", "root",
                             children=[Defunct("frame", "dead")])
        dump = atspi_smoke.serialize_accessible(app, FAKE_ATSPI)
        self.assertEqual(len(dump["children"]), 1)
        self.assertNotIn("children", dump["children"][0])

    def test_extents_fall_back_to_a_tuple(self):
        app = FakeAccessible("frame", "f", extents=(1, 2, 3, 4))
        dump = atspi_smoke.serialize_accessible(app, FAKE_ATSPI)
        self.assertEqual(dump["extents"], [1, 2, 3, 4])


class DriverTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = parse_atspi_dump(FIXTURE)

    def test_to_elements_filters_hidden_nodes(self):
        self.assertEqual([e.name for e in to_elements(self.snapshot)],
                         ["Smoke App", "Main", "OK", "Name"])
        self.assertEqual(
            [e.name for e in to_elements(self.snapshot, visible_only=False)],
            ["Smoke App", "Main", "OK", "Hidden", "Name"])

    def test_to_elements_keeps_refs_stable_and_renumbered(self):
        elements = to_elements(self.snapshot)
        self.assertEqual([e.ref for e in elements], [1, 2, 3, 4])
        self.assertEqual([e.ref for e in to_elements(self.snapshot)],
                         [1, 2, 3, 4])

    def test_find_by_name_description_and_role(self):
        self.assertEqual(find(self.snapshot, " ok ").name, "OK")
        self.assertEqual(find(self.snapshot, "your name").name, "Name")
        self.assertEqual(find(self.snapshot, "ok", role="push button").name,
                         "OK")
        self.assertEqual(find(self.snapshot, "ok", role="button").name, "OK")
        self.assertIsNone(find(self.snapshot, "hidden"))
        self.assertIsNone(find(self.snapshot, "nope"))


if __name__ == "__main__":
    unittest.main()
