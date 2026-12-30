"""Window manager tests: listing, resolution, gated actions, receipts, dry-run."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.display_topology import Display, DisplayTopology  # noqa: E402
from savvy.gate import GateDecision, Risk  # noqa: E402
from savvy.perception import Rect  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402
from savvy.approval import ApprovalAuthority  # noqa: E402
from savvy.window_manager import (  # noqa: E402
    WindowActionDenied, WindowAmbiguous, WindowError, WindowManager, WindowNotFound,
    WindowProviderError, WindowRequest, window_approval_action,
)


def topology():
    return DisplayTopology((
        Display("left", 0, 0, 1920, 1080, primary=True),
        Display("right", 1920, 0, 2560, 1440, scale=2.0),
    ))


def rows():
    return [
        {"id": "w1", "title": "Quarterly Report - Editor", "app": "notepad",
         "bounds": [100, 100, 800, 600], "focused": False},
        {"id": "w2", "title": "Inbox - Mail", "app": "mailer",
         "bounds": [2000, 100, 1200, 800], "focused": True},
        {"id": "w3", "title": "Quarterly Report - Preview", "app": "viewer",
         "bounds": [50, 50, 400, 300], "visible": False},
    ]


class ListingTests(unittest.TestCase):
    def test_list_assigns_displays_and_sorts_focused_first(self):
        ws = WindowManager(topology(), rows).list_windows()
        self.assertEqual([w.window_id for w in ws], ["w2", "w1"])
        self.assertEqual(ws[0].display_id, "right")
        self.assertEqual(ws[1].display_id, "left")
        self.assertTrue(ws[0].focused)

    def test_hidden_windows_included_on_request(self):
        ws = WindowManager(topology(), rows).list_windows(include_hidden=True)
        self.assertEqual(len(ws), 3)
        self.assertEqual({w.window_id: w.display_id for w in ws}["w3"], "left")

    def test_provider_errors_fail_closed(self):
        def boom():
            raise RuntimeError("uia down")

        with self.assertRaises(WindowProviderError):
            WindowManager(topology(), boom).list_windows()
        with self.assertRaises(WindowProviderError):
            WindowManager(topology(), lambda: "nope").list_windows()
        with self.assertRaises(WindowProviderError):
            WindowManager(topology(), lambda: rows() + [rows()[0]]).list_windows()
        with self.assertRaises(WindowProviderError):
            WindowManager(topology(), lambda: [{"id": "x", "bounds": [0, 0, 0, 10]}
                                               ]).list_windows()
        with self.assertRaises(WindowProviderError):
            WindowManager(topology(), lambda: [{"title": "no id"}]).list_windows()

    def test_non_topology_rejected(self):
        with self.assertRaises(Exception):
            WindowManager({"left": 1}, rows)
        with self.assertRaises(Exception):
            WindowManager(topology(), rows, dispatcher="nope")

    def test_off_topology_window_has_no_display(self):
        ws = WindowManager(topology(), lambda: [
            {"id": "far", "title": "Ghost", "app": "x", "bounds": [9000, 9000, 10, 10]}
        ]).list_windows()
        self.assertIsNone(ws[0].display_id)


class ResolveTests(unittest.TestCase):
    def test_resolve_by_id_exact_title_and_substring(self):
        wm = WindowManager(topology(), rows)
        self.assertEqual(wm.resolve("w1").window_id, "w1")
        self.assertEqual(wm.resolve("Inbox - Mail").window_id, "w2")
        self.assertEqual(wm.resolve("mail").window_id, "w2")

    def test_ambiguous_and_missing_and_empty(self):
        wm = WindowManager(topology(), rows)
        with self.assertRaises(WindowAmbiguous):
            wm.resolve("Quarterly Report")
        with self.assertRaises(WindowNotFound):
            wm.resolve("Calculator")
        with self.assertRaises(WindowError):
            wm.resolve("   ")


class ActionTests(unittest.TestCase):
    def test_focus_is_dry_run_plan_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = ReceiptLog(Path(tmp) / "receipts.jsonl")
            wm = WindowManager(topology(), rows, receipts=log)
            plan = wm.focus("Inbox - Mail")
            self.assertEqual(plan.status, "planned")
            self.assertEqual(plan.decision, "allow")
            self.assertEqual(plan.action, "focus")
            self.assertEqual(plan.after, {"x": 2000, "y": 100, "w": 1200, "h": 800})
            ok, _ = verify(log.path)
            self.assertTrue(ok)

    def test_dispatcher_receives_request_when_configured(self):
        seen: list[WindowRequest] = []

        def dispatch(request):
            seen.append(request)
            return {"ok": True, "detail": "focused"}

        wm = WindowManager(topology(), rows, dispatcher=dispatch)
        plan = wm.focus("w1")
        self.assertEqual(plan.status, "executed")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].action, "focus")
        self.assertEqual(seen[0].window_id, "w1")
        self.assertEqual(seen[0].display_id, "left")

    def test_dispatcher_failure_and_exception_are_refused(self):
        wm = WindowManager(topology(), rows, dispatcher=lambda req: {"ok": False})
        self.assertEqual(wm.focus("w1").status, "refused")

        def boom(req):
            raise OSError("permission denied")

        wm = WindowManager(topology(), rows, dispatcher=boom)
        plan = wm.focus("w1")
        self.assertEqual(plan.status, "refused")
        self.assertIn("dispatcher error", plan.reason)

    def test_move_with_display_relative_coords_clamps_inside_display(self):
        wm = WindowManager(topology(), rows)
        moved = wm.move("w1", 1500, 100, display_id="right")
        self.assertEqual(moved.after, {"x": 1920 + 1500, "y": 100, "w": 800, "h": 600})
        pushed = wm.move("w1", 2000, 900, display_id="right")
        self.assertEqual(pushed.after, {"x": 1920 + 1760, "y": 840, "w": 800, "h": 600})
        self.assertEqual(moved.display_id, "right")
        negative = wm.move("w1", -50, -50, display_id="left")
        self.assertEqual(negative.after, {"x": 0, "y": 0, "w": 800, "h": 600})

    def test_move_without_display_uses_virtual_coordinates(self):
        wm = WindowManager(topology(), rows)
        moved = wm.move("w1", 2100, 200)
        self.assertEqual(moved.after, {"x": 2100, "y": 200, "w": 800, "h": 600})

    def test_resize_clamps_to_display(self):
        wm = WindowManager(topology(), rows)
        resized = wm.resize("w2", 5000, 9000)
        self.assertEqual(resized.after, {"x": 1920, "y": 0, "w": 2560, "h": 1440})
        with self.assertRaises(Exception):
            wm.resize("w2", 0, 100)
        with self.assertRaises(Exception):
            wm.move("w2", "10", 0)

    def test_omitted_dispatcher_acknowledgement_is_refused(self):
        for outcome in (None, {}, {"ok": None}, {"ok": 1}, {"detail": "done"}):
            with self.subTest(outcome=outcome):
                wm = WindowManager(topology(), rows, dispatcher=lambda req: outcome)
                plan = wm.focus("w1")
                self.assertEqual(plan.status, "refused")
                self.assertNotEqual(plan.status, "executed")

    def test_partial_virtual_move_is_clamped_to_intersecting_display_not_primary(self):
        wm = WindowManager(topology(), rows)
        plan = wm.move("w1", 4000, 50)
        self.assertEqual(plan.after, {"x": 3680, "y": 50, "w": 800, "h": 600})
        self.assertEqual(plan.display_id, "right")

    def test_clamp_preserves_virtual_coordinates_and_rejects_unknown_display(self):
        wm = WindowManager(topology(), rows)
        far = wm.move("w1", 999999, 999999)
        self.assertEqual(far.after, {"x": 999999, "y": 999999, "w": 800, "h": 600})
        with self.assertRaises(WindowError):
            wm.move("w1", 10, 10, display_id="nope")
        with self.assertRaises(WindowError):
            wm.resize("w1", 100, 100, display_id="nope")

    def test_object_provider_with_flat_attributes(self):
        class Win:
            window_id = "obj1"
            title = "Object Window"
            app = "demo"
            x, y, width, height = 10, 20, 300, 200
            visible = True
            minimized = False
            focused = False

        wm = WindowManager(topology(), lambda: [Win()])
        window = wm.list_windows()[0]
        self.assertEqual(window.window_id, "obj1")
        self.assertEqual(window.bounds, Rect(10, 20, 300, 200))
        self.assertEqual(window.display_id, "left")

    def test_non_bool_dispatcher_ok_is_refused(self):
        wm = WindowManager(topology(), rows, dispatcher=lambda req: {"ok": "false"})
        plan = wm.focus("w1")
        self.assertEqual(plan.status, "refused")
        self.assertIn("bool", plan.reason)

    def test_confirmation_never_executes_without_host_approval(self):
        dispatched = []
        decision = (Risk.WRITE, GateDecision.CONFIRM, "confirm this window mutation")
        authority = ApprovalAuthority(b"test-window-secret")
        manager = WindowManager(
            topology(), rows,
            dispatcher=lambda req: dispatched.append(req) or {"ok": True},
            approval_authority=authority)
        with patch("savvy.window_manager.classify", return_value=decision):
            self.assertEqual(manager.focus("w1").status, "needs_approval")
            self.assertEqual(manager.focus("w1", approval_id="arbitrary").status, "refused")
            self.assertEqual(dispatched, [])
            ticket = authority.issue(window_approval_action(manager, "focus", "w1"))
            self.assertEqual(manager.focus("w1", approval=ticket).status, "executed")
            self.assertEqual(manager.focus("w1", approval=ticket).status, "needs_approval")
            with self.assertRaises(WindowError):
                manager.focus("w1", approval_id="arbitrary", approval=ticket)
            self.assertEqual(len(dispatched), 1)
        with patch("savvy.window_manager.classify", return_value=(
                Risk.WRITE, GateDecision.CONFIRM, "confirm this window mutation")):
            self.assertEqual(manager.focus("w1", approval=ticket).status, "needs_approval")
            self.assertEqual(manager.focus("w1", approval=ticket).status, "needs_approval")
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(manager.move("w1", 200, 200, approval=ticket).status,
                             "needs_approval")
            self.assertEqual(manager.resize("w1", 500, 400, approval=ticket).status,
                             "needs_approval")
            self.assertEqual(len(dispatched), 1)

    def test_confirmation_requires_real_gate_host_verifier(self):
        # "send" makes the real gate require confirmation; the fake id is not
        # proof. No verifier means no mutation even when explicitly requested.
        rows = [{"id": "w", "title": "Editor", "app": "send", "bounds": [10, 20, 300, 200]}]
        dispatched = []
        manager = WindowManager(topology(), lambda: rows,
                                dispatcher=lambda req: dispatched.append(req) or {"ok": True})
        for approval_id in (None, "garbage", "garbage"):
            self.assertIn(manager.focus("w", approval_id=approval_id).status,
                          {"needs_approval", "refused"})
        self.assertEqual(dispatched, [])

        manager.approval_authority = ApprovalAuthority(b"another-tests-secret")
        bound = window_approval_action(manager, "focus", "w")
        ticket = manager.approval_authority.issue(bound)
        self.assertEqual(manager.focus("w", approval=ticket).status, "executed")
        self.assertEqual(manager.focus("w", approval=ticket).status, "needs_approval")
        self.assertEqual(manager.move("w", 100, 100, approval=ticket).status,
                         "needs_approval")
        self.assertEqual(len(dispatched), 1)
        with self.assertRaises(TypeError):
            WindowManager(topology(), rows, dispatcher=lambda request: {"ok": True},
                          approval_checker=lambda action, ref: True)

    def test_approval_expiry_and_mutated_bounds_do_not_dispatch(self):
        dispatched = []
        clock = [1000.0]
        authority = ApprovalAuthority(b"test-expiry-secret", now=lambda: clock[0])
        manager = WindowManager(topology(), rows,
            dispatcher=lambda request: dispatched.append(request) or {"ok": True},
            approval_authority=authority)
        ticket = authority.issue(window_approval_action(manager, "focus", "w1"))
        clock[0] += 121
        with patch("savvy.window_manager.classify", return_value=(
                Risk.WRITE, GateDecision.CONFIRM, "confirm this window mutation")):
            self.assertEqual(manager.focus("w1", approval=ticket).status, "needs_approval")
            self.assertEqual(manager.resize("w1", 400, 400, approval=ticket).status,
                             "needs_approval")
        self.assertEqual(dispatched, [])

    def test_reported_display_must_match_topology_and_geometry(self):
        base = {"id": "w1", "title": "window", "app": "app", "bounds": [0, 0, 10, 10]}
        for display_id in ("missing", "right", "", 7):
            with self.subTest(display_id=display_id):
                row = {**base, "display_id": display_id}
                with self.assertRaises(WindowProviderError):
                    WindowManager(topology(), lambda: [row]).list_windows()
        row = {**base, "display_id": "left"}
        self.assertEqual(WindowManager(topology(), lambda: [row]).list_windows()[0].display_id,
                         "left")

    def test_native_state_strings_are_not_boolean_truth(self):
        for field in ("visible", "minimized", "focused"):
            row = {"id": "w1", "title": "window", "app": "app",
                   "bounds": [0, 0, 10, 10], field: "false"}
            with self.subTest(field=field), self.assertRaises(WindowProviderError):
                WindowManager(topology(), lambda: [row]).list_windows()

        wm = WindowManager(topology(), rows)
        plan = wm.minimize("w1")
        self.assertEqual(plan.status, "planned")
        self.assertEqual(plan.before, plan.after)

    def test_receipts_are_hash_only_and_chain_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = ReceiptLog(Path(tmp) / "receipts.jsonl")
            wm = WindowManager(topology(), rows, receipts=log)
            wm.focus("w1")
            wm.move("w1", 10, 20)
            text = log.path.read_text(encoding="utf-8")
            self.assertNotIn("Quarterly Report", text)
            self.assertIn("window.action", text)
            ok, reason = verify(log.path)
            self.assertTrue(ok, reason)

    def test_gate_blocks_traversal_window_id(self):
        evil = [{"id": "../evil", "title": "Trap", "app": "x",
                 "bounds": [0, 0, 100, 100]}]
        with tempfile.TemporaryDirectory() as tmp:
            log = ReceiptLog(Path(tmp) / "receipts.jsonl")
            wm = WindowManager(topology(), lambda: evil, receipts=log)
            with self.assertRaises(WindowActionDenied):
                wm.focus("../evil")
            self.assertIn('"status": "blocked"', log.path.read_text(encoding="utf-8"))

    def test_plan_is_json_safe(self):
        wm = WindowManager(topology(), rows)
        payload = wm.focus("w1").to_dict()
        self.assertEqual(payload["window_id"], "w1")
        self.assertEqual(len(payload["title_sha256"]), 16)
        self.assertEqual(payload["after"], {"x": 100, "y": 100, "w": 800, "h": 600})


if __name__ == "__main__":
    unittest.main()
