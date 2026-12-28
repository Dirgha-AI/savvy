"""plugs tests: slug validation, duplicate/replace, fail-closed lookup, lazy
built-ins, entry-point discovery and a thread-safety smoke.

No heavy runtime is required: default_registry() stays lazy until a factory is
actually created, and a missing optional dependency must surface as
RuntimeError with the pip extra to install.
"""
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.decider import RulesDecider  # noqa: E402
from savvy.plugs import (  # noqa: E402
    PlugRegistry,
    default_registry,
    register_entry_points,
)

SRC = Path(__file__).resolve().parents[1] / "src"
# Modules that must stay out of sys.modules until a plug is created.
LAZY_MODULES = (
    "faster_whisper",
    "torch",
    "transformers",
    "savvy.voice_local",
    "savvy.drivers.uia",
    "savvy.a11y",
    "savvy.exec_cli",
    "savvy.noca_plug",
    "savvy.noca_controllers",
    "savvy.phone_executor",
    "savvy.browser_cdp",
    "savvy.browser_executor",
    "savvy.desktop",
)


def _factory(value="made"):
    """A callable factory recording its arguments in the return value."""
    def make(*args, **kwargs):
        return (value, args, kwargs)

    return make


class FakeEntryPoint:
    def __init__(self, name, value, group):
        self.name = name
        self.value = value
        self.group = group

    def load(self):
        return self.value


class FakeEntryPoints(list):
    """New importlib.metadata API: iterable and .select(group=...)."""

    def select(self, *, group):
        return FakeEntryPoints(ep for ep in self if ep.group == group)


class RegistryTests(unittest.TestCase):
    def test_slug_validation(self):
        reg = PlugRegistry()
        good = _factory()
        reg.register("decider", "rules", good)
        reg.register("my-kind_2", "x-1", good)
        for kind, name in [
            ("", "x"), ("Decider", "x"), ("a.b", "x"), ("a b", "x"), ("ü", "x"),
            ("ok", ""), ("ok", "Bad"), ("ok", "a/b"), ("ok", "a b"),
        ]:
            with self.subTest(kind=kind, name=name):
                with self.assertRaises(ValueError):
                    reg.register(kind, name, good)
        with self.assertRaises(TypeError):
            reg.register("ok", "name", "not callable")

    def test_duplicate_requires_replace(self):
        reg = PlugRegistry()
        first, second = _factory("first"), _factory("second")
        reg.register("decider", "rules", first)
        with self.assertRaises(ValueError) as ctx:
            reg.register("decider", "rules", second)
        self.assertIn("replace=True", str(ctx.exception))
        self.assertIs(reg.get("decider", "rules"), first)
        reg.register("decider", "rules", second, replace=True)
        self.assertIs(reg.get("decider", "rules"), second)

    def test_get_missing_lists_available_names(self):
        reg = PlugRegistry()
        reg.register("decider", "rules", _factory())
        reg.register("decider", "remote", _factory())
        with self.assertRaises(KeyError) as ctx:
            reg.get("decider", "nope")
        self.assertIn("rules", str(ctx.exception))
        self.assertIn("remote", str(ctx.exception))
        with self.assertRaises(KeyError) as ctx:
            reg.get("ghost", "rules")
        self.assertIn("(none)", str(ctx.exception))

    def test_create_passes_arguments(self):
        reg = PlugRegistry()
        reg.register("model", "echo", lambda a, b=0, **kw: (a, b, kw))
        self.assertEqual(reg.create("model", "echo", 1, b=2, c=3), (1, 2, {"c": 3}))

    def test_create_fails_closed_without_fallback(self):
        reg = PlugRegistry()
        reg.register("stt", "null", lambda: "null")
        with self.assertRaises(KeyError):
            reg.create("stt", "missing")
        with self.assertRaises(KeyError):
            reg.create("tts", "null")

    def test_names_kinds_unregister(self):
        reg = PlugRegistry()
        reg.register("b", "y", _factory())
        reg.register("b", "x", _factory())
        reg.register("a", "z", _factory())
        self.assertEqual(reg.names("b"), ["x", "y"])
        self.assertEqual(reg.names("ghost"), [])
        self.assertEqual(reg.kinds(), ["a", "b"])
        self.assertTrue(reg.unregister("b", "x"))
        self.assertFalse(reg.unregister("b", "x"))
        self.assertFalse(reg.unregister("ghost", "z"))
        self.assertEqual(reg.names("b"), ["y"])
        self.assertTrue(reg.unregister("b", "y"))
        self.assertEqual(reg.kinds(), ["a"])

    def test_describe_sorted(self):
        reg = PlugRegistry()
        reg.register("b", "y", _factory())
        reg.register("b", "x", _factory())
        reg.register("a", "z", _factory())
        self.assertEqual(reg.describe(), {"a": ["z"], "b": ["x", "y"]})

    def test_thread_safety_smoke(self):
        reg = PlugRegistry()
        errors = []

        def worker(prefix):
            try:
                for index in range(50):
                    reg.register("noise", f"{prefix}-{index}", _factory(index))
            except Exception as exc:  # collected and asserted on the main thread
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(prefix,))
                   for prefix in ("one", "two")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(reg.names("noise")), 100)


