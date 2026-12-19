"""BrowserDevice tests: gate-first mapping, fail-closed dom errors, dry run."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.browser_device import Approval, BrowserDevice  # noqa: E402
from savvy.gate import Action, ActuationMode  # noqa: E402

SNAPSHOT = [
    {"ref": 1, "role": "button", "name": "Submit order", "value": "", "enabled": True},
    {"ref": 2, "role": "textbox", "name": "Email", "value": "a@b.c", "enabled": False},
]


class FakeDom:
    """Recording DOM double: every call is kept; optional error on any call."""

    def __init__(self, elements=None, error=None):
        self.calls = []
        self.elements = list(elements or [])
        self.error = error

    def _record(self, method, params):
        self.calls.append((method, params))
        if self.error is not None:
            raise self.error

    def click(self, ref):
        self._record("click", {"ref": ref})
        return {"ok": True}

    def fill(self, ref, text):
        self._record("fill", {"ref": ref, "text": text})
        return {"ok": True}

    def snapshot(self):
        self._record("snapshot", {})
        return list(self.elements)


def device(dom, mode=ActuationMode.DRIVE):
    return BrowserDevice(dom, mode=mode)


class MappingTests(unittest.TestCase):
    def test_click_maps_to_dom_click_on_target_ref(self):
        dom = FakeDom()
        outcome = device(dom).act(Action("click", target="#3"))
        self.assertEqual(outcome.status, "executed")
        self.assertEqual(dom.calls, [("click", {"ref": 3})])
        self.assertEqual(outcome.calls, (("click", {"ref": 3}),))

    def test_tap_maps_to_the_same_dom_click(self):
        dom = FakeDom()
        device(dom).act(Action("tap", target="ref:4"))
        self.assertEqual(dom.calls, [("click", {"ref": 4})])

    def test_type_maps_to_dom_fill(self):
        dom = FakeDom()
        outcome = device(dom).act(Action("type", text="hello", target="2"))
        self.assertEqual(outcome.status, "executed")
        self.assertEqual(dom.calls, [("fill", {"ref": 2, "text": "hello"})])

    def test_read_maps_to_snapshot_text(self):
        dom = FakeDom(elements=SNAPSHOT)
        outcome = device(dom).act(Action("read"))
        self.assertEqual(dom.calls, [("snapshot", {})])
        self.assertIn("Submit order", outcome.result)
        self.assertIn("(disabled)", outcome.result)

    def test_unknown_kind_is_refused_without_touching_dom(self):
        dom = FakeDom()
        outcome = device(dom).act(Action("scroll", target="#1"))
        self.assertEqual(outcome.status, "blocked")
        self.assertIn("unsupported action kind", outcome.reason)
        self.assertEqual(dom.calls, [])

    def test_click_with_non_ref_target_is_refused(self):
        dom = FakeDom()
        outcome = device(dom).act(Action("click", target="the button"))
        self.assertEqual(outcome.status, "blocked")
        self.assertIn("not an element ref", outcome.reason)
        self.assertEqual(dom.calls, [])


class GateTests(unittest.TestCase):
    def test_blocked_credential_never_touches_dom(self):
        dom = FakeDom()
        outcome = device(dom).act(
            Action("type", text="my password is hunter2", target="#1"))
        self.assertEqual(outcome.status, "blocked")
        self.assertIn("credential", outcome.reason)
        self.assertEqual(dom.calls, [])

    def test_confirm_without_approval_does_not_act(self):
        dom = FakeDom()
        outcome = device(dom).act(Action("click", text="delete account", target="#1"))
        self.assertEqual(outcome.status, "needs_approval")
        self.assertEqual(dom.calls, [])

    def test_approval_allows_confirm_action(self):
        dom = FakeDom()
        outcome = device(dom).act(Action("click", text="delete account", target="#1"),
                                  approval=Approval())
        self.assertEqual(outcome.status, "executed")
        self.assertEqual(dom.calls, [("click", {"ref": 1})])

    def test_approval_object_can_still_refuse(self):
        dom = FakeDom()
        outcome = device(dom).act(Action("click", text="delete account", target="#1"),
                                  approval=Approval(granted=False))
        self.assertEqual(outcome.status, "needs_approval")
        self.assertEqual(dom.calls, [])


class FailClosedTests(unittest.TestCase):
    def test_dom_error_becomes_an_error_outcome(self):
        dom = FakeDom(error=RuntimeError("pipe closed"))
        outcome = device(dom).act(Action("click", target="#1"))
        self.assertEqual(outcome.status, "error")
        self.assertIn("pipe closed", outcome.reason)
        self.assertEqual(outcome.calls, (("click", {"ref": 1}),))

    def test_malformed_snapshot_payload_becomes_an_error_outcome(self):
        class BadSnapshot(FakeDom):
            def snapshot(self):
                self._record("snapshot", {})
                return {"elements": []}

        outcome = device(BadSnapshot()).act(Action("observe"))
        self.assertEqual(outcome.status, "error")
        self.assertNotEqual(outcome.reason, "")


class DryRunTests(unittest.TestCase):
    def test_dry_run_records_the_call_without_performing_it(self):
        dom = FakeDom()
        dev = BrowserDevice(dom)  # DRY_RUN is the default
        outcome = dev.act(Action("click", target="#3"))
        self.assertEqual(outcome.status, "dry_run")
        self.assertEqual(outcome.calls, (("click", {"ref": 3}),))
        self.assertEqual(dev.planned, [("click", {"ref": 3})])
        self.assertEqual(dom.calls, [])

    def test_dry_run_still_blocks_credentials(self):
        dom = FakeDom()
        outcome = BrowserDevice(dom).act(
            Action("type", text="card number 4111", target="#1"))
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(dom.calls, [])


if __name__ == "__main__":
    unittest.main()
