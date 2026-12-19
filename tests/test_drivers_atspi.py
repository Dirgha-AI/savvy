"""AT-SPI driver tests: dump parsing, element conversion, find, fake transport.

No D-Bus and no gi on this Windows host: every test feeds a plain dict,
exactly the JSON a Linux accessibility bus would serialize.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.drivers.atspi import (  # noqa: E402
    AtspiTransport, FakeAtspiTransport, find, parse_atspi_dump, to_elements,
)


def leaf(role, name="", description="", states=("SHOWING", "ENABLED"),
         extents=(0, 0, 10, 10)):
    """A childless serialized node with all fields present."""
    return {"role": role, "name": name, "description": description,
            "states": list(states), "extents": list(extents)}


DUMP = {
    "app": "Test App",
    "role": "application",
    "name": "Test App",
    "description": "",
    "states": ["SHOWING", "ENABLED"],
    "extents": [0, 0, 1024, 768],
    "children": [
        {
            "role": "frame",
            "name": "Main",
            "description": "",
            "states": ["SHOWING", "ENABLED"],
            "position": {"x": 0, "y": 0},
            "size": {"width": 1024, "height": 768},
            "children": [
                {
                    "role": "push button",
                    "name": "Save",
                    "description": "",
                    "states": ["SHOWING", "ENABLED", "FOCUSABLE"],
                    "extents": {"x": 10, "y": 20, "width": 80, "height": 24},
                },
                {
                    "role": "entry",
                    "name": "Search",
                    "description": "Search field",
                    "states": ["SHOWING", "ENABLED"],
                    "extents": [100, 20, 200, 24],
                },
                leaf("label", "Hidden", states=["ENABLED"]),
                leaf("push button", "Disabled", states=["SHOWING"]),
            ],
        }
    ],
}

ROLE_DUMP = {
    "app": "Roles",
    "role": "application",
    "name": "Roles",
    "states": ["SHOWING", "ENABLED"],
    "extents": [0, 0, 100, 100],
    "children": [
        leaf("push button", "b"),
        leaf("entry", "e"),
        leaf("text", "t"),
        leaf("label", "l"),
        leaf("link", "k"),
        leaf("image", "i"),
        leaf("slider", "s"),
    ],
}


class ParseTests(unittest.TestCase):
    def test_small_dump_parses(self):
        snapshot = parse_atspi_dump(DUMP)
        self.assertEqual(snapshot.app, "Test App")
        self.assertEqual(snapshot.root.role, "application")
        self.assertEqual(snapshot.root.states,
                         frozenset({"SHOWING", "ENABLED"}))
        self.assertEqual((snapshot.root.x, snapshot.root.y,
                          snapshot.root.w, snapshot.root.h), (0, 0, 1024, 768))
        self.assertEqual(snapshot.reasons, ())
        frame = snapshot.root.children[0]
        self.assertEqual(frame.role, "frame")
        self.assertEqual(len(frame.children), 4)
        button = frame.children[0]
        self.assertEqual((button.x, button.y, button.w, button.h),
                         (10, 20, 80, 24))
        self.assertEqual(button.children, ())

    def test_position_and_size_lists(self):
        snapshot = parse_atspi_dump({"role": "frame", "name": "f",
                                     "position": [3, 4], "size": [50, 60]})
        self.assertEqual((snapshot.root.x, snapshot.root.y,
                          snapshot.root.w, snapshot.root.h), (3, 4, 50, 60))

    def test_wrapper_with_app_and_root(self):
        snapshot = parse_atspi_dump({"app": "Wrapped", "root": DUMP})
        self.assertEqual(snapshot.app, "Wrapped")
        self.assertEqual(snapshot.root.role, "application")

    def test_non_dict_dump_fails_closed(self):
        for data in (None, [], "x", 7):
            with self.subTest(data=data):
                snapshot = parse_atspi_dump(data)
                self.assertEqual(snapshot.app, "")
                self.assertEqual(snapshot.root.role, "")
                self.assertEqual(snapshot.root.children, ())
                self.assertTrue(snapshot.reasons)


class MalformedTests(unittest.TestCase):
    def test_bad_children_container_fails_closed(self):
        snapshot = parse_atspi_dump({"role": "frame", "name": "f",
                                     "children": "nope"})
        self.assertEqual(snapshot.root.children, ())
        self.assertTrue(any("children" in r for r in snapshot.reasons))

    def test_bad_child_entries_are_skipped(self):
        snapshot = parse_atspi_dump({
            "role": "frame", "name": "f", "extents": [0, 0, 10, 10],
            "children": [None, 42, "x", leaf("push button", "ok")],
        })
        self.assertEqual([c.name for c in snapshot.root.children], ["ok"])
        self.assertEqual(len(snapshot.reasons), 3)

    def test_states_not_a_list_fails_closed(self):
        snapshot = parse_atspi_dump({"role": "button", "name": "b",
                                     "states": "SHOWING"})
        self.assertEqual(snapshot.root.states, frozenset())
        self.assertTrue(any("states" in r for r in snapshot.reasons))


class GeometryTests(unittest.TestCase):
    def test_missing_geometry_is_dropped_with_reason(self):
        snapshot = parse_atspi_dump({"role": "push button", "name": "Go",
                                     "states": ["SHOWING", "ENABLED"]})
        self.assertEqual((snapshot.root.x, snapshot.root.y,
                          snapshot.root.w, snapshot.root.h), (0, 0, 0, 0))
        self.assertTrue(any("geometry" in r for r in snapshot.reasons))
        (element,) = to_elements(snapshot)
        self.assertIsNone(element.bounds)

    def test_partial_geometry_is_not_invented(self):
        snapshot = parse_atspi_dump({"role": "entry", "name": "q",
                                     "position": {"x": 5, "y": 6}})
        self.assertEqual((snapshot.root.x, snapshot.root.y,
                          snapshot.root.w, snapshot.root.h), (0, 0, 0, 0))
        self.assertTrue(any("geometry" in r for r in snapshot.reasons))


class ElementsTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = parse_atspi_dump(DUMP)

    def test_hidden_nodes_are_filtered_by_default(self):
        names = [e.name for e in to_elements(self.snapshot)]
        self.assertEqual(names, ["Test App", "Main", "Save", "Search"])

    def test_visible_only_false_keeps_everything(self):
        names = [e.name for e in to_elements(self.snapshot, visible_only=False)]
        self.assertEqual(names, ["Test App", "Main", "Save", "Search",
                                 "Hidden", "Disabled"])

    def test_role_mapping(self):
        roles = {e.name: e.role
                 for e in to_elements(parse_atspi_dump(ROLE_DUMP))}
        self.assertEqual(roles["b"], "button")
        self.assertEqual(roles["e"], "input")
        self.assertEqual(roles["t"], "input")
        self.assertEqual(roles["l"], "text")
        self.assertEqual(roles["k"], "link")
        self.assertEqual(roles["i"], "image")
        self.assertEqual(roles["s"], "slider")  # unmapped: role verbatim

    def test_reading_order_and_stable_indices(self):
        elements = to_elements(self.snapshot)
        self.assertEqual([e.name for e in elements],
                         ["Test App", "Main", "Save", "Search"])
        self.assertEqual([e.ref for e in elements], [1, 2, 3, 4])
        self.assertEqual([e.ref for e in to_elements(self.snapshot)],
                         [1, 2, 3, 4])

    def test_bounds_source_enabled(self):
        save = to_elements(self.snapshot)[2]
        self.assertEqual(save.bounds, (10, 20, 80, 24))
        self.assertTrue(save.enabled)
        self.assertEqual(save.source, "atspi")
        disabled = next(e for e in to_elements(self.snapshot,
                                               visible_only=False)
                        if e.name == "Disabled")
        self.assertFalse(disabled.enabled)

    def test_unknown_state_is_still_visible(self):
        snapshot = parse_atspi_dump(leaf("push button", "Brand new",
                                         states=["SHOWING", "ENABLED",
                                                 "BRAND_NEW_STATE"]))
        self.assertEqual([e.name for e in to_elements(snapshot)], ["Brand new"])


class FindTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = parse_atspi_dump(DUMP)

    def test_find_by_name_case_insensitive(self):
        element = find(self.snapshot, "  sAvE ")
        self.assertEqual(element.name, "Save")
        self.assertEqual(element.ref, 3)

    def test_find_by_description_when_name_misses(self):
        element = find(self.snapshot, "search field")
        self.assertEqual(element.name, "Search")

    def test_name_match_wins_over_description(self):
        snapshot = parse_atspi_dump({
            "role": "frame", "name": "root",
            "states": ["SHOWING", "ENABLED"], "extents": [0, 0, 100, 100],
            "children": [
                leaf("label", name="Other", description="Target"),
                leaf("label", name="Target"),
            ],
        })
        self.assertEqual(find(snapshot, "target").name, "Target")

    def test_find_by_role(self):
        self.assertEqual(find(self.snapshot, "save", role="push button").name,
                         "Save")
        self.assertEqual(find(self.snapshot, "save", role="button").name,
                         "Save")
        self.assertIsNone(find(self.snapshot, "save", role="entry"))

    def test_find_skips_hidden_and_empty(self):
        self.assertIsNone(find(self.snapshot, "hidden"))
        self.assertIsNone(find(self.snapshot, ""))
        self.assertIsNone(find(self.snapshot, "nope"))


class StatesTests(unittest.TestCase):
    def test_unknown_states_kept_verbatim(self):
        snapshot = parse_atspi_dump(leaf(
            "button", "b", states=["SHOWING", "ENABLED", "BRAND_NEW_STATE"]))
        self.assertEqual(snapshot.root.states,
                         frozenset({"SHOWING", "ENABLED", "BRAND_NEW_STATE"}))

    def test_state_case_is_not_normalized(self):
        snapshot = parse_atspi_dump(leaf("button", "b",
                                         states=["showing", "enabled"]))
        self.assertEqual(snapshot.root.states,
                         frozenset({"showing", "enabled"}))
        # filtering compares case-insensitively, storage stays verbatim
        self.assertEqual([e.name for e in to_elements(snapshot)], ["b"])


class TransportTests(unittest.TestCase):
    def test_fake_transport_returns_snapshot(self):
        snapshot = parse_atspi_dump(DUMP)
        transport = FakeAtspiTransport(snapshot)
        self.assertIsInstance(transport, AtspiTransport)
        self.assertEqual(transport.calls, 0)
        self.assertIs(transport.snapshot(), snapshot)
        self.assertEqual(transport.calls, 1)

    def test_fake_transport_can_fail(self):
        transport = FakeAtspiTransport(error=RuntimeError("bus down"))
        with self.assertRaises(RuntimeError):
            transport.snapshot()
        self.assertEqual(transport.calls, 1)


if __name__ == "__main__":
    unittest.main()
