"""Cross-platform input adapter tests: interface fakes only, no OS code."""
import sys
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from savvy.gate import Action  # noqa: E402
from savvy.input_adapters import (  # noqa: E402
    AdapterUnavailable,
    BackendInputAdapter,
    FakeInputAdapter,
    InputRefused,
    UnsupportedAction,
    create_adapter,
    dispatch_action,
)


class FakeBackend:
    def __init__(self):
        self.calls = []

    def click(self, x, y, *, button="left"):
        self.calls.append(("click", x, y, button))

    def move(self, x, y):
        self.calls.append(("move", x, y))

    def type_text(self, text):
        self.calls.append(("type_text", text))

    def key(self, key):
        self.calls.append(("key", key))

    def scroll(self, dx, dy):
        self.calls.append(("scroll", dx, dy))


class InputAdapterTests(unittest.TestCase):
    def test_fake_adapter_records_every_call(self):
        adapter = FakeInputAdapter()
        adapter.click(10, 20)
        adapter.click(1, 2, button="right")
        adapter.move(3, 4)
        adapter.type_text("hello")
        adapter.key("enter")
        adapter.scroll(0, -5)
        self.assertEqual(adapter.platform, "fake")
        self.assertEqual(adapter.calls[0],
                         {"action": "click", "args": [10.0, 20.0],
                          "kwargs": {"button": "left"}})
        self.assertEqual([call["action"] for call in adapter.calls],
                         ["click", "click", "move", "type_text", "key", "scroll"])

    def test_create_adapter_fails_closed_without_backend(self):
        for platform in ("windows", "macos", "linux", "android", "ios"):
            with self.assertRaises(AdapterUnavailable) as ctx:
                create_adapter(platform)
            self.assertEqual(ctx.exception.code, "adapter_unavailable")
        self.assertIsInstance(create_adapter("windows", dry_run=True),
                              FakeInputAdapter)
        self.assertIsInstance(create_adapter("fake"), FakeInputAdapter)
        with self.assertRaises(AdapterUnavailable):
            create_adapter("beos", backend=FakeBackend())

    def test_backend_adapter_forwards_and_validates_surface(self):
        backend = FakeBackend()
        adapter = create_adapter("linux", backend=backend)
        self.assertIsInstance(adapter, BackendInputAdapter)
        dispatch_action(adapter, Action("click", target="element"), point=(5, 6))
        dispatch_action(adapter, Action("move"), point=(7.5, 8))
        dispatch_action(adapter, Action("type", text="abc"))
        dispatch_action(adapter, Action("key", text="ctrl+s"))
        dispatch_action(adapter, Action("scroll"), dx=0, dy=10)
        self.assertEqual(backend.calls, [
            ("click", 5.0, 6.0, "left"), ("move", 7.5, 8.0),
            ("type_text", "abc"), ("key", "ctrl+s"), ("scroll", 0, 10)])
        with self.assertRaises(TypeError):
            BackendInputAdapter("linux", object())

    def test_dispatch_refuses_credentials_and_unknown_kinds(self):
        adapter = FakeInputAdapter()
        with self.assertRaises(InputRefused):
            dispatch_action(adapter, Action("type", text="my password is hunter2"))
        self.assertEqual(adapter.calls, [])
        with self.assertRaises(UnsupportedAction):
            dispatch_action(adapter, Action("launch", text="rocket"))
        with self.assertRaises(ValueError):
            dispatch_action(adapter, Action("click"))
        with self.assertRaises(ValueError):
            dispatch_action(adapter, Action("key", text=""))


if __name__ == "__main__":
    unittest.main()
