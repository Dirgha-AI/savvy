"""App map tests: operations, routing, JSON, atomic save, mining."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.app_map import APP_MAP_VERSION, AppMap, Operation, mine_operations  # noqa: E402
from savvy.devices import MacroStep  # noqa: E402
from savvy.macros import Macro, MacroLibrary  # noqa: E402


def step(action="tap", package="", x=0, y=0, wait_ms=0):
    return MacroStep(action=action, package=package, x=x, y=y, wait_ms=wait_ms)


def op(op_id, name="do-thing", keywords=(), steps=None, app="com.example.app", description=""):
    return Operation(
        id=op_id,
        app=app,
        name=name,
        keywords=tuple(keywords),
        steps=tuple(steps) if steps is not None else (step(),),
        description=description,
    )


class OperationTests(unittest.TestCase):
    def test_to_macro(self):
        operation = op("a", name="search-flights", keywords=("flights",),
                       steps=(step("launch", package="com.example.app"), step(x=1, y=2)))
        macro = operation.to_macro()
        self.assertIsInstance(macro, Macro)
        self.assertEqual(macro.name, "search-flights")
        self.assertEqual(macro.app, "com.example.app")
        self.assertEqual(macro.keywords, ("flights",))
        self.assertEqual(macro.steps, operation.steps)


class AppMapTests(unittest.TestCase):
    def test_add_get_remove_and_validation(self):
        app_map = AppMap("com.example.app")
        operation = op("a", keywords=("alpha",),
                       steps=(step("launch", package="com.example.app"), step(x=1, y=2)))
        app_map.add(operation)
        self.assertIs(app_map.get("a"), operation)
        self.assertIsNone(app_map.get("missing"))
        with self.assertRaises(ValueError):
            app_map.add(operation)  # duplicate id
        with self.assertRaises(ValueError):
            app_map.add(op("b", name="   "))
        with self.assertRaises(ValueError):
            app_map.add(op("b", steps=()))
        with self.assertRaises(ValueError):
            app_map.add(op("b", steps=(step("explode"),)))
        with self.assertRaises(ValueError):
            app_map.add(op("b", keywords=(1,)))
        with self.assertRaises(ValueError):
            app_map.add("not-an-operation")
        self.assertEqual(app_map.remove("a"), operation)
        self.assertIsNone(app_map.get("a"))
        with self.assertRaises(KeyError):
            app_map.remove("a")

    def test_operations_sorted_and_to_macros(self):
        app_map = AppMap("com.example.app")
        app_map.add(op("b", name="zebra", keywords=("z",), steps=(step("wait", wait_ms=5),)))
        app_map.add(op("a", name="alpha", keywords=("a",), steps=(step(x=3, y=4),)))
        self.assertEqual([o.id for o in app_map.operations()], ["a", "b"])
        macros = app_map.to_macros()
        self.assertEqual([m.name for m in macros], ["alpha", "zebra"])
        self.assertEqual(macros[0].app, "com.example.app")
        self.assertEqual(macros[0].keywords, ("a",))
        self.assertEqual(macros[0].steps, (step(x=3, y=4),))

    def test_route_by_keyword(self):
        app_map = AppMap("com.example.app")
        app_map.add(op("s", name="search-flights", keywords=("flights", "booking"),
                       steps=(step(), step())))
        app_map.add(op("w", name="open-wifi", keywords=("wifi",), steps=(step(),)))
        app_map.add(op("x", name="checkout", keywords=(), steps=(step(),)))
        self.assertEqual(app_map.route("search flights to Delhi").id, "s")
        self.assertEqual(app_map.route("turn on wifi").id, "w")
        self.assertEqual(app_map.route("start checkout").id, "x")  # name routes too
        self.assertIsNone(app_map.route("unrelated task"))

    def test_route_min_rate_and_library(self):
        app_map = AppMap("com.example.app")
        app_map.add(op("fresh", name="fresh-thing", keywords=("fresh",), steps=(step(),)))
        app_map.add(op("good", name="good-thing", keywords=("good",), steps=(step(),)))
        app_map.add(op("bad", name="bad-thing", keywords=("bad",), steps=(step(),)))
        library = MacroLibrary()
        library.add(Macro(name="good-thing", app="com.example.app",
                          keywords=("good",), steps=(step(),), successes=2))
        library.add(Macro(name="bad-thing", app="com.example.app",
                          keywords=("bad",), steps=(step(),), failures=3))
        self.assertEqual(app_map.route("fresh start").id, "fresh")
        # No history (or no library entry) cannot clear a positive min_rate.
        self.assertIsNone(app_map.route("fresh start", min_rate=0.1, library=library))
        self.assertEqual(app_map.route("good thing", library=library).id, "good")
        self.assertIsNone(app_map.route("bad thing", library=library))
        # Higher success rate wins a shared keyword.
        app_map.add(op("pop", name="popular", keywords=("shared",), steps=(step(),)))
        app_map.add(op("slow", name="slower", keywords=("shared",), steps=(step(),)))
        library.add(Macro(name="popular", app="com.example.app",
                          keywords=("shared",), steps=(step(),), successes=5))
        self.assertEqual(app_map.route("shared task", library=library).id, "pop")

    def test_json_round_trip_and_bad_version(self):
        app_map = AppMap("com.example.app")
        app_map.add(op("b", name="beta", keywords=("b",),
                       steps=(step("launch", package="com.b"), step(x=1, y=2))))
        app_map.add(op("a", name="alpha", keywords=("a",),
                       steps=(step("wait", wait_ms=250),), description="first"))
        text = app_map.to_json()
        payload = json.loads(text)
        self.assertEqual(payload["version"], APP_MAP_VERSION)
        self.assertEqual(payload["app"], "com.example.app")
        self.assertEqual([entry["id"] for entry in payload["operations"]], ["a", "b"])
        again = AppMap.from_json(text)
        self.assertEqual(again.to_json(), text)
        self.assertEqual(again.get("b"), app_map.get("b"))
        # An explicitly accepted custom version round-trips too.
        custom = AppMap("com.example.app", version="savvy-app-map-v2")
        custom.add(op("c", name="gamma"))
        self.assertEqual(
            AppMap.from_json(custom.to_json(), version="savvy-app-map-v2").to_json(),
            custom.to_json(),
        )
        empty = AppMap("com.example.app")
        self.assertEqual(AppMap.from_json(empty.to_json()).to_json(), empty.to_json())
        malformed = (
            "not json",
            "[]",
            '{"version": "wrong", "app": "a", "operations": []}',
            '{"version": "%s", "operations": []}' % APP_MAP_VERSION,
            '{"version": "%s", "app": "a", "operations": [{"id": "x"}]}' % APP_MAP_VERSION,
            '{"version": "%s", "app": "a", "operations": [{"id": "x", "app": "a", '
            '"name": "n", "keywords": [], "steps": [{"action": "explode"}]}]}' % APP_MAP_VERSION,
            '{"version": "%s", "app": "a", "operations": [{"id": "x", "app": "a", '
            '"name": "n", "keywords": [], "steps": [{"action": "tap", "x": "left"}]}]}'
            % APP_MAP_VERSION,
        )
        for bad in malformed:
            with self.assertRaises(ValueError):
                AppMap.from_json(bad)

    def test_save_load_atomic(self):
        app_map = AppMap("com.example.app")
        app_map.add(op("saved", name="saved-op", keywords=("save",)))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "app_map.json"
            app_map.save(path)
            self.assertTrue(path.exists())
            self.assertEqual([p.name for p in path.parent.iterdir()], ["app_map.json"])
            self.assertEqual(AppMap.load(path).to_json(), app_map.to_json())


class MineOperationsTests(unittest.TestCase):
    def test_support_filtering(self):
        a = ["launch com.shop", "tap 100 200", "type 'shoes'"]
        b = ["launch com.shop", "back"]
        recorded = [a, a, b]
        mined = mine_operations("com.shop", recorded, min_support=2)
        self.assertEqual(len(mined.operations()), 1)
        self.assertEqual(mined.operations()[0].keywords, ("shoes",))
        self.assertEqual(len(mine_operations("com.shop", recorded, min_support=1).operations()), 2)
        self.assertEqual(mine_operations("com.shop", []).operations(), [])
        with self.assertRaises(ValueError):
            mine_operations("com.shop", recorded, min_support=0)
        # Grouping and output order do not depend on recording order.
        self.assertEqual(
            mine_operations("com.shop", [b, a, a], min_support=1).to_json(),
            mine_operations("com.shop", [a, b, a], min_support=1).to_json(),
        )

    def test_names_parsed_steps_and_determinism(self):
        seq = ["launch com.shop", "tap 100 200", "type 'shoes'", "swipe 10 20 30 40"]
        mined = mine_operations("com.shop", [seq, seq])
        self.assertEqual(len(mined.operations()), 1)
        operation = mined.operations()[0]
        self.assertEqual(operation.name, "com.shop-search")
        self.assertEqual(operation.keywords, ("shoes",))
        self.assertEqual(operation.steps[0], MacroStep(action="launch", package="com.shop"))
        self.assertEqual(operation.steps[1], MacroStep(action="tap", x=100, y=200))
        self.assertEqual(operation.steps[2], MacroStep(action="type", package="shoes"))
        self.assertEqual(
            operation.steps[3],
            MacroStep(action="swipe", x=10, y=20, package="30 40"),
        )
        self.assertIn("2 recordings", operation.description)
        self.assertEqual(mine_operations("com.shop", [seq, seq]).to_json(), mined.to_json())
        # A mined map is a normal AppMap: routing and JSON work.
        self.assertEqual(mined.route("search for shoes").id, operation.id)
        self.assertEqual(AppMap.from_json(mined.to_json()).to_json(), mined.to_json())
        with self.assertRaises(ValueError):
            mine_operations("com.shop", [["explode now"]], min_support=1)


if __name__ == "__main__":
    unittest.main()
