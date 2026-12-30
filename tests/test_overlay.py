"""Overlay/HUD tests: capture exclusion, a11y/keyboard, approvals, loopback HTTP."""
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.observe import Observer  # noqa: E402
from savvy.overlay import (  # noqa: E402
    InMemoryApprovalStore,
    OVERLAY_RECEIPT_KIND,
    OverlayHud,
    OverlayServer,
    OverlayWindow,
    render_overlay_html,
)
from savvy.perception import Rect  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402
from savvy.receipt_schema import validate_chain  # noqa: E402

W = H = 128


class Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class _Markup(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict]] = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def handle_startendtag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def find(self, tag: str, **attrs):
        for name, got in self.tags:
            if name != tag:
                continue
            if all(got.get(key) == value for key, value in attrs.items()):
                return got
        return None

    def find_by_id(self, element_id: str):
        for _, attrs in self.tags:
            if attrs.get("id") == element_id:
                return attrs
        return None


def _markup(text: str) -> _Markup:
    parser = _Markup()
    parser.feed(text)
    return parser


def _frame(fill: int = 0, changes=()) -> bytes:
    data = bytearray([fill]) * (W * H)
    for x, y, value in changes:
        data[y * W + x] = value
    return bytes(data)


def _uia(role: str, name: str, bounds) -> dict:
    return {"ref": 1, "role": role, "name": name, "bounds": bounds,
            "enabled": True, "offscreen": False}


class CaptureExclusionTests(unittest.TestCase):
    def test_overlay_window_marks_bounds_excluded(self):
        hud = OverlayHud(window_id="savvy-hud", window_bounds=(0, 0, 64, 64))
        self.assertEqual(hud.exclusion_rects(), (Rect(0, 0, 64, 64),))
        self.assertEqual(hud.excluded_windows(), (hud.window,))
        self.assertTrue(hud.window.excluded_from_capture)
        self.assertEqual(hud.window.to_dict()["excluded_from_capture"], True)

    def test_hidden_or_unmarked_window_is_not_excluded(self):
        hidden = OverlayWindow(window_id="hidden", bounds=(0, 0, 64, 64), visible=False)
        self.assertEqual(hidden.exclusion_rects(), ())
        kept = OverlayWindow(window_id="kept", bounds=(0, 0, 64, 64),
                             excluded_from_capture=False)
        self.assertEqual(kept.exclusion_rects(), ())
        hud = OverlayHud(window=kept)
        self.assertEqual(hud.excluded_windows(), ())
        self.assertEqual(hud.exclusion_rects(), ())

    def test_observer_masks_overlay_pixels_blocks_and_elements(self):
        hud = OverlayHud(window_id="savvy-overlay", window_bounds=(0, 0, 64, 64))
        frames = [
            _frame(),
            _frame(changes=[(0, 0, 255), (100, 100, 200)]),
        ]
        observer = Observer(
            capture=lambda w, h: frames.pop(0),
            uia=lambda: [
                _uia("Button", "Overlay approve", [8, 8, 40, 20]),
                _uia("Button", "Screen save", [80, 80, 30, 20]),
            ],
            width=W,
            height=H,
            exclude_windows=hud.excluded_windows(),
        )
        first = observer.observe()
        self.assertEqual(first.frame[0], 0)  # masked even on the first pass
        second = observer.observe()

        self.assertEqual(second.changed, [(64, 64)])
        self.assertEqual(second.frame[0], 0)  # overlay pixel never survives
        self.assertEqual(second.frame[100 * W + 100], 200)
        self.assertEqual([e.name for e in second.elements], ["Screen save"])
        self.assertNotIn("Overlay approve", second.summary())

        self.assertEqual(second.excluded, (Rect(0, 0, 64, 64),))
        self.assertEqual(second.excluded_windows, ("savvy-overlay",))
        meta = second.screenshot_metadata()
        self.assertEqual(meta["excluded_windows"], ["savvy-overlay"])
        self.assertEqual(meta["excluded_regions"], [{"x": 0, "y": 0, "w": 64, "h": 64}])
        self.assertEqual(meta["changed_count"], 1)
        self.assertEqual(meta["element_count"], 1)
        self.assertNotIn("Overlay approve", json.dumps(meta))

    def test_observer_accepts_dict_window_descriptors(self):
        observer = Observer(
            capture=lambda w, h: _frame(fill=0, changes=[(0, 0, 255)]),
            uia=lambda: [_uia("Button", "Overlay approve", [8, 8, 40, 20])],
            width=W,
            height=H,
            exclude_windows=[{"window_id": "hud", "bounds": [0, 0, 64, 64]}],
        )
        observation = observer.observe()
        self.assertEqual(observation.frame[0], 0)
        self.assertEqual(observation.elements, [])
        self.assertEqual(observation.excluded_windows, ("hud",))

    def test_non_excluded_window_leaves_observation_untouched(self):
        window = OverlayWindow(window_id="kept", bounds=(0, 0, 64, 64),
                               excluded_from_capture=False)
        observer = Observer(
            capture=lambda w, h: _frame(changes=[(0, 0, 255)]),
            uia=lambda: [_uia("Button", "Overlay approve", [8, 8, 40, 20])],
            width=W,
            height=H,
            exclude_windows=[window],
        )
        observation = observer.observe()
        self.assertEqual(observation.frame[0], 255)
        self.assertEqual([e.name for e in observation.elements], ["Overlay approve"])
        self.assertEqual(observation.excluded_windows, ())


