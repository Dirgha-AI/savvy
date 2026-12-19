"""Device-layer tests: phone mapping, macro routing/validation, CLI-Hub rung."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.devices import (  # noqa: E402
    DeviceKind, DeviceOutcome, MacroStep, PhoneAction, cli_hub_command, route_macro,
)


class DeviceTests(unittest.TestCase):
    def test_kinds_and_outcomes(self):
        self.assertEqual({k.value for k in DeviceKind}, {"desktop", "phone", "browser", "cli", "terminal", "embodied"})
        self.assertEqual(DeviceOutcome.NEEDS_HANDOVER.value, "needs_handover")

    def test_adb_render(self):
        self.assertEqual(PhoneAction("tap", rx=500, ry=250).to_adb(1080, 2400), "input tap 540 600")
        self.assertEqual(PhoneAction("back").to_adb(1080, 2400), "input keyevent 4")
        self.assertEqual(PhoneAction("type", text="it's ok").to_adb(1, 1), "input text 'it'\\''s ok'")

    def test_macro_first_routing(self):
        lib = {"order-food": ["hungry", "food"]}
        self.assertEqual(route_macro("I am hungry", lib), "order-food")
        self.assertIsNone(route_macro("check email", lib))

    def test_macro_validation_and_clihub(self):
        MacroStep(action="tap", package="com.example.app", x=1, y=2).validate()
        with self.assertRaises(ValueError):
            MacroStep(action="explode").validate()
        self.assertEqual(cli_hub_command("install", "gimp"), "cli-hub install gimp")
        with self.assertRaises(ValueError):
            cli_hub_command("install", "gimp; rm -rf")


if __name__ == "__main__":
    unittest.main()
