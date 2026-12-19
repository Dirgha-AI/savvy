"""Browser DOM driver tests: normalization, refs, actuation, fail-closed, dry run."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.browser_dom import (  # noqa: E402
    DomDriver, DomError, FakeTransport, PlaywrightTransport, Transport,
)


class BrokenTransport:
    """Transport whose every call raises."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error if error is not None else OSError("pipe closed")
        self.calls: list[tuple[str, dict]] = []

    def call(self, method: str, params: dict) -> dict:
        self.calls.append((method, dict(params)))
        raise self.error


class BadPayloadTransport:
    """Transport that returns a fixed, non-conforming payload."""

    def __init__(self, payload) -> None:
        self.payload = payload

    def call(self, method: str, params: dict):
        return self.payload


MIXED_SNAPSHOT = {"elements": [
    {"role": "button", "name": "Submit order", "enabled": True},
    None,
    "text-node",
    {},
    {"role": "", "name": "empty role"},
    {"role": 7},
    {"role": "textbox", "name": "Email", "value": "a@b.c", "disabled": True},
    {"role": "link", "name": "Home", "value": None},
    {"role": "heading", "name": 42, "value": 7},
    {"role": "list", "name": "x", "value": ["y"]},
]}


class NormalizationTests(unittest.TestCase):
    def test_drops_malformed_entries_and_assigns_sequential_refs(self):
        driver = DomDriver(FakeTransport(snapshots=[MIXED_SNAPSHOT]))
        elements = driver.snapshot()
        self.assertEqual([e["ref"] for e in elements], [1, 2, 3, 4])
        self.assertEqual(elements[0], {"ref": 1, "role": "button",
                                       "name": "Submit order", "value": "", "enabled": True})
        self.assertEqual(elements[1]["role"], "textbox")
        self.assertEqual(elements[1]["value"], "a@b.c")
        self.assertFalse(elements[1]["enabled"])  # disabled -> enabled False
        self.assertEqual(elements[2]["value"], "")  # None -> ""
        self.assertEqual(elements[3]["name"], "42")  # scalar coerced

    def test_refs_restart_each_snapshot(self):
        fake = FakeTransport(snapshots=[
            {"elements": [{"role": "button", "name": "one"}]},
            {"elements": [{"role": "link", "name": "a"}, {"role": "link", "name": "b"}]},
        ])
        driver = DomDriver(fake)
        self.assertEqual([e["ref"] for e in driver.snapshot()], [1])
        self.assertEqual([e["ref"] for e in driver.snapshot()], [1, 2])

    def test_element_table_is_the_snapshot_ref_set(self):
        driver = DomDriver(FakeTransport(snapshots=[MIXED_SNAPSHOT]))
        self.assertEqual(driver.to_element_table(), {1, 2, 3, 4})


class ActuationTests(unittest.TestCase):
    def test_click_fill_press_record_exact_calls(self):
        fake = FakeTransport()
        driver = DomDriver(fake)
        self.assertEqual(driver.click(2), {"ok": True})
        driver.fill(2, "hello world")
        driver.press("Enter")
        self.assertEqual(fake.calls, [
            ("click", {"ref": 2}),
            ("fill", {"ref": 2, "text": "hello world"}),
            ("press", {"key": "Enter"}),
        ])

    def test_assert_text_present_and_absent(self):
        fake = FakeTransport(snapshots=[{"elements": [
            {"role": "button", "name": "Open Mail"},
            {"role": "textbox", "value": "inbox zero"},
        ]}])
        driver = DomDriver(fake)
        self.assertTrue(driver.assert_text("open mail"))  # case-insensitive
        self.assertTrue(driver.assert_text("inbox"))
        self.assertFalse(driver.assert_text("draft"))
        self.assertTrue(driver.assert_text("draft", present=False))
        self.assertFalse(driver.assert_text("mail", present=False))


class DryRunTests(unittest.TestCase):
    def setUp(self):
        self.driver = DomDriver()

    def test_perception_is_empty(self):
        self.assertEqual(self.driver.snapshot(), [])
        self.assertEqual(self.driver.to_element_table(), set())
        self.assertFalse(self.driver.assert_text("anything"))
        self.assertTrue(self.driver.assert_text("anything", present=False))

    def test_actuation_raises_dom_error(self):
        cases = [
            ("click", lambda: self.driver.click(1)),
            ("fill", lambda: self.driver.fill(1, "x")),
            ("press", lambda: self.driver.press("Enter")),
        ]
        for method, call in cases:
            with self.subTest(method=method):
                with self.assertRaises(DomError) as ctx:
                    call()
                self.assertEqual(ctx.exception.method, method)


class FailClosedTests(unittest.TestCase):
    def test_transport_exception_becomes_dom_error(self):
        driver = DomDriver(BrokenTransport(OSError("pipe closed")))
        with self.assertRaises(DomError) as ctx:
            driver.snapshot()
        self.assertEqual(ctx.exception.method, "snapshot")
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        with self.assertRaises(DomError) as ctx:
            driver.click(1)
        self.assertEqual(ctx.exception.method, "click")

    def test_bad_payloads_are_dom_errors(self):
        with self.assertRaises(DomError) as ctx:
            DomDriver(BadPayloadTransport(["not", "a", "dict"])).snapshot()
        self.assertEqual(ctx.exception.method, "snapshot")
        with self.assertRaises(DomError):
            DomDriver(BadPayloadTransport({"nodes": []})).snapshot()


class PlaywrightTransportTests(unittest.TestCase):
    class FakePage:
        def __init__(self) -> None:
            self.accessibility = self
            self.keyboard = self
            self.clicked: list[bool] = []
            self.filled: list[str] = []
            self.pressed: list[str] = []

        def snapshot(self, interesting_only=True):
            return {"role": "button", "name": "Go", "children": [
                {"role": "textbox", "name": "Query", "value": "hi", "disabled": True},
            ]}

        def get_by_role(self, role, name="", exact=True):
            return self

        def click(self):
            self.clicked.append(True)

        def fill(self, text):
            self.filled.append(text)

        def press(self, key):
            self.pressed.append(key)

    def test_import_does_not_load_playwright(self):
        import savvy.browser_dom  # noqa: F401

        self.assertNotIn("playwright", sys.modules)

    def test_without_page_raises(self):
        with self.assertRaises(RuntimeError) as ctx:
            PlaywrightTransport().call("snapshot", {})
        self.assertEqual(str(ctx.exception), "playwright not installed")
        with self.assertRaises(DomError) as ctx:
            DomDriver(PlaywrightTransport()).snapshot()
        self.assertEqual(ctx.exception.method, "snapshot")

    def test_injected_page_drives_snapshot_and_actions(self):
        page = self.FakePage()
        driver = DomDriver(PlaywrightTransport(page))
        elements = driver.snapshot()
        self.assertEqual([e["name"] for e in elements], ["Go", "Query"])
        self.assertFalse(elements[1]["enabled"])
        driver.click(1)
        driver.fill(2, "savvy")
        driver.press("Enter")
        self.assertEqual(page.clicked, [True])
        self.assertEqual(page.filled, ["savvy"])
        self.assertEqual(page.pressed, ["Enter"])

    def test_fake_transport_satisfies_protocol(self):
        self.assertIsInstance(FakeTransport(), Transport)


if __name__ == "__main__":
    unittest.main()
