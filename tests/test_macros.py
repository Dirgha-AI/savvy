"""Macro library tests: validation, routing, stats, JSON, atomic save, pruning, replay."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.devices import MacroStep  # noqa: E402
from savvy.macros import Macro, MacroLibrary, plan_replay  # noqa: E402

V1 = "savvy-macros-v1"


def step(action="tap", package="", x=0, y=0, wait_ms=0):
    return MacroStep(action=action, package=package, x=x, y=y, wait_ms=wait_ms)


def macro(name, keywords=(), steps=None, app="com.example.app", successes=0, failures=0):
    return Macro(
        name=name,
        app=app,
        keywords=tuple(keywords),
        steps=tuple(steps) if steps is not None else (step(),),
        successes=successes,
        failures=failures,
    )


class MacroLibraryTests(unittest.TestCase):
    def test_add_validate_and_duplicate(self):
        lib = MacroLibrary()
        m = macro("open-settings", keywords=("settings",),
                  steps=(step("launch", package="com.android.settings"),))
        lib.add(m)
        self.assertIs(lib.get("open-settings"), m)
        with self.assertRaises(ValueError):
            lib.add(macro("open-settings"))
        with self.assertRaises(ValueError):
            lib.add(macro("empty-steps", steps=()))
        with self.assertRaises(ValueError):
            lib.add(macro("   "))
        with self.assertRaises(ValueError):
            lib.add(macro("bad-step", steps=(step("explode"),)))

    def test_route_keyword_rate_and_tiebreak(self):
        lib = MacroLibrary()
        lib.add(macro("wifi-settings", keywords=("wifi",),
                      steps=(step(x=1, y=1), step(x=2, y=2)), successes=2, failures=2))
        lib.add(macro("wifi-short", keywords=("wifi",),
                      steps=(step(x=1, y=1),), successes=1, failures=1))
        lib.add(macro("bluetooth", keywords=("bluetooth",), successes=1))
        self.assertEqual(lib.route("turn on wifi").name, "wifi-short")
        self.assertEqual(lib.route("bluetooth off").name, "bluetooth")
        self.assertIsNone(lib.route("turn on wifi", min_rate=0.6))
        # Tried-and-always-failed macros never route, even at min_rate=0.
        lib.add(macro("broken", keywords=("broken",), failures=3))
        self.assertIsNone(lib.route("broken thing"))
        # No history is allowed by default but not past a positive min_rate.
        lib.add(macro("fresh", keywords=("fresh",)))
        self.assertEqual(lib.route("fresh start").name, "fresh")
        self.assertIsNone(lib.route("fresh start", min_rate=0.1))
        # Equal rate and step count -> name breaks the tie.
        tied = MacroLibrary()
        tied.add(macro("zeta", keywords=("same",)))
        tied.add(macro("alpha", keywords=("same",)))
        self.assertEqual(tied.route("same").name, "alpha")

    def test_record_updates_and_unknown(self):
        lib = MacroLibrary()
        lib.add(macro("m"))
        self.assertEqual(lib.get("m").success_rate, 0.0)
        lib.record("m", True)
        lib.record("m", True)
        lib.record("m", False)
        m = lib.get("m")
        self.assertEqual((m.successes, m.failures), (2, 1))
        self.assertAlmostEqual(m.success_rate, 2 / 3)
        with self.assertRaises(KeyError):
            lib.record("nope", True)

    def test_json_round_trip_and_malformed(self):
        lib = MacroLibrary()
        lib.add(macro("b-macro", keywords=("beta",),
                      steps=(step("launch", package="com.b"), step(x=3, y=4)),
                      successes=1, failures=2))
        lib.add(macro("a-macro", keywords=("alpha",), steps=(step("wait", wait_ms=250),)))
        text = lib.to_json()
        payload = json.loads(text)
        self.assertEqual(payload["version"], V1)
        self.assertEqual([m["name"] for m in payload["macros"]], ["a-macro", "b-macro"])
        again = MacroLibrary.from_json(text)
        self.assertEqual(again.to_json(), text)
        self.assertEqual(again.get("b-macro"), lib.get("b-macro"))
        malformed = (
            "not json",
            "[]",
            '{"version": "wrong", "macros": []}',
            '{"version": "%s", "macros": [{"name": "x"}]}' % V1,
            '{"version": "%s", "macros": [{"name": "x", "app": "a", '
            '"keywords": [], "steps": [{"action": "explode"}]}]}' % V1,
            '{"version": "%s", "macros": [{"name": "x", "app": "a", '
            '"keywords": [], "steps": [{"action": "tap", "x": "left"}]}]}' % V1,
        )
        for bad in malformed:
            with self.assertRaises(ValueError):
                MacroLibrary.from_json(bad)

    def test_save_load_atomic(self):
        lib = MacroLibrary()
        lib.add(macro("saved", keywords=("save",)))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "macros.json"
            lib.save(path)
            self.assertTrue(path.exists())
            self.assertEqual([p.name for p in path.parent.iterdir()], ["macros.json"])
            loaded = MacroLibrary.load(path)
            self.assertEqual(loaded.to_json(), lib.to_json())

    def test_prune_keeps_recent_saves(self):
        lib = MacroLibrary()
        lib.add(macro("bad-saved", failures=5))
        lib.add(macro("ok", successes=5))
        lib.add(macro("few", failures=2))
        with tempfile.TemporaryDirectory() as tmp:
            lib.save(Path(tmp) / "macros.json")
        lib.add(macro("bad-unsaved", failures=5))
        self.assertEqual(lib.prune(), ["bad-unsaved"])
        self.assertIsNotNone(lib.get("bad-saved"))
        self.assertIsNone(lib.get("bad-unsaved"))
        self.assertIsNotNone(lib.get("ok"))
        self.assertIsNotNone(lib.get("few"))

    def test_plan_replay(self):
        m = macro("settings", steps=(
            step("launch", package="com.android.settings"),
            step(x=540, y=960),
            step("wait", wait_ms=500),
            step("back"),
        ))
        self.assertEqual(
            plan_replay(m),
            ["launch com.android.settings", "tap 540 960", "wait 500ms", "back"],
        )
        with self.assertRaises(ValueError):
            plan_replay(macro("bad", steps=(step("explode"),)))


if __name__ == "__main__":
    unittest.main()