class DefaultRegistryTests(unittest.TestCase):
    def test_importing_plugs_does_not_import_heavy_modules(self):
        code = (
            "import sys\n"
            "import savvy.plugs\n"
            f"banned = {LAZY_MODULES!r}\n"
            "print(','.join(name for name in banned if name in sys.modules))\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC)
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, env=env, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "", "eagerly imported modules found")

    def test_default_registry_lists_builtins(self):
        reg = default_registry()
        self.assertIsInstance(reg, PlugRegistry)
        self.assertEqual(reg.describe(), {
            "a11y": ["accesskit", "atspi", "ax", "uia"],
            "browser-executor": ["cdp"],
            "decider": ["rules"],
            "judge": ["deterministic"],
            "desktop": ["auto", "fake", "linux-atspi", "macos-ax", "pyautogui",
                        "windows-uia"],
            "driver": ["uia"],
            "exec": ["cli-hub"],
            "noca": ["browser", "computer", "terminal"],
            "phone": ["android-adb", "ios-wda"],
            "sandbox": ["instabox"],
            "stt": ["faster-whisper"],
            "tts": ["phonon-31m"],
            "vault": ["file-encrypted", "memory"],
        })

    def test_default_registry_is_fresh_each_call(self):
        first, second = default_registry(), default_registry()
        self.assertIsNot(first, second)
        first.unregister("decider", "rules")
        self.assertEqual(second.names("decider"), ["rules"])

    def test_create_rules_decider(self):
        self.assertIsInstance(default_registry().create("decider", "rules"), RulesDecider)

    def test_create_a11y_adapter_without_transport_is_honest_unavailable(self):
        adapter = default_registry().create("a11y", "accesskit")
        tree = adapter.snapshot()
        self.assertFalse(tree.available)
        self.assertIn("no transport", tree.reason)
        self.assertIsNone(tree.root)

    def test_create_browser_cdp_executor_is_dry_run_by_default(self):
        from savvy.browser_executor import BrowserExecutor

        executor = default_registry().create("browser-executor", "cdp")
        self.addCleanup(executor.close)
        self.assertIsInstance(executor, BrowserExecutor)
        self.assertEqual(executor.mode.value, "dry-run")
        self.assertIsNotNone(executor.transport)

    def test_create_deterministic_judge(self):
        from savvy.judge import InjectionJudge

        self.assertIsInstance(default_registry().create("judge", "deterministic"),
                              InjectionJudge)

    def test_create_desktop_fake(self):
        executor = default_registry().create("desktop", "fake")
        self.assertTrue(executor.capabilities().available)

    def test_heavy_plugs_raise_with_hint_when_runtime_missing(self):
        # Simulate absence: never import the real runtime just to assert the error.
        reg = default_registry()
        for kind, name, dependency, hint in (
            ("stt", "faster-whisper", "faster_whisper", "voice-local"),
            ("tts", "phonon-31m", "transformers", "voice-phonon"),
        ):
            with self.subTest(plug=f"{kind}/{name}"), mock.patch.dict(
                sys.modules, {dependency: None}
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    reg.create(kind, name)
                self.assertIn(hint, str(ctx.exception))


class EntryPointTests(unittest.TestCase):
    def test_register_entry_points_new_api(self):
        reg = PlugRegistry()
        eps = FakeEntryPoints([
            FakeEntryPoint("alpha", lambda: "A", "savvy.plug.decider"),
            FakeEntryPoint("beta", lambda: "B", "savvy.plug.decider"),
            FakeEntryPoint("gamma", lambda: "C", "savvy.plug.exec"),
            FakeEntryPoint("skip", lambda: "D", "other.group"),
        ])
        with mock.patch("importlib.metadata.entry_points", return_value=eps):
            count = register_entry_points(reg)
        self.assertEqual(count, 3)
        self.assertEqual(reg.names("decider"), ["alpha", "beta"])
        self.assertEqual(reg.create("exec", "gamma"), "C")
        self.assertEqual(reg.kinds(), ["decider", "exec"])

    def test_register_entry_points_old_dict_api(self):
        reg = PlugRegistry()
        eps = {"savvy.plug.tts": [FakeEntryPoint("voice", lambda: "V", "savvy.plug.tts")]}
        with mock.patch("importlib.metadata.entry_points", return_value=eps):
            count = register_entry_points(reg)
        self.assertEqual(count, 1)
        self.assertEqual(reg.create("tts", "voice"), "V")

    def test_register_entry_points_custom_prefix(self):
        reg = PlugRegistry()
        eps = FakeEntryPoints([FakeEntryPoint("x", lambda: 1, "my.plug.kind")])
        with mock.patch("importlib.metadata.entry_points", return_value=eps):
            count = register_entry_points(reg, group_prefix="my.plug")
        self.assertEqual(count, 1)
        self.assertEqual(reg.names("kind"), ["x"])

    def test_register_entry_points_empty(self):
        with mock.patch("importlib.metadata.entry_points", return_value={}):
            self.assertEqual(register_entry_points(PlugRegistry()), 0)


if __name__ == "__main__":
    unittest.main()
