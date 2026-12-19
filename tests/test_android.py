"""Android driver tests: scripted adb runner, XML parsing, refs, gestures.

No real adb: FakeAdbRunner scripts responses by argv prefix and records
every call; the no-spawn test patches subprocess so an accidental process
would be loud. Serial prefixing, AdbError carrying the command and exit
code, the normalized tap math and to_adb quoting delegation are all
asserted against the recorded argv.
"""
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.devices import PhoneAction  # noqa: E402
from savvy.drivers.android import (  # noqa: E402
    DUMP_PATH, AdbError, AdbRunner, AndroidDriver,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"fake-png-body"

UI_XML = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="com.example" content-desc="" clickable="false" enabled="true" bounds="[0,0][1080,2400]">
    <node index="0" text="Save" resource-id="com.example:id/save" class="android.widget.Button" content-desc="" clickable="true" enabled="true" bounds="[900,2200][1050,2320]" />
    <node index="1" text="" resource-id="com.example:id/icon" class="android.widget.ImageView" content-desc="Settings" clickable="true" enabled="false" bounds="[10,20][110,120]" />
    <node index="2" text="both" resource-id="com.example:id/both" class="android.widget.TextView" content-desc="desc" clickable="false" enabled="true" bounds="[0,100][200,200]" />
    <node index="3" text="" resource-id="" class="android.view.View" content-desc="" clickable="false" enabled="true" />
    <node index="4" text="" resource-id="com.example:id/input" class="android.widget.EditText" content-desc="" clickable="true" enabled="true" bounds="[0,300][500,400]" />
  </node>
</hierarchy>"""

DUMP_RESPONSES = [
    (("adb", "shell", "uiautomator", "dump"), (0, b"UI hierchary dumped to: " + DUMP_PATH.encode())),
    (("adb", "exec-out", "cat"), (0, UI_XML.encode("utf-8"))),
]


class FakeAdbRunner:
    """Scripted AdbRunner: (argv prefix, response) pairs; records every call."""

    def __init__(self, responses=None):
        self.responses = [tuple(r) for r in (responses or [])]
        self.calls = []

    def run(self, argv):
        self.calls.append(list(argv))
        for prefix, response in self.responses:
            if list(argv[:len(prefix)]) == list(prefix):
                return response
        raise AssertionError(f"unexpected adb call: {argv}")


def make_driver(responses=None, serial=None, width=1080, height=2400):
    runner = FakeAdbRunner(responses)
    return AndroidDriver(runner, serial=serial, width=width, height=height), runner


class ProtocolTests(unittest.TestCase):
    def test_fake_runner_satisfies_protocol(self):
        self.assertIsInstance(FakeAdbRunner(), AdbRunner)

    def test_serial_prefix(self):
        drv, runner = make_driver([(("adb",), (0, b"ok"))], serial="emulator-5554")
        self.assertEqual(drv._adb("shell", "true"), (0, b"ok"))
        self.assertEqual(runner.calls, [["adb", "-s", "emulator-5554", "shell", "true"]])

    def test_no_serial_prefix(self):
        drv, runner = make_driver([(("adb",), (0, b"ok"))])
        drv._adb("shell", "true")
        self.assertEqual(runner.calls, [["adb", "shell", "true"]])


class ScreenshotTests(unittest.TestCase):
    def test_screenshot_bytes(self):
        drv, runner = make_driver([(("adb", "exec-out", "screencap"), (0, PNG))])
        self.assertEqual(drv.screenshot(), PNG)
        self.assertEqual(runner.calls, [["adb", "exec-out", "screencap", "-p"]])

    def test_nonzero_raises_with_command_and_code(self):
        drv, _ = make_driver([(("adb", "-s", "s1", "exec-out", "screencap"), (7, b""))],
                             serial="s1")
        with self.assertRaises(AdbError) as ctx:
            drv.screenshot()
        self.assertEqual(ctx.exception.code, 7)
        self.assertEqual(ctx.exception.argv,
                         ["adb", "-s", "s1", "exec-out", "screencap", "-p"])
        self.assertIn("screencap", str(ctx.exception))
        self.assertIn("exit 7", str(ctx.exception))

    def test_empty_screenshot_raises(self):
        drv, _ = make_driver([(("adb", "exec-out", "screencap"), (0, b""))])
        with self.assertRaises(AdbError):
            drv.screenshot()


class UiDumpTests(unittest.TestCase):
    def test_dump_then_cat(self):
        drv, runner = make_driver(DUMP_RESPONSES)
        self.assertEqual(drv.ui_dump(), UI_XML)
        self.assertEqual(runner.calls, [
            ["adb", "shell", "uiautomator", "dump", DUMP_PATH],
            ["adb", "exec-out", "cat", DUMP_PATH],
        ])

    def test_dump_failure_stops_before_cat(self):
        drv, runner = make_driver([
            (("adb", "shell", "uiautomator", "dump"), (1, b"ERROR: could not dump")),
        ])
        with self.assertRaises(AdbError) as ctx:
            drv.ui_dump(attempts=1)  # retries are covered in RetryDumpTests
        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(len(runner.calls), 1)

    def test_empty_cat_raises(self):
        drv, _ = make_driver([
            (("adb", "shell", "uiautomator", "dump"), (0, b"dumped")),
            (("adb", "exec-out", "cat"), (0, b"")),
        ])
        with self.assertRaises(AdbError):
            drv.ui_dump()


class ElementTests(unittest.TestCase):
    def setUp(self):
        self.driver, _ = make_driver()

    def test_nested_nodes_get_sequential_refs(self):
        els = self.driver.elements(UI_XML)
        self.assertEqual([e["ref"] for e in els], [1, 2, 3, 4, 5])
        self.assertEqual(els[0]["role"], "FrameLayout")
        self.assertEqual(els[0]["bounds"], [0, 0, 1080, 2400])
        self.assertEqual(els[1]["role"], "Button")
        self.assertEqual(els[1]["bounds"], [900, 2200, 150, 120])
        self.assertTrue(els[1]["clickable"])
        self.assertFalse(els[2]["enabled"])

    def test_missing_bounds_skipped(self):
        roles = [e["role"] for e in self.driver.elements(UI_XML)]
        self.assertNotIn("View", roles)  # that node has no bounds attribute
        self.assertEqual(len(roles), 5)

    def test_name_priority(self):
        by_role = {e["role"]: e for e in self.driver.elements(UI_XML)}
        self.assertEqual(by_role["ImageView"]["name"], "Settings")  # content-desc
        self.assertEqual(by_role["TextView"]["name"], "both")       # text wins
        self.assertEqual(by_role["EditText"]["name"], "com.example:id/input")  # resource-id
        self.assertEqual(by_role["FrameLayout"]["name"], "")

    def test_elements_without_xml_dumps(self):
        drv, runner = make_driver(DUMP_RESPONSES)
        self.assertEqual(len(drv.elements()), 5)
        self.assertEqual(len(runner.calls), 2)

    def test_malformed_xml_raises_adb_error(self):
        with self.assertRaises(AdbError):
            self.driver.elements("<hierarchy><node")


class FindTests(unittest.TestCase):
    def setUp(self):
        self.driver, _ = make_driver()

    def test_find_by_name_case_insensitive(self):
        self.assertEqual(self.driver.find(UI_XML, "save")["ref"], 2)
        self.assertEqual(self.driver.find(UI_XML, "  SAVE ")["ref"], 2)

    def test_find_by_role(self):
        self.assertEqual(self.driver.find(UI_XML, "save", role="button")["ref"], 2)
        self.assertIsNone(self.driver.find(UI_XML, "save", role="TextView"))
        self.assertIsNone(self.driver.find(UI_XML, "nope"))

    def test_find_accepts_parsed_tree(self):
        tree = self.driver.elements(UI_XML)
        self.assertEqual(self.driver.find(tree, "Settings")["ref"], 3)


class TapTextTests(unittest.TestCase):
    def test_taps_center_of_bounds(self):
        drv, runner = make_driver(DUMP_RESPONSES + [
            (("adb", "shell"), (0, b"")),
        ])
        drv.tap_text("Save")  # bounds [900,2200][1050,2320] -> center (975, 2260)
        self.assertEqual(runner.calls[-1], ["adb", "shell", "input tap 975 2260"])

    def test_missing_label_raises_and_taps_nothing(self):
        drv, runner = make_driver(DUMP_RESPONSES)
        with self.assertRaises(AdbError):
            drv.tap_text("Nope")
        self.assertEqual(len(runner.calls), 2)  # dump + cat, no tap


class GestureTests(unittest.TestCase):
    def test_normalized_tap_math(self):
        drv, runner = make_driver([(("adb", "shell"), (0, b""))])
        drv.tap(500, 500)
        expected = PhoneAction("tap", rx=500, ry=500).to_adb(1080, 2400)
        self.assertEqual(runner.calls, [["adb", "shell", expected]])
        self.assertEqual(runner.calls[0][-1], "input tap 540 1200")

    def test_tap_clamps_at_custom_size(self):
        drv, runner = make_driver([(("adb", "shell"), (0, b""))],
                                  width=100, height=200)
        drv.tap(1000, 1000)
        self.assertEqual(runner.calls[0][-1], "input tap 99 199")

    def test_type_text_quoting_delegated_to_devices(self):
        drv, runner = make_driver([(("adb", "shell"), (0, b""))])
        drv.type_text("it's ok")
        expected = PhoneAction("type", text="it's ok").to_adb(drv.width, drv.height)
        self.assertEqual(runner.calls, [["adb", "shell", expected]])
        self.assertEqual(runner.calls[0][-1], "input text 'it'\\''s ok'")

    def test_back_and_home(self):
        drv, runner = make_driver([
            (("adb", "shell", "input keyevent 4"), (0, b"")),
            (("adb", "shell", "input keyevent 3"), (0, b"")),
        ])
        drv.back()
        drv.home()
        self.assertEqual(runner.calls, [
            ["adb", "shell", "input keyevent 4"],
            ["adb", "shell", "input keyevent 3"],
        ])

    def test_swipe_uses_to_adb(self):
        drv, runner = make_driver([(("adb", "shell"), (0, b""))])
        drv.swipe(500, 800, 500, 200, duration_ms=450)
        expected = PhoneAction("swipe", rx=500, ry=800, rx2=500, ry2=200,
                               duration_ms=450).to_adb(1080, 2400)
        self.assertEqual(runner.calls, [["adb", "shell", expected]])


class ElementTableTests(unittest.TestCase):
    def test_refs_match_elements(self):
        drv, _ = make_driver()
        self.assertEqual(drv.to_element_table(UI_XML), {1, 2, 3, 4, 5})

    def test_dumps_when_xml_omitted(self):
        drv, runner = make_driver(DUMP_RESPONSES)
        self.assertEqual(drv.to_element_table(), {1, 2, 3, 4, 5})
        self.assertEqual(len(runner.calls), 2)


class NoSpawnTests(unittest.TestCase):
    def test_no_real_adb_process(self):
        with mock.patch.object(subprocess, "run") as run, \
                mock.patch.object(subprocess, "Popen") as popen:
            drv, runner = make_driver(DUMP_RESPONSES + [
                (("adb", "shell"), (0, b"")),
                (("adb", "exec-out", "screencap"), (0, PNG)),
            ])
            drv.tap_text("Save")
            self.assertEqual(drv.screenshot(), PNG)
            run.assert_not_called()
            popen.assert_not_called()
        self.assertEqual(len(runner.calls), 4)  # all traffic went through the fake


if __name__ == "__main__":
    unittest.main()

class RetryDumpTests(unittest.TestCase):
    """ui_dump retries while uiautomator reports a null root node."""

    class _Flaky:
        def __init__(self, dump_responses):
            self.dump_responses = list(dump_responses)
            self.calls = []

        def run(self, argv):
            self.calls.append(list(argv))
            if "dump" in argv:
                return self.dump_responses.pop(0)
            return 0, UI_XML.encode("utf-8")

    def test_retries_then_succeeds(self):
        runner = self._Flaky([(1, b"ERROR: null root node"), (0, b"dumped")])
        drv = AndroidDriver(runner)
        xml = drv.ui_dump(attempts=2, delay_s=0)
        self.assertIn("hierarchy", xml)
        self.assertEqual(sum(1 for c in runner.calls if "dump" in c), 2)

    def test_gives_up_after_attempts(self):
        runner = self._Flaky([(1, b"ERROR"), (1, b"ERROR")])
        drv = AndroidDriver(runner)
        with self.assertRaises(AdbError):
            drv.ui_dump(attempts=2, delay_s=0)
        self.assertEqual(sum(1 for c in runner.calls if "dump" in c), 2)
