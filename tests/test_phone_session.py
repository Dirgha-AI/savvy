"""Phone session tests: round-0 macro/app-map routing, fallback rounds,
handover, max-round bound, per-round checkpoints, deterministic numbering and
a dry runner that never spawns ADB or any other process."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.app_map import AppMap, Operation  # noqa: E402
from savvy.devices import MacroStep, PhoneAction  # noqa: E402
from savvy.macros import Macro, MacroLibrary  # noqa: E402
from savvy.phone_session import PhoneRound, PhoneSession, dry_runner  # noqa: E402


def step(action="tap", package="", x=0, y=0, wait_ms=0):
    return MacroStep(action=action, package=package, x=x, y=y, wait_ms=wait_ms)


def macro(name, keywords=(), steps=None, app="com.example.app"):
    return Macro(
        name=name,
        app=app,
        keywords=tuple(keywords),
        steps=tuple(steps) if steps is not None else (step(),),
    )


def library(*macros):
    lib = MacroLibrary()
    for item in macros:
        lib.add(item)
    return lib


class RecordingStore:
    def __init__(self):
        self.saved = []

    def save(self, **fields):
        self.saved.append(fields)


class PhoneSessionTests(unittest.TestCase):
    def test_macro_hit_round_zero_executes_plan(self):
        lib = library(macro("open-settings", keywords=("settings",), steps=(
            step("launch", package="com.android.settings"), step(x=10, y=20))))
        seen = []
        session = PhoneSession(dry_runner(seen), lib)

        def fallback(task, history):
            raise AssertionError("fallback must not run after a successful macro")

        result = session.run("open settings", fallback)
        self.assertEqual(result["status"], "done")
        self.assertEqual(seen, ["launch com.android.settings", "tap 10 20"])
        self.assertEqual(result["commands"], seen)
        self.assertEqual([r.kind for r in result["rounds"]], ["macro", "done"])
        self.assertEqual([r.round for r in result["rounds"]], [0, 1])
        self.assertIsNone(result["rounds"][0].command)

    def test_app_map_routes_before_library(self):
        app_map = AppMap("com.example.app")
        app_map.add(Operation(
            id="op-1", app="com.example.app", name="search-flights",
            keywords=("flights",),
            steps=(step("launch", package="com.example.app"),)))
        lib = library(macro("generic-flights", keywords=("flights",),
                            steps=(step("back"),)))
        seen = []
        result = PhoneSession(dry_runner(seen), lib, app_map=app_map).run(
            "find flights", lambda task, history: None)
        self.assertEqual(result["status"], "done")
        self.assertEqual(seen, ["launch com.example.app"])

    def test_runner_failure_falls_through_to_fallback(self):
        lib = library(macro("broken", keywords=("broken",), steps=(
            step("launch", package="com.example"), step(x=5, y=6))))
        calls = []

        def runner(command):
            calls.append(command)
            if len(calls) == 2:
                raise RuntimeError("adb exploded")
            return "ok"

        fallback_history = []

        def fallback(task, history):
            fallback_history.append(list(history))
            if len(fallback_history) == 1:
                return PhoneAction(name="tap", rx=100, ry=100)
            return None

        result = PhoneSession(runner, lib).run("do the broken thing", fallback)
        self.assertEqual(result["status"], "done")
        self.assertEqual([r.kind for r in result["rounds"]],
                         ["macro", "fallback", "done"])
        self.assertEqual([r.round for r in result["rounds"]], [0, 1, 2])
        self.assertEqual(result["rounds"][0].command, "tap 5 6")
        self.assertIn("adb exploded", result["rounds"][0].detail)
        self.assertIsInstance(fallback_history[0][0], PhoneRound)
        self.assertEqual(fallback_history[0][0].kind, "macro")
        self.assertEqual(calls, ["launch com.example", "tap 5 6", "input tap 108 240"])

    def test_fallback_none_finishes_done(self):
        result = PhoneSession(dry_runner([]), MacroLibrary()).run(
            "something unknown", lambda task, history: None)
        self.assertEqual(result["status"], "done")
        self.assertEqual([r.kind for r in result["rounds"]], ["done"])
        self.assertEqual(result["rounds"][0].round, 0)
        self.assertEqual(result["commands"], [])

    def test_max_rounds_exhausted_failed(self):
        seen = []
        session = PhoneSession(dry_runner(seen), MacroLibrary(), max_rounds=2)

        def fallback(task, history):
            return PhoneAction(name="tap", rx=1, ry=1)

        result = session.run("loop forever", fallback)
        self.assertEqual(result["status"], "failed")
        self.assertEqual([r.round for r in result["rounds"]], [0, 1, 2])
        self.assertEqual([r.kind for r in result["rounds"]],
                         ["fallback", "fallback", "failed"])
        self.assertEqual(len(seen), 2)

    def test_handover_stops(self):
        seen = []
        result = PhoneSession(dry_runner(seen), MacroLibrary()).run(
            "captcha", lambda task, history: PhoneAction(
                name="hand_over", text="solve the captcha"))
        self.assertEqual(result["status"], "handover")
        self.assertEqual(result["rounds"][-1].kind, "handover")
        self.assertEqual(result["rounds"][-1].detail, "solve the captcha")
        self.assertEqual(seen, [])

    def test_checkpoint_saved_per_round(self):
        store = RecordingStore()
        lib = library(macro("m", keywords=("alpha",), steps=(step("back"),)))
        session = PhoneSession(dry_runner([]), lib, task_id="t-1",
                               checkpoint_store=store)
        result = session.run("alpha", lambda task, history: None)
        self.assertEqual(result["status"], "done")
        self.assertEqual(len(store.saved), len(result["rounds"]))
        self.assertEqual([c["round"] for c in store.saved], [0, 1])
        self.assertTrue(all(c["task_id"] == "t-1" for c in store.saved))
        self.assertTrue(all(c["receipt_seq"] == 0 for c in store.saved))
        self.assertTrue(all(c["plan_remaining"] == [] for c in store.saved))

    def test_checkpoint_plan_remaining_after_macro_failure(self):
        store = RecordingStore()
        lib = library(macro("m", keywords=("alpha",), steps=(
            step("back"), step("home"))))

        def runner(command):
            raise RuntimeError("boom")

        session = PhoneSession(runner, lib, max_rounds=1, checkpoint_store=store)
        result = session.run("alpha", lambda task, history: None)
        self.assertEqual(result["status"], "failed")
        self.assertEqual([c["round"] for c in store.saved], [0, 1])
        self.assertEqual(store.saved[0]["plan_remaining"], ["home"])
        self.assertEqual(store.saved[1]["plan_remaining"], [])

    def test_round_numbering_is_deterministic(self):
        def scenario():
            lib = library(macro("broken", keywords=("broken",), steps=(
                step("launch", package="com.example"), step(x=5, y=6))))
            calls = []

            def runner(command):
                calls.append(command)
                if len(calls) == 2:
                    raise RuntimeError("nope")
                return "ok"

            def fallback(task, history):
                if len(history) < 3:
                    return PhoneAction(name="tap", rx=1, ry=1)
                return None

            result = PhoneSession(runner, lib).run("broken", fallback)
            return [(r.round, r.kind, r.detail, r.command) for r in result["rounds"]]

        first, second = scenario(), scenario()
        self.assertEqual(first, second)
        self.assertGreater(len(first), 1)
        self.assertEqual([entry[0] for entry in first], list(range(len(first))))

    def test_dry_runner_spawns_no_process(self):
        lib = library(macro("m", keywords=("alpha",), steps=(step("back"),)))
        runner = dry_runner([])
        with mock.patch("subprocess.run", side_effect=AssertionError("spawned")), \
                mock.patch("subprocess.Popen", side_effect=AssertionError("spawned")):
            result = PhoneSession(runner, lib).run("alpha", lambda task, history: None)
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["commands"], ["back"])

    def test_path_checkpoint_store_degrades_when_module_absent(self):
        session = PhoneSession(dry_runner([]), MacroLibrary(),
                               checkpoint_store=Path("checkpoints.json"))
        with mock.patch.dict(sys.modules, {"savvy.checkpoint": None}):
            with self.assertRaises(RuntimeError) as ctx:
                session.run("anything", lambda task, history: None)
        self.assertIn("checkpoint", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
