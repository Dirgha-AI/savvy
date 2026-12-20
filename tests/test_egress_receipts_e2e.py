"""End-to-end: egress guard + signed action receipts inside one executor flow.

The unit tests prove the guard decides a URL and the receipts sign a record.
This file proves they compose in the real ``BrowserExecutor.act`` path: the
gate decision, the dispatch-time re-check, the redirect re-validation and the
receipt write all happen in one call, against a recording fake transport.

Everything is offline: the resolver is injected (a fake answer per call), the
transport is a fake object, and no socket is opened. The transport's call list
is the evidence for "blocked means nothing was dispatched".

Run: pytest tests/test_egress_receipts_e2e.py -q
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.action_receipts import (  # noqa: E402
    ActionReceiptError,
    ActionReceiptLog,
    require_action_receipts,
    verify_action_receipts,
)
from savvy.browser_device import Approval  # noqa: E402
from savvy.browser_executor import BrowserExecutor  # noqa: E402
from savvy.egress import EgressGuard, SessionAllowlist  # noqa: E402
from savvy.gate import ActuationMode  # noqa: E402
from savvy.receipt_v1 import Ed25519Signer, Ed25519Verifier  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402

SEED = bytes(range(32))
PUBLIC_IP = "93.184.216.34"
PRIVATE_IP = "10.0.0.9"
ALLOWED = "api.example.test"
METADATA = "169.254.169.254"
METADATA_URL = f"https://{METADATA}/latest/meta-data/"


def signer() -> Ed25519Signer:
    return Ed25519Signer(SEED)


def verifier() -> Ed25519Verifier:
    return Ed25519Verifier(signer().public_key)


class ScriptedTransport:
    """Fake transport: records every call and replays a scripted navigate result.

    ``navigate_result`` models what a real transport reports after it followed
    redirects on its own, which is exactly the surface the executor has to
    re-validate.
    """

    def __init__(self, navigate_result: dict | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.navigate_result = (
            {"ok": True} if navigate_result is None else dict(navigate_result))

    def call(self, method: str, params: dict) -> dict:
        self.calls.append((method, dict(params)))
        if method == "navigate":
            return dict(self.navigate_result)
        if method == "a11y_snapshot":
            return {"elements": []}
        return {"ok": True}

    def methods(self) -> list[str]:
        return [method for method, _params in self.calls]


def guard(answers: dict[str, list[str]] | None = None) -> EgressGuard:
    """Guard over one allowlisted host; each lookup pops the next fake answer.

    A single-answer list is a stable host; a two-answer list models a name that
    answers differently at gate time and again at dispatch time (rebinding).
    """
    answers = {ALLOWED: [PUBLIC_IP]} if answers is None else answers

    def resolve(host: str, port: int) -> tuple[str, ...]:
        # Unknown names still resolve (public) so an unlisted host reaches the
        # approval branch instead of failing as a resolution error.
        queue = answers.get(host, [PUBLIC_IP])
        return (queue.pop(0),) if len(queue) > 1 else (queue[0],)

    return EgressGuard(SessionAllowlist((ALLOWED,)), resolver=resolve)


def records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


class ExecutorFixture:
    """One live-mode executor wired with guard, unsigned log and signed log."""

    def __init__(self, tmp: Path, transport: ScriptedTransport,
                 egress: EgressGuard) -> None:
        self.actions_path = tmp / "actions.jsonl"
        self.browser_path = tmp / "browser.jsonl"
        self.transport = transport
        self.actions = ActionReceiptLog(self.actions_path, signer())
        self.executor = BrowserExecutor(
            transport=transport,
            mode=ActuationMode.DRIVE,
            egress=egress,
            receipts=ReceiptLog(self.browser_path),
            action_receipts=self.actions,
        )

    def action_records(self) -> list[dict]:
        return [rec["payload"] for rec in records(self.actions_path)]

    def browser_records(self) -> list[dict]:
        return [rec["payload"] for rec in records(self.browser_path)]

    def assert_chain_verifies(self, case: unittest.TestCase) -> None:
        ok, errors = verify_action_receipts(self.actions_path, verifier())
        case.assertTrue(ok, errors)
        require_action_receipts(self.actions_path, verifier())
        browser_ok, browser_error = verify(self.browser_path)
        case.assertTrue(browser_ok, browser_error)
        # No raw host, URL or message may reach the signed action chain.
        text = self.actions_path.read_text(encoding="utf-8")
        case.assertNotIn(ALLOWED, text)
        case.assertNotIn(METADATA, text)


class AllowlistedNavigationTests(unittest.TestCase):
    def test_allowlisted_navigation_dispatches_and_writes_a_verifiable_receipt(self):
        with TemporaryDirectory() as tmp:
            fixture = ExecutorFixture(Path(tmp), ScriptedTransport(), guard())
            out = fixture.executor.act(
                {"kind": "navigate", "url": f"https://{ALLOWED}/dashboard"})

            self.assertEqual(out.status, "executed")
            self.assertEqual(fixture.transport.methods(), ["navigate"])
            self.assertEqual(fixture.transport.calls[0][1],
                             {"url": f"https://{ALLOWED}/dashboard"})

            fixture.assert_chain_verifies(self)
            action = fixture.action_records()[-1]
            self.assertEqual(action["action_kind"], "navigate")
            self.assertEqual(action["status"], "executed")
            self.assertEqual(action["reason_code"], "dispatched")
            self.assertEqual(action["mode"], "drive")
            self.assertEqual(action["step"], 1)
            self.assertEqual(fixture.browser_records()[-1]["reason"], "dispatched")


class BlockedNavigationTests(unittest.TestCase):
    def test_blocked_host_never_calls_the_transport_and_no_receipt_claims_success(self):
        with TemporaryDirectory() as tmp:
            fixture = ExecutorFixture(Path(tmp), ScriptedTransport(), guard())
            out = fixture.executor.act({"kind": "navigate", "url": METADATA_URL})

            self.assertEqual(out.status, "blocked")
            self.assertEqual(fixture.transport.calls, [],
                             "a blocked host must not reach dispatch")
            # Block text is the fixed reason code plus the redacted domain; an
            # IP literal is already as specific as a log needs and stays whole.
            self.assertIn("ip_literal_metadata", out.reason)

            fixture.assert_chain_verifies(self)
            actions = fixture.action_records()
            self.assertEqual([rec["status"] for rec in actions], ["blocked"])
            self.assertEqual(actions[0]["reason_code"], "egress_blocked")
            # The unsigned log records the refusal too, never as a success.
            self.assertEqual(fixture.browser_records()[-1]["status"], "blocked")
            self.assertEqual(fixture.browser_records()[-1]["reason"], "egress_blocked")


class RedirectChainTests(unittest.TestCase):
    def test_redirect_to_blocked_host_ends_with_egress_redirect_blocked(self):
        transport = ScriptedTransport(
            {"ok": True, "redirects": [f"https://{ALLOWED}/step-2"], "url": METADATA_URL})
        with TemporaryDirectory() as tmp:
            fixture = ExecutorFixture(Path(tmp), transport, guard())
            out = fixture.executor.act(
                {"kind": "navigate", "url": f"https://{ALLOWED}/start"})

            self.assertEqual(out.status, "blocked")
            self.assertIn("egress", out.reason)
            # The executor asked for one navigation; it never asked for the hop.
            self.assertEqual([url for _m, url in
                              ((m, p.get("url")) for m, p in transport.calls)],
                             [f"https://{ALLOWED}/start"])

            fixture.assert_chain_verifies(self)
            actions = fixture.action_records()
            self.assertEqual(len(actions), 1,
                             "the blocked hop gets no receipt of its own")
            self.assertEqual(actions[0]["reason_code"], "egress_redirect_blocked")
            self.assertEqual(actions[0]["status"], "blocked")
            self.assertEqual([rec["status"] for rec in actions], ["blocked"])
            self.assertEqual(fixture.browser_records()[-1]["reason"],
                             "egress_redirect_blocked")


class UnlistedHostApprovalTests(unittest.TestCase):
    def test_unlisted_host_needs_approval_and_only_proceeds_when_approved(self):
        with TemporaryDirectory() as tmp:
            fixture = ExecutorFixture(Path(tmp), ScriptedTransport(), guard())

            first = fixture.executor.act(
                {"kind": "navigate", "url": "https://new.example.test/"})
            self.assertEqual(first.status, "needs_approval")
            self.assertIn("new.example.test", first.reason,
                          "the approval prompt names the exact host")
            self.assertEqual(fixture.transport.calls, [])

            refused = fixture.executor.act(
                {"kind": "navigate", "url": "https://new.example.test/"},
                approval=Approval(granted=False))
            self.assertEqual(refused.status, "needs_approval")
            self.assertEqual(fixture.transport.calls, [],
                             "a withheld approval must not dispatch")

            granted = fixture.executor.act(
                {"kind": "navigate", "url": "https://new.example.test/"},
                approval=Approval(granted=True))
            self.assertEqual(granted.status, "executed")
            self.assertEqual(fixture.transport.methods(), ["navigate"])

            fixture.assert_chain_verifies(self)
            self.assertEqual(
                [rec["reason_code"] for rec in fixture.action_records()],
                ["needs_approval", "needs_approval", "dispatched"])
            self.assertEqual(
                [rec["status"] for rec in fixture.action_records()],
                ["needs_approval", "needs_approval", "executed"])


class ReceiptIntegrityTests(unittest.TestCase):
    """Tamper, reorder and duplicate all fail closed against the same chain."""

    def _seeded(self, tmp: Path) -> ExecutorFixture:
        fixture = ExecutorFixture(
            tmp, ScriptedTransport({"ok": True, "url": METADATA_URL}), guard())
        fixture.executor.act({"kind": "navigate", "url": f"https://{ALLOWED}/one"})
        fixture.executor.act({"kind": "navigate", "url": METADATA_URL})
        fixture.executor.act({"kind": "navigate", "url": f"https://{ALLOWED}/two"})
        return fixture

    def test_tampered_receipt_fails_verification(self):
        with TemporaryDirectory() as tmp:
            fixture = self._seeded(Path(tmp))
            fixture.assert_chain_verifies(self)

            text = fixture.actions_path.read_text(encoding="utf-8")
            fixture.actions_path.write_text(
                text.replace('"reason_code":"egress_redirect_blocked"',
                             '"reason_code":"dispatched"'),
                encoding="utf-8")
            ok, errors = verify_action_receipts(fixture.actions_path, verifier())
            self.assertFalse(ok)
            self.assertTrue(any("signature" in e or "hash" in e for e in errors), errors)
            with self.assertRaises(ActionReceiptError):
                require_action_receipts(fixture.actions_path, verifier())

    def test_reordered_receipts_fail_verification(self):
        with TemporaryDirectory() as tmp:
            fixture = self._seeded(Path(tmp))
            lines = [line for line in
                     fixture.actions_path.read_text(encoding="utf-8").splitlines()
                     if line.strip()]
            self.assertEqual(len(lines), 3)
            lines[1], lines[2] = lines[2], lines[1]
            fixture.actions_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            ok, errors = verify_action_receipts(fixture.actions_path, verifier())
            self.assertFalse(ok, "a reordered chain must not verify")
            self.assertTrue(any("prev mismatch" in e or "seq gap" in e for e in errors),
                            errors)
            with self.assertRaises(ActionReceiptError):
                require_action_receipts(fixture.actions_path, verifier())

    def test_duplicate_receipt_fails_verification(self):
        with TemporaryDirectory() as tmp:
            fixture = self._seeded(Path(tmp))
            text = fixture.actions_path.read_text(encoding="utf-8")
            first = text.splitlines()[0]
            fixture.actions_path.write_text(text + first + "\n", encoding="utf-8")

            ok, errors = verify_action_receipts(fixture.actions_path, verifier())
            self.assertFalse(ok, "a duplicated record must not verify")
            self.assertTrue(any("prev mismatch" in e or "seq gap" in e for e in errors),
                            errors)
            with self.assertRaises(ActionReceiptError):
                require_action_receipts(fixture.actions_path, verifier())


class DnsRebindingTests(unittest.TestCase):
    def test_allowlisted_name_resolving_to_a_private_ip_is_blocked_at_dispatch(self):
        # First lookup answers public (gate passes), second answers private: the
        # dispatch-time re-check is the only thing between this and a real call.
        transport = ScriptedTransport()
        with TemporaryDirectory() as tmp:
            fixture = ExecutorFixture(
                Path(tmp), transport, guard({ALLOWED: [PUBLIC_IP, PRIVATE_IP]}))
            out = fixture.executor.act({"kind": "navigate", "url": f"https://{ALLOWED}/"})

            self.assertEqual(out.status, "blocked")
            self.assertEqual(transport.calls, [],
                             "the rebound name must not be dispatched")
            self.assertNotIn(ALLOWED, out.reason)

            fixture.assert_chain_verifies(self)
            actions = fixture.action_records()
            self.assertEqual([rec["status"] for rec in actions], ["blocked"])
            self.assertEqual(actions[0]["reason_code"], "egress_blocked")


if __name__ == "__main__":
    unittest.main()