class AccessibilityTests(unittest.TestCase):
    def _hud_with_pending(self):
        hud = OverlayHud(window_bounds=(0, 0, 320, 120), reduced_motion=True)
        hud.set_status("listening")
        hud.set_step(4, "confirm send")
        hud.set_highlight((20, 30, 100, 40), "Send button")
        hud.request_approval(4, "Send the message?", approval_id="ap-4")
        return hud

    def test_dom_roles_labels_tabindex_and_shortcuts(self):
        html = self._hud_with_pending().render_html()
        doc = _markup(html)
        main = doc.find("main", id="hud")
        self.assertEqual(main.get("role"), "region")
        self.assertEqual(main.get("aria-label"), "Savvy HUD")
        status = doc.find("section", id="status")
        self.assertEqual(status.get("role"), "status")
        self.assertEqual(status.get("aria-live"), "polite")
        self.assertEqual(status.get("aria-atomic"), "true")
        canvas = doc.find("canvas", id="highlight-canvas")
        self.assertEqual(canvas.get("aria-hidden"), "true")

        dialog = doc.find("div", id="approval-prompt")
        self.assertEqual(dialog.get("role"), "dialog")
        self.assertEqual(dialog.get("aria-modal"), "true")
        self.assertEqual(dialog.get("aria-labelledby"), "approval-title")
        self.assertEqual(dialog.get("aria-describedby"), "approval-detail")
        self.assertEqual(dialog.get("tabindex"), "-1")
        self.assertNotIn("hidden", dialog)

        approve = doc.find("button", id="approve-btn")
        self.assertEqual(approve.get("type"), "button")
        self.assertEqual(approve.get("tabindex"), "0")
        self.assertEqual(approve.get("accesskey"), "a")
        self.assertEqual(approve.get("aria-keyshortcuts"), "A")
        self.assertIn("Approve", approve.get("aria-label"))
        self.assertEqual(approve.get("data-decision"), "approve")

        deny = doc.find("button", id="deny-btn")
        self.assertEqual(deny.get("type"), "button")
        self.assertEqual(deny.get("tabindex"), "0")
        self.assertEqual(deny.get("accesskey"), "d")
        self.assertEqual(deny.get("aria-keyshortcuts"), "D Escape")
        self.assertIn("Deny", deny.get("aria-label"))
        self.assertEqual(deny.get("data-decision"), "deny")

    def test_prompt_hidden_without_pending_and_visible_with_pending(self):
        idle = OverlayHud().render_html()
        self.assertIn("hidden", _markup(idle).find("div", id="approval-prompt"))
        pending = self._hud_with_pending().render_html()
        dialog = _markup(pending).find("div", id="approval-prompt")
        self.assertNotIn("hidden", dialog)
        self.assertIn("Send the message?", pending)
        self.assertIn("Step 4: confirm send", pending)
        self.assertIn("Target bounds 20,30 100x40: Send button", pending)

    def test_keyboard_focus_polling_and_reduced_motion_hooks(self):
        html = self._hud_with_pending().render_html()
        for needle in (
            "document.addEventListener('keydown'",
            "key === 'a'",
            "key === 'd' || key === 'escape'",
            "key === 'tab'",
            "trapFocus(event)",
            "denyBtn.focus()",
            "document.activeElement.blur()",
            "fetch('/decision'",
            "fetch('/state'",
            "prefers-reduced-motion: reduce",
            "animation: none !important",
            "prefersReducedMotion()",
            "requestAnimationFrame",
        ):
            self.assertIn(needle, html)
        self.assertIn('"reduced_motion":true', html)
        self.assertIn('data-reduced-motion="true"', html)

    def test_state_and_labels_are_html_and_script_escaped(self):
        hud = OverlayHud()
        hud.set_status("<script>alert(1)</script>")
        hud.request_approval(1, "</script><img src=x onerror=alert(1)>",
                             approval_id="ap-x")
        html = hud.render_html()
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertNotIn("</script><img", html)
        self.assertIn("<\\/script>", html)


class ApprovalAuditTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "receipts.jsonl"
        self.log = ReceiptLog(self.path)
        self.clock = Clock(1000.0)
        self.hud = OverlayHud(receipts=self.log, now=self.clock,
                              window_bounds=(10, 20, 300, 100))

    def _records(self):
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def test_state_roundtrip_and_highlight(self):
        self.hud.set_status("listening")
        self.hud.set_step(2, "click Save")
        self.hud.set_highlight((10, 20, 80, 30), "Save button")
        state = self.hud.state_dict()
        self.assertEqual(state["session_status"], "listening")
        self.assertEqual(state["step"], 2)
        self.assertEqual(state["step_label"], "click Save")
        self.assertEqual(state["highlight"],
                         {"x": 10, "y": 20, "w": 80, "h": 30, "label": "Save button"})
        self.assertIsNone(state["approval"])
        self.assertEqual(state["overlay_window"]["bounds"],
                         {"x": 10, "y": 20, "w": 300, "h": 100})
        self.assertEqual(state["overlay_window"]["excluded_from_capture"], True)
        self.hud.set_step(3)
        self.assertIsNone(self.hud.state_dict()["highlight"])

    def test_approve_flow_updates_state_and_logs_receipt(self):
        self.hud.set_step(3, "delete draft")
        pending = self.hud.request_approval(
            3, "Delete the draft?", approval_id="ap-1",
            action_hash="a" * 64, risk="destructive")
        self.assertEqual(pending.approval_id, "ap-1")
        state = self.hud.state_dict()
        self.assertEqual(state["approval"]["approval_id"], "ap-1")
        self.assertEqual(state["pending_count"], 1)

        self.clock.t = 1234.0
        decision = self.hud.approve("ap-1")
        self.assertTrue(decision.granted)
        self.assertEqual(decision.decision, "approve")
        self.assertEqual(decision.source, "human")
        self.assertEqual(decision.timestamp, 1234.0)
        self.assertEqual(decision.reason, "approved")
        self.assertEqual(self.hud.pending_approvals(), ())
        state = self.hud.state_dict()
        self.assertIsNone(state["approval"])
        self.assertEqual(state["pending_count"], 0)
        self.assertEqual(state["last_decision"]["decision"], "approve")

        records = self._records()
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["kind"], OVERLAY_RECEIPT_KIND)
        self.assertEqual(record["payload"], {
            "approval_id": "ap-1",
            "step": 3,
            "decision": "approve",
            "granted": True,
            "source": "human",
            "timestamp": 1234.0,
            "reason": "approved",
            "action_hash": "a" * 64,
        })
        ok, message = verify(self.path)
        self.assertTrue(ok, message)
        valid, errors = validate_chain(self.path)
        self.assertTrue(valid, errors)

    def test_deny_flow_updates_state_and_logs_receipt(self):
        self.hud.request_approval(5, "Pay invoice", approval_id="ap-2")
        self.clock.t = 2000.0
        decision = self.hud.deny("ap-2")
        self.assertFalse(decision.granted)
        self.assertEqual(decision.decision, "deny")
        self.assertEqual(decision.reason, "denied")
        self.assertIsNone(self.hud.current_approval())
        record = self._records()[-1]
        self.assertEqual(record["kind"], OVERLAY_RECEIPT_KIND)
        self.assertEqual(record["payload"]["decision"], "deny")
        self.assertFalse(record["payload"]["granted"])
        self.assertEqual(record["payload"]["timestamp"], 2000.0)
        self.assertEqual(record["payload"]["step"], 5)

    def test_injected_input_cannot_approve_and_is_audited(self):
        self.hud.request_approval(7, "Send email", approval_id="ap-3")
        decision = self.hud.approve("ap-3", source="injected")
        self.assertFalse(decision.granted)
        self.assertEqual(decision.decision, "deny")
        self.assertEqual(decision.source, "injected")
        self.assertIn("injected", decision.reason)
        self.assertIsNone(self.hud.current_approval())
        record = self._records()[-1]
        self.assertEqual(record["payload"]["decision"], "deny")
        self.assertFalse(record["payload"]["granted"])
        self.assertEqual(record["payload"]["source"], "injected")

    def test_unknown_or_resolved_decision_returns_none_without_receipt(self):
        self.assertIsNone(self.hud.decide("missing", "approve"))
        self.assertEqual(self._records(), [])
        self.hud.request_approval(1, "Approve?", approval_id="ap-4")
        self.assertIsNotNone(self.hud.approve("ap-4"))
        self.assertIsNone(self.hud.approve("ap-4"))
        self.assertEqual(len(self._records()), 1)

    def test_bad_choice_does_not_consume_pending(self):
        self.hud.request_approval(1, "Approve?", approval_id="ap-5")
        with self.assertRaises(ValueError):
            self.hud.decide("ap-5", "maybe")
        self.assertIsNotNone(self.hud.current_approval())
        self.assertEqual(self._records(), [])
        self.assertIsNotNone(self.hud.deny("ap-5"))

    def test_duplicate_id_and_pluggable_store(self):
        store = InMemoryApprovalStore(now=self.clock)
        hud = OverlayHud(receipts=self.log, store=store, now=self.clock)
        self.assertIs(hud.store, store)
        hud.request_approval(1, "Approve?", approval_id="dup")
        with self.assertRaises(ValueError):
            hud.request_approval(2, "Again", approval_id="dup")
        hud.approve("dup")
        self.assertEqual(len(store.decisions()), 1)
        with self.assertRaises(ValueError):
            hud.request_approval(3, "Reuse", approval_id="dup")


class LoopbackServerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "receipts.jsonl"
        self.log = ReceiptLog(self.path)
        self.clock = Clock(3000.0)
        self.hud = OverlayHud(receipts=self.log, now=self.clock,
                              window_bounds=(0, 0, 320, 120))
        self.hud.set_status("listening")
        self.hud.set_step(1, "open menu")
        self.hud.set_highlight((10, 10, 40, 20), "Menu")

    def test_non_loopback_hosts_rejected_before_binding(self):
        for host in ("0.0.0.0", "192.168.1.20", "example.com", "", "  "):
            with self.assertRaises(ValueError):
                OverlayServer(self.hud, host=host)
        self.assertEqual(OverlayServer(self.hud, host="localhost").host, "127.0.0.1")
        self.assertEqual(OverlayServer(self.hud, host="127.0.0.1").host, "127.0.0.1")
        self.assertEqual(OverlayServer(self.hud, host="::1").host, "::1")
        with self.assertRaises(ValueError):
            OverlayServer(self.hud, port=70000)

    def test_loopback_server_serves_html_state_and_decision(self):
        server = OverlayServer(self.hud, host="127.0.0.1", port=0)
        self.addCleanup(server.stop)
        server.start()
        self.assertTrue(server.running)
        self.assertEqual(server.host, "127.0.0.1")
        self.assertGreater(server.port, 0)
        self.assertEqual(server._httpd.server_address[0], "127.0.0.1")

        with urllib.request.urlopen(server.url, timeout=5) as response:
            self.assertEqual(response.status, 200)
            html = response.read().decode("utf-8")
        self.assertIn("Savvy HUD", html)
        self.assertIn('role="dialog"', html)
        self.assertIn("Step 1: open menu", html)

        with urllib.request.urlopen(urljoin(server.url, "state"), timeout=5) as response:
            state = json.loads(response.read().decode("utf-8"))
        self.assertEqual(state["session_status"], "listening")
        self.assertEqual(state["highlight"]["label"], "Menu")
        self.assertTrue(state["overlay_window"]["excluded_from_capture"])

        self.hud.request_approval(1, "Approve menu?", approval_id="ap-http")
        request = urllib.request.Request(
            urljoin(server.url, "decision"),
            data=json.dumps({
                "approval_id": "ap-http", "decision": "approve", "source": "human"
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
        self.assertTrue(body["ok"])
        self.assertTrue(body["decision"]["granted"])
        self.assertEqual(body["decision"]["timestamp"], 3000.0)
        self.assertIsNone(body["state"]["approval"])
        self.assertEqual(self.hud.pending_approvals(), ())
        records = [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(records[-1]["kind"], OVERLAY_RECEIPT_KIND)
        self.assertEqual(records[-1]["payload"]["approval_id"], "ap-http")

    def test_bad_http_payloads_fail_closed(self):
        server = OverlayServer(self.hud, port=0)
        self.addCleanup(server.stop)
        server.start()
        base = server.url

        def post(body: bytes, path: str = "decision"):
            request = urllib.request.Request(
                urljoin(base, path), data=body,
                headers={"Content-Type": "application/json"}, method="POST")
            return urllib.request.urlopen(request, timeout=5)

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            post(b"not json")
        self.assertEqual(ctx.exception.code, 400)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            post(json.dumps({"decision": "approve"}).encode())
        self.assertEqual(ctx.exception.code, 400)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            post(json.dumps({"approval_id": "missing", "decision": "approve"}).encode())
        self.assertEqual(ctx.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            post(json.dumps({"approval_id": "x", "decision": "maybe"}).encode())
        self.assertEqual(ctx.exception.code, 400)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            post(b"{}", path="elsewhere")
        self.assertEqual(ctx.exception.code, 404)

    def test_render_html_rejects_non_dict(self):
        with self.assertRaises(TypeError):
            render_overlay_html(["not", "a", "dict"])


class VerdictAndTimedConfirmTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "receipts.jsonl"
        self.log = ReceiptLog(self.path)
        self.clock = Clock(1000.0)
        self.hud = OverlayHud(receipts=self.log, now=self.clock)

    def test_verdict_renders_on_hud(self):
        self.hud.set_verdict("deny", "rm -rf /tmp/x")
        state = self.hud.state_dict()
        self.assertEqual(state["verdict"]["verdict"], "DENY")
        self.assertEqual(state["verdict"]["action"], "rm -rf /tmp/x")
        page = self.hud.render_html()
        self.assertIn('id="policy-verdict"', page)
        self.assertIn("DENY: rm -rf /tmp/x", page)
        with self.assertRaises(ValueError):
            self.hud.set_verdict("maybe")

    def test_timed_approval_sets_expiry_and_renders_it(self):
        pending = self.hud.request_approval(
            2, "Send the message?", approval_id="ap-t", timeout_s=15,
            verdict="REQUIRE_APPROVAL")
        self.assertEqual(pending.expires_at, 1015.0)
        self.assertEqual(pending.verdict, "REQUIRE_APPROVAL")
        state = self.hud.state_dict()
        self.assertEqual(state["approval"]["expires_at"], 1015.0)
        self.assertEqual(state["verdict"]["verdict"], "REQUIRE_APPROVAL")
        self.assertIn("expires at 1015", self.hud.render_html())

    def test_timeout_validation(self):
        for bad in (0, -1, 601, "15"):
            with self.assertRaises(ValueError):
                self.hud.request_approval(1, "x", timeout_s=bad)

    def test_approve_after_expiry_is_denied_and_receipted(self):
        self.hud.request_approval(2, "Delete file?", approval_id="ap-exp", timeout_s=10)
        self.clock.t = 1010.0
        decision = self.hud.approve("ap-exp")
        self.assertFalse(decision.granted)
        self.assertEqual(decision.decision, "deny")
        self.assertEqual(decision.source, "timeout")
        self.assertEqual(decision.reason, "approval window expired")
        records = [json.loads(l) for l in self.path.read_text(encoding="utf-8").splitlines() if l.strip()]
        last = records[-1]
        self.assertEqual(last["kind"], OVERLAY_RECEIPT_KIND)
        self.assertFalse(last["payload"]["granted"])
        self.assertEqual(last["payload"]["source"], "timeout")

    def test_approve_within_window_is_granted(self):
        self.hud.request_approval(2, "Send?", approval_id="ap-ok", timeout_s=10)
        self.clock.t = 1009.9
        decision = self.hud.approve("ap-ok")
        self.assertTrue(decision.granted)
        self.assertEqual(decision.source, "human")

    def test_expire_pending_denies_only_expired(self):
        self.hud.request_approval(1, "A", approval_id="ap-a", timeout_s=5)
        self.clock.t = 1004.0
        self.hud.request_approval(2, "B", approval_id="ap-b", timeout_s=60)
        self.clock.t = 1010.0
        expired = self.hud.expire_pending()
        self.assertEqual([d.approval_id for d in expired], ["ap-a"])
        self.assertEqual(self.hud.state_dict()["pending_count"], 1)
        self.assertEqual(self.hud.current_approval().approval_id, "ap-b")


class WaitForDecisionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "receipts.jsonl"
        self.log = ReceiptLog(self.path)
        self.clock = Clock(1000.0)

    def _records(self):
        return [json.loads(l) for l in self.path.read_text(encoding="utf-8").splitlines()
                if l.strip()]

    def _sleep(self, on_tick=None):
        def sleep(seconds):
            self.clock.t += 1.0
            if on_tick is not None:
                on_tick()
        return sleep

    def test_wait_for_decision_returns_human_answer_and_receipt_hash(self):
        hud = OverlayHud(receipts=self.log, now=self.clock,
                         sleep=self._sleep(lambda: hud.current_approval() and
                                           hud.approve(hud.current_approval().approval_id)))
        hud.request_approval(1, "Delete the file?", approval_id="ap-w", timeout_s=10)
        decision = hud.wait_for_decision("ap-w", timeout_s=10, poll_s=0.02)
        self.assertTrue(decision.granted)
        self.assertEqual(decision.source, "human")
        self.assertEqual(decision.timestamp, 1001.0)
        self.assertTrue(decision.receipt_hash)
        record = self._records()[-1]
        self.assertEqual(record["kind"], OVERLAY_RECEIPT_KIND)
        self.assertEqual(record["hash"], decision.receipt_hash)
        self.assertEqual(hud.state_dict()["verdict"]["verdict"], "ALLOW")
        self.assertIsNone(hud.current_approval())

    def test_wait_for_decision_window_expires_fail_closed(self):
        hud = OverlayHud(receipts=self.log, now=self.clock, sleep=self._sleep())
        hud.request_approval(2, "Send the message?", approval_id="ap-to", timeout_s=5)
        decision = hud.wait_for_decision("ap-to", timeout_s=5, poll_s=0.02)
        self.assertFalse(decision.granted)
        self.assertEqual(decision.decision, "deny")
        self.assertEqual(decision.source, "timeout")
        self.assertEqual(decision.reason, "approval window expired")
        self.assertEqual(decision.timestamp, 1005.0)
        record = self._records()[-1]
        self.assertEqual(record["hash"], decision.receipt_hash)
        self.assertFalse(record["payload"]["granted"])
        self.assertEqual(record["payload"]["source"], "timeout")
        self.assertEqual(hud.state_dict()["verdict"]["verdict"], "DENY")
        self.assertIsNone(hud.current_approval())
        stored = hud.store.decisions()[-1]
        self.assertEqual(stored.source, "timeout")
        self.assertEqual(stored.reason, "approval window expired")
        self.assertFalse(stored.granted)
        peer = OverlayHud(store=hud.store, now=self.clock)
        self.assertFalse(peer.wait_for_decision("ap-to").granted)

    def test_reused_approval_id_cannot_return_an_earlier_grant(self):
        class ReuseStore(InMemoryApprovalStore):
            def put(self, pending):
                self._pending[pending.approval_id] = pending

        hud = OverlayHud(receipts=self.log, store=ReuseStore(now=self.clock),
                         now=self.clock, sleep=self._sleep())
        hud.request_approval(1, "First", approval_id="dup", timeout_s=10)
        self.assertTrue(hud.approve("dup").granted)
        hud.request_approval(2, "Second", approval_id="dup", timeout_s=5)
        decision = hud.wait_for_decision("dup", timeout_s=5, poll_s=0.02)
        self.assertFalse(decision.granted)
        self.assertEqual(decision.source, "timeout")
        self.assertEqual(decision.reason, "approval window expired")
        self.assertEqual(decision.step, 2)

    def test_wait_for_decision_keeps_human_grant_racing_the_timeout(self):
        answered = []

        class RacingClock:
            def __init__(self, t: float = 1000.0) -> None:
                self.t = t

            def __call__(self) -> float:
                self.t += 1.0
                if self.t >= 1005.0 and not answered:
                    answered.append(True)
                    hud.decide("race", "approve", source="human", timestamp=1004.5)
                return self.t

        hud = OverlayHud(receipts=self.log, now=RacingClock())
        hud.request_approval(1, "Send?", approval_id="race", timeout_s=5, now=1000.0)
        decision = hud.wait_for_decision("race", timeout_s=4, poll_s=0.001)
        self.assertTrue(decision.granted)
        self.assertEqual(decision.source, "human")
        self.assertEqual(decision.timestamp, 1004.5)
        self.assertEqual(hud.state_dict()["verdict"]["verdict"], "ALLOW")

    def test_resolving_old_prompt_keeps_newer_pending_verdict(self):
        hud = OverlayHud(receipts=self.log, now=self.clock)
        hud.request_approval(1, "A", approval_id="ap-a", timeout_s=5)
        self.clock.t = 1002.0
        hud.request_approval(2, "B", approval_id="ap-b", timeout_s=60)
        self.clock.t = 1006.0
        self.assertEqual([d.approval_id for d in hud.expire_pending()], ["ap-a"])
        verdict = hud.state_dict()["verdict"]
        self.assertEqual(verdict["verdict"], "REQUIRE_APPROVAL")
        self.assertEqual(verdict["action"], "B")
        self.assertTrue(hud.approve("ap-b").granted)
        verdict = hud.state_dict()["verdict"]
        self.assertEqual(verdict["verdict"], "ALLOW")
        self.assertEqual(verdict["action"], "B")

    def test_wait_for_decision_unknown_id_returns_none(self):
        hud = OverlayHud(now=self.clock)
        self.assertIsNone(hud.wait_for_decision("missing", timeout_s=1))
        self.assertEqual(hud.pending_approvals(), ())

    def test_live_hud_script_updates_verdict_and_expiry_on_poll(self):
        hud = OverlayHud(receipts=self.log, now=self.clock)
        hud.request_approval(1, "Send the message?", approval_id="ap-js", timeout_s=30)
        page = hud.render_html()
        self.assertIn("verdictEl.textContent = verdictText(next)", page)
        self.assertIn("detail.textContent = approvalDetail(next)", page)
        self.assertIn("REQUIRE_APPROVAL: Send the message?", page)
        self.assertIn("expires at 1030", page)
        hud.approve("ap-js")
        self.assertEqual(hud.state_dict()["verdict"]["verdict"], "ALLOW")
        hud.request_approval(2, "Send again?", approval_id="ap-js2", timeout_s=30)
        hud.deny("ap-js2")
        self.assertEqual(hud.state_dict()["verdict"]["verdict"], "DENY")


if __name__ == "__main__":
    unittest.main()
