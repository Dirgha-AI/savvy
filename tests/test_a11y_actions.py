"""a11y action tests: gate routing, invoke/set-value readback, receipts, driver seam."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy.a11y import AtspiAdapter, JsonTextTransport  # noqa: E402
from savvy.a11y_actions import (  # noqa: E402
    EXECUTED, NEEDS_APPROVAL, PLANNED, REFUSED, UNAVAILABLE, VERIFIED,
    A11yActionError, A11yActuationDriver, A11yActionSession,
)
from savvy.receipts import ReceiptLog, verify  # noqa: E402


STATE = {"value": "", "clicked": False, "enabled": True}


def payload():
    return {
        "app": "Demo",
        "window": "Demo",
        "root": {
            "role": "window", "name": "Demo", "bounds": [0, 0, 400, 300],
            "states": ["enabled", "showing"],
            "children": [
                {"role": "push button", "name": "Save",
                 "states": ["enabled", "showing"] if STATE["enabled"] else ["disabled", "showing"],
                 "bounds": [10, 10, 80, 30], "actions": ["click"]},
                {"role": "entry", "name": "Name", "value": STATE["value"],
                 "states": ["enabled", "showing"],
                 "bounds": [10, 50, 200, 30], "actions": ["set-value"]},
                {"role": "checkbox", "name": "Clicked",
                 "states": ["enabled", "showing"] + (["checked"] if STATE["clicked"] else []),
                 "bounds": [10, 90, 20, 20], "actions": ["click"]},
            ],
        },
    }


class FakeDriver(A11yActuationDriver):
    def __init__(self, *, fail=False, mismatch=False):
        self.fail = fail
        self.mismatch = mismatch
        self.calls: list[tuple] = []

    def invoke(self, ref):
        self.calls.append(("invoke", ref))
        if self.fail:
            raise RuntimeError("a11y api error")
        STATE["clicked"] = True

    def set_value(self, ref, value):
        self.calls.append(("set_value", ref, value))
        if self.fail:
            raise RuntimeError("a11y api error")
        STATE["value"] = value + ("!" if self.mismatch else "")


def adapter():
    return AtspiAdapter(JsonTextTransport(lambda: payload()))


class Setup(unittest.TestCase):
    def setUp(self):
        STATE.update(value="", clicked=False, enabled=True)


class GateTests(Setup):
    def test_invoke_without_driver_is_planned(self):
        session = A11yActionSession(adapter())
        result = session.invoke("Save")
        self.assertEqual(result.status, PLANNED)
        self.assertEqual(result.reason_code, "dry_run")
        self.assertFalse(result.executed)
        self.assertFalse(result.verified)

    def test_missing_and_disabled_nodes_are_refused(self):
        driver = FakeDriver()
        session = A11yActionSession(adapter(), driver=driver)
        self.assertEqual(session.invoke("Nope").reason_code, "node_missing")
        STATE["enabled"] = False
        session.observe()
        self.assertEqual(session.invoke("Save").reason_code, "node_missing")
        result = session.invoke(2)
        self.assertEqual(result.status, REFUSED)
        self.assertEqual(result.reason_code, "node_disabled")
        self.assertEqual(driver.calls, [])

    def test_confirm_value_needs_approval_then_runs(self):
        driver = FakeDriver()
        session = A11yActionSession(adapter(), driver=driver)
        value = "send payment of $10"
        denied = session.set_value("Name", value)
        self.assertEqual(denied.status, NEEDS_APPROVAL)
        self.assertEqual(denied.reason_code, "approval_required")
        self.assertEqual(driver.calls, [])
        approved = session.set_value("Name", value, approval_id="apr-1")
        self.assertEqual(approved.status, VERIFIED)
        self.assertEqual(driver.calls, [("set_value", 3, value)])

    def test_blocked_action_is_refused_without_driving(self):
        from savvy.gate import GateDecision

        driver = FakeDriver()
        session = A11yActionSession(adapter(), driver=driver)
        session.observe()
        node = session.tree.find("Save")
        result = session._gate("invoke", node, GateDecision.BLOCK, "")
        self.assertEqual(result.status, REFUSED)
        self.assertEqual(result.reason_code, "gate_blocked")
        self.assertEqual(driver.calls, [])

    def test_unavailable_backend_fails_closed(self):
        bad = AtspiAdapter(JsonTextTransport(error=RuntimeError("bus down")))
        result = A11yActionSession(bad, driver=FakeDriver()).invoke("Save")
        self.assertEqual(result.status, UNAVAILABLE)
        self.assertEqual(result.reason_code, "backend_unavailable")

    def test_non_string_value_is_rejected(self):
        with self.assertRaises(A11yActionError):
            A11yActionSession(adapter()).set_value("Name", 42)


class ReadbackTests(Setup):
    def test_invoke_verifies_on_tree_change(self):
        driver = FakeDriver()
        session = A11yActionSession(adapter(), driver=driver)
        result = session.invoke("Save")
        self.assertEqual(result.status, VERIFIED)
        self.assertTrue(result.verified)
        self.assertTrue(result.executed)
        self.assertEqual(driver.calls, [("invoke", 2)])

    def test_invoke_without_change_is_executed_not_verified(self):
        class Noop(A11yActuationDriver):
            def invoke(self, ref):
                self.called = True

        result = A11yActionSession(adapter(), driver=Noop()).invoke("Save")
        self.assertEqual(result.status, EXECUTED)
        self.assertFalse(result.verified)
        self.assertEqual(result.reason_code, "readback_no_change")

    def test_invoke_caller_predicate_overrides_digest(self):
        driver = FakeDriver()
        session = A11yActionSession(adapter(), driver=driver)
        result = session.invoke("Save", verify=lambda tree, node: False)
        self.assertEqual(result.status, EXECUTED)
        result = session.invoke("Save", verify=lambda tree, node: True)
        self.assertEqual(result.status, VERIFIED)

    def test_set_value_verified_on_matching_readback(self):
        driver = FakeDriver()
        session = A11yActionSession(adapter(), driver=driver)
        result = session.set_value("Name", "ada")
        self.assertEqual(result.status, VERIFIED)
        self.assertTrue(result.verified)
        self.assertEqual(driver.calls, [("set_value", 3, "ada")])
        self.assertEqual(STATE["value"], "ada")

    def test_set_value_mismatch_is_executed_not_verified(self):
        session = A11yActionSession(adapter(), driver=FakeDriver(mismatch=True))
        result = session.set_value("Name", "ada")
        self.assertEqual(result.status, EXECUTED)
        self.assertFalse(result.verified)
        self.assertEqual(result.reason_code, "readback_mismatch")

    def test_set_value_unchanged_is_refused(self):
        STATE["value"] = "ada"
        driver = FakeDriver()
        session = A11yActionSession(adapter(), driver=driver)
        result = session.set_value("Name", "ada")
        self.assertEqual(result.status, REFUSED)
        self.assertEqual(result.reason_code, "value_unchanged")
        self.assertEqual(driver.calls, [])

    def test_driver_error_is_refused(self):
        session = A11yActionSession(adapter(), driver=FakeDriver(fail=True))
        self.assertEqual(session.invoke("Save").reason_code, "driver_error")
        self.assertEqual(session.set_value("Name", "ada").reason_code, "driver_error")


class ReceiptTests(Setup):
    def test_receipts_are_hash_only_and_chain_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipts.jsonl"
            receipts = ReceiptLog(path)
            session = A11yActionSession(adapter(), driver=FakeDriver(), receipts=receipts)
            session.invoke("Save")
            session.set_value("Name", "secret-value-here")
            ok, message = verify(path)
            self.assertTrue(ok, message)
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("secret-value-here", text)
            first = __import__("json").loads(text.splitlines()[0])
            self.assertEqual(first["kind"], "a11y.action")
            self.assertEqual(first["payload"]["action_kind"], "invoke")
            self.assertTrue(first["payload"]["verified"])
            second = __import__("json").loads(text.splitlines()[1])
            self.assertIn("value_sha256", second["payload"])
            self.assertEqual(len(second["payload"]["value_sha256"]), 64)

    def test_refused_result_is_receipted(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipts.jsonl"
            receipts = ReceiptLog(path)
            session = A11yActionSession(adapter(), receipts=receipts)
            session.invoke("Missing")
            row = __import__("json").loads(path.read_text(encoding="utf-8").strip())
            self.assertEqual(row["payload"]["status"], REFUSED)
            self.assertEqual(row["payload"]["reason_code"], "node_missing")


if __name__ == "__main__":
    unittest.main()
