"""AX driver tests: dump parsing, flatten order, role mapping, drops, search.

Everything is fake data: the macOS Accessibility API is not available on this
Windows host, so no test may touch it. A canned JSON dump exercises the same
shape a real AX serialization would produce.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.drivers.ax import (  # noqa: E402
    AxNode, AxParseError, AxSnapshot, AxTransport, FakeAxTransport,
    find_by_title, parse_ax_dump, to_elements,
)

AX_DUMP = {
    "app": "Finder",
    "window": "Documents",
    "AXRole": "AXWindow",
    "AXTitle": "Documents",
    "AXEnabled": True,
    "AXPosition": {"x": 100, "y": 60},
    "AXSize": {"width": 800, "height": 600},
    "AXChildren": [
        {"AXRole": "AXButton", "AXTitle": "Open", "AXEnabled": True,
         "frame": {"x": 110, "y": 100, "width": 80, "height": 24}},
        {"AXRole": "AXTextField", "AXTitle": "Search", "AXValue": "report",
         "AXPosition": {"x": 200, "y": 100},
         "AXSize": {"width": 300, "height": 24},
         "AXChildren": [
             {"AXRole": "AXStaticText", "AXTitle": "Hint",
              "AXPosition": {"x": 210, "y": 104},
              "AXSize": {"width": 40, "height": 16}},
         ]},
        {"AXRole": "AXImage", "AXTitle": "Icon"},  # no geometry at all
        {"AXRole": "AXLink", "AXTitle": "Home", "AXEnabled": False,
         "AXPosition": {"x": 10, "y": 500},
         "AXSize": {"width": 50, "height": 20}},
    ],
}


class ParseTests(unittest.TestCase):
    def test_small_window_dump_parses_to_tree(self):
        snapshot = parse_ax_dump(AX_DUMP)
        self.assertIsInstance(snapshot, AxSnapshot)
        self.assertEqual((snapshot.app, snapshot.window), ("Finder", "Documents"))
        root = snapshot.root
        self.assertIsInstance(root, AxNode)
        self.assertEqual(root.role, "AXWindow")
        self.assertEqual((root.x, root.y, root.w, root.h), (100, 60, 800, 600))
        self.assertEqual([child.role for child in root.children],
                         ["AXButton", "AXTextField", "AXImage", "AXLink"])
        self.assertEqual(root.children[1].value, "report")
        self.assertEqual(root.children[1].children[0].title, "Hint")

    def test_missing_geometry_is_recorded_not_invented(self):
        snapshot = parse_ax_dump(AX_DUMP)
        image = snapshot.root.children[2]
        self.assertIsNotNone(image.drop_reason)
        self.assertIn("geometry", image.drop_reason)
        self.assertEqual((image.x, image.y, image.w, image.h), (0, 0, 0, 0))
        self.assertIsNone(snapshot.root.drop_reason)

    def test_malformed_dump_fails_closed(self):
        with self.assertRaisesRegex(AxParseError, "AXChildren"):
            parse_ax_dump({"AXRole": "AXWindow", "AXChildren": "not-a-list"})
        with self.assertRaisesRegex(AxParseError, "JSON object"):
            parse_ax_dump([])
        bad_child = {"AXRole": "AXWindow", "AXChildren": [42]}
        with self.assertRaisesRegex(AxParseError, r"AXChildren\[0\]"):
            parse_ax_dump(bad_child)


class FlattenTests(unittest.TestCase):
    def test_depth_first_order_and_stable_indices(self):
        snapshot = parse_ax_dump(AX_DUMP)
        elements = to_elements(snapshot)
        # root, Open, Search, Hint, Home -- reading order, image dropped.
        self.assertEqual([element.ref for element in elements], [1, 2, 3, 4, 5])
        self.assertEqual([element.name for element in elements],
                         ["Documents", "Open", "Search", "Hint", "Home"])
        self.assertEqual([element.ref for element in to_elements(snapshot)],
                         [1, 2, 3, 4, 5])

    def test_role_mapping(self):
        snapshot = parse_ax_dump(AX_DUMP)
        kinds = {element.name: element.role for element in to_elements(snapshot)}
        self.assertEqual(kinds["Open"], "button")
        self.assertEqual(kinds["Search"], "input")
        self.assertEqual(kinds["Hint"], "text")
        self.assertEqual(kinds["Home"], "link")
        self.assertEqual(kinds["Documents"], "AXWindow")  # unmapped role kept

        area = parse_ax_dump({"AXRole": "AXTextArea", "AXTitle": "Notes",
                              "frame": {"x": 1, "y": 2, "width": 3, "height": 4}})
        self.assertEqual(to_elements(area)[0].role, "input")

    def test_node_without_geometry_is_not_an_element(self):
        snapshot = parse_ax_dump(AX_DUMP)
        # The tree holds 6 nodes (root, Open, Search, Hint, Icon, Home)...
        self.assertEqual(len(to_elements(snapshot)), 5)  # ...Icon has no geometry
        self.assertNotIn("Icon", [element.name for element in to_elements(snapshot)])

    def test_enabled_flag_preserved(self):
        snapshot = parse_ax_dump(AX_DUMP)
        by_name = {element.name: element.enabled for element in to_elements(snapshot)}
        self.assertTrue(by_name["Open"])
        self.assertFalse(by_name["Home"])   # AXEnabled False
        self.assertTrue(by_name["Hint"])    # AXEnabled absent -> enabled


class FindTests(unittest.TestCase):
    def test_matches_button_case_insensitively(self):
        snapshot = parse_ax_dump(AX_DUMP)
        element = find_by_title(snapshot, "open")
        self.assertIsNotNone(element)
        self.assertEqual((element.ref, element.role, element.name),
                         (2, "button", "Open"))
        self.assertEqual(find_by_title(snapshot, "pen").name, "Open")  # substring

    def test_falls_back_to_value(self):
        snapshot = parse_ax_dump(AX_DUMP)
        self.assertEqual(find_by_title(snapshot, "REPORT").name, "Search")

    def test_role_filter(self):
        snapshot = parse_ax_dump(AX_DUMP)
        self.assertEqual(find_by_title(snapshot, "hint", role="text").ref, 4)
        self.assertIsNone(find_by_title(snapshot, "hint", role="button"))

    def test_misses_absent_title(self):
        snapshot = parse_ax_dump(AX_DUMP)
        self.assertIsNone(find_by_title(snapshot, "Print"))
        self.assertIsNone(find_by_title(snapshot, ""))


class TransportTests(unittest.TestCase):
    def test_fake_transport_serves_snapshot(self):
        transport = FakeAxTransport(AX_DUMP)
        self.assertIsInstance(transport, AxTransport)  # runtime_checkable
        snapshot = transport.snapshot()
        self.assertEqual(snapshot.app, "Finder")
        self.assertEqual(transport.calls, 1)


if __name__ == "__main__":
    unittest.main()
