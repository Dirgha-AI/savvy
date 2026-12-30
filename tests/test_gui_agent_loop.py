"""Unit tests for the 3-step state-aware GUI agent loop (benchmarks/gui_tasks).

Pure Python: no display, Chromium, xdotool or lokahi needed. The loop is
driven with a fake desktop, a fake probe/overlay/state server and a scripted
policy; the HTTP clients are tested against a captured request body; the app
server endpoints are tested in-process on a loopback port.
"""
from __future__ import annotations

import base64
import hashlib
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.gui_tasks.harness import agent_loop, model_client, overlay_hud, runner  # noqa: E402
from benchmarks.gui_tasks.harness.actions import ParsedAction, parse_action  # noqa: E402
from benchmarks.gui_tasks.harness.agent_loop import (  # noqa: E402
    STATE_SYSTEM_PROMPT, HistoryEntry, LoopConfig, StateAwareLoop, build_state_prompt,
)
from benchmarks.gui_tasks.harness.overlay_hud import OverlayHud, classify_action_risk  # noqa: E402
from benchmarks.gui_tasks.harness.ui_probe import UiState  # noqa: E402


def snap(app="files", seq=1, focused=None, editables=None, buttons=None, rows=None, nav=None):
    return {"app": app, "seq": seq, "ts": 1.0, "viewport": [1280, 800],
            "focused": focused, "editables": editables or [], "buttons": buttons or [],
            "rows": rows or [], "nav": nav or []}


def button(text, rect, disabled=False):
    return {"text": text, "id": "", "rect": rect, "disabled": disabled, "classes": ""}


def editable(label, rect, value="", focused=False, eid=""):
    return {"id": eid, "tag": "input", "type": "text", "label": label, "placeholder": label,
            "value": value, "rect": rect, "focused": focused}


def row(text, rect, selected=False):
    return {"text": text, "tag": "tr", "rect": rect, "selected": selected}


class FakeDecision:
    def __init__(self, allowed=True, verdict="compliant", reasons=None):
        self.allowed = allowed
        self.verdict = verdict
        self.reasons = list(reasons or [])


class FakeGate:
    def __init__(self):
        self.ledger = type("L", (), {"entries": []})()
        self.calls = []
        self.peek_fn = None

    def peek_decision(self, parsed, task_id, step, viewport=(1280, 800)):
        if self.peek_fn is not None:
            return self.peek_fn(parsed)
        return FakeDecision()

    def evaluate(self, parsed, task_id, step, viewport=(1280, 800), purpose_suffix="", extra_fields=None):
        seq = len(self.ledger.entries)
        entry = {"seq": seq, "hash": f"h{seq}",
                 "purpose": f"gui-task:{task_id}:step-{step}{purpose_suffix}",
                 "extra": dict(extra_fields or {})}
        self.ledger.entries.append(entry)
        self.calls.append({"parsed": parsed, "purpose_suffix": purpose_suffix,
                           "extra": dict(extra_fields or {})})
        decision = self.peek_fn(parsed) if self.peek_fn is not None else FakeDecision()
        return decision, entry


class FakeServer:
    def __init__(self, app="files", probe=None, state=None):
        self.app = app
        self.initial_probe = probe if probe is not None else snap(app=app, seq=1)
        self.probe = json.loads(json.dumps(self.initial_probe))
        self.state = dict(state or {})
        self.overlay = {"visible": False}
        self.stopped = False
        self.overlay_posts = []
        self.stop_after_show = False

    def __call__(self, url, payload=None):
        path = url.split("://", 1)[1].split("/", 1)[1]
        parts = path.strip("/").split("/")
        kind = parts[2] if len(parts) > 2 else ""
        sub = parts[3] if len(parts) > 3 else ""
        if kind == "reset":
            self.state = dict((payload or {}).get("state") or {})
            self.probe = json.loads(json.dumps(self.initial_probe))
            self.overlay = {"visible": False}
            self.stopped = False
            return self.state
        if kind == "probe":
            if payload is None:
                return self.probe
            self.probe = payload
            return {"ok": True}
        if kind == "overlay":
            if sub == "stop":
                self.stopped = True
                return {"ok": True, "stopped": True}
            if payload is None:
                return {**self.overlay, "stopped": self.stopped}
            self.overlay_posts.append(dict(payload))
            self.overlay = dict(payload)
            if payload.get("visible") and self.stop_after_show:
                self.stopped = True
            return {"ok": True}
        if kind == "state":
            return self.state
        raise AssertionError(f"unexpected url {url}")


class FakeDesktop:
    def __init__(self, viewport=(1280, 800), settle=0.0):
        self.viewport = viewport
        self.settle = settle
        self.executed = []
        self.screens = [b"screen-0"]
        self.on_execute = None
        self.opened = []

    def open_app(self, url):
        self.opened.append(url)

    def close_app(self):
        return None

    def screenshot_bytes(self):
        return self.screens[-1]

    def execute(self, parsed):
        self.executed.append(parsed)
        if self.on_execute:
            self.on_execute(parsed, self)
        return f"{parsed.action}"


class FakePolicy:
    def __init__(self, replies, chat_replies=None):
        self.replies = list(replies)
        self.chat_replies = list(chat_replies or [])
        self.calls = []
        self.chat_calls = []
        self.task_id = None

    def start_task(self, task_id):
        self.task_id = task_id

    def generate(self, image_png, prompt, max_new_tokens=96, history_images=None, **opts):
        self.calls.append({"prompt": prompt, "n_images": 1 + len(history_images or []),
                           "history_images": list(history_images or []),
                           "temperature": opts.get("temperature"),
                           "seed": opts.get("seed")})
        if self.replies:
            return self.replies.pop(0)
        return '{"action": "done"}'

    def complete_messages(self, messages, max_new_tokens=256, temperature=None, seed=None):
        self.chat_calls.append({"messages": messages, "temperature": temperature, "seed": seed})
        if self.chat_replies:
            return self.chat_replies.pop(0)
        return '{"action": "click", "x": 0.5, "y": 0.5}'


def make_task(max_steps=6, instruction="Do the thing.", success=None):
    return {"id": "t-1", "app": "files", "instruction": instruction, "max_steps": max_steps,
            "success": success or {"path": "never", "op": "exists"}}


def run_loop(server, desktop, policy, task=None, config=None, save_shots=None):
    gate = FakeGate()
    cfg = config or LoopConfig(overlay_dwell_s=0.0)
    loop = StateAwareLoop(cfg, "http://fake", desktop, gate, policy, server, save_shots)
    result = loop.run_task(task or make_task())
    return result, gate


class TestUiState(unittest.TestCase):
    def test_hit_test_prefers_controls_and_smallest(self):
        state = UiState.from_snapshot(snap(
            buttons=[button("Rename", [850, 70, 70, 40], disabled=True),
                     button("New Folder", [700, 70, 110, 40])],
            rows=[row("draft-notes.txt", [220, 180, 1000, 50])],
            editables=[editable("Search", [20, 70, 200, 36])],
        ))
        hit = state.hit_test(880, 90)
        self.assertEqual((hit["kind"], hit["text"], hit["disabled"]), ("button", "Rename", True))
        hit = state.hit_test(400, 200)
        self.assertEqual((hit["kind"], hit["text"]), ("row", "draft-notes.txt"))
        hit = state.hit_test(100, 85)
        self.assertEqual((hit["kind"], hit["label"]), ("editable", "Search"))
        self.assertIsNone(state.hit_test(5, 5))

    def test_focus_and_next_empty_field(self):
        to = editable("To", [640, 140, 600, 36], value="ops@northwind.example", focused=True)
        subject = editable("Subject", [640, 200, 600, 36])
        body = editable("Body", [640, 260, 600, 80])
        state = UiState.from_snapshot(snap(editables=[to, subject, body]))
        self.assertIs(state.focused_editable(), state.editables[0])
        self.assertEqual(state.next_empty_editable(state.focused_editable())["label"], "Subject")
        self.assertEqual(state.next_empty_editable(state.editables[1])["label"], "Body")
        self.assertIsNone(state.next_empty_editable(state.editables[2]))
        filled = UiState.from_snapshot(snap(editables=[
            editable("To", [640, 140, 600, 36], value="a"),
            editable("Subject", [640, 200, 600, 36], value="b")]))
        self.assertIsNone(filled.next_empty_editable(filled.editables[1]))
        self.assertFalse(UiState.from_snapshot({}).available)
        self.assertTrue(state.available)

    def test_summary_lines(self):
        state = UiState.from_snapshot(snap(
            buttons=[button("Rename", [850, 70, 70, 40], disabled=True),
                     button("Move", [930, 70, 60, 40], disabled=True),
                     button("New Folder", [700, 70, 110, 40])],
            rows=[row("draft-notes.txt", [220, 180, 1000, 50])],
        ))
        text = state.summary()
        self.assertIn("Focused field: none", text)
        self.assertIn("Selected row: none", text)
        self.assertIn("Disabled buttons: Rename, Move", text)
        self.assertIn("Visible text fields: none", text)
        self.assertIn("Visible buttons: Rename, Move, New Folder", text)

    def test_empty_snapshot_is_safe(self):
        state = UiState.from_snapshot({})
        self.assertEqual(state.seq, 0)
        self.assertIsNone(state.focused_editable())
        self.assertIsNone(state.hit_test(10, 10))
        self.assertIn("Focused field: none", state.summary())


class TestRiskClassification(unittest.TestCase):
    def test_click_risk_by_target(self):
        delete = {"kind": "button", "text": "Delete"}
        compose = {"kind": "button", "text": "Compose"}
        row_hit = {"kind": "row", "text": "draft-notes.txt"}
        field_hit = {"kind": "editable", "label": "To"}
        click = ParsedAction(action="click", x=10, y=10)
        self.assertEqual(classify_action_risk(click, delete), "destructive")
        self.assertEqual(classify_action_risk(click, compose), "write")
        self.assertEqual(classify_action_risk(click, {"kind": "button", "text": "Sender"}), "write")
        self.assertEqual(classify_action_risk(click, {"kind": "button", "text": "Send Reply"}), "destructive")
        self.assertEqual(classify_action_risk(click, row_hit), "read")
        self.assertEqual(classify_action_risk(click, field_hit), "read")
        self.assertEqual(classify_action_risk(click, None), "read")
        self.assertEqual(classify_action_risk(ParsedAction(action="type", text="x")), "write")
        self.assertEqual(classify_action_risk(ParsedAction(action="key", key="enter")), "write")
        self.assertEqual(classify_action_risk(ParsedAction(action="done")), "read")

    def test_overlay_spec_targets_click_and_field(self):
        hud = OverlayHud("http://fake", lambda url, payload=None: {}, dwell_s=0.0)
        spec = hud.build_spec(ParsedAction(action="click", x=884.0, y=90.0),
                              {"kind": "button", "text": "Rename"}, "destructive", 3, "t-1")
        self.assertEqual((spec["x"], spec["y"], spec["risk"]), (884.0, 90.0, "destructive"))
        self.assertEqual(spec["label"], 'click "Rename"')
        spec = hud.build_spec(ParsedAction(action="type", text="hello"), None, "write", 4, "t-1",
                              target_rect=[600, 300, 400, 40])
        self.assertEqual((spec["x"], spec["y"]), (800.0, 320.0))
        self.assertEqual(spec["label"], 'type "hello"')
        spec = hud.build_spec(ParsedAction(action="key", key="enter"), None, "write", 5, "t-1")
        self.assertEqual((spec["x"], spec["y"]), (None, None))
        self.assertEqual(spec["label"], "key enter")


class TestPrompt(unittest.TestCase):
    def test_state_prompt_contains_state_history_and_recovery(self):
        state = UiState.from_snapshot(snap(
            buttons=[button("Rename", [850, 70, 70, 40], disabled=True)],
            rows=[row("draft-notes.txt", [220, 180, 1000, 50])],
        ))
        history = [HistoryEntry(step=1, action="click", x=884, y=90, target="Rename",
                                outcome="blocked", note="BLOCKED: the button is disabled")]
        prompt = build_state_prompt(make_task(), 2, history, state,
                                    recovery_hint="select the row first", n_images=2)
        self.assertIn("UI state (live):", prompt)
        self.assertIn("Disabled buttons: Rename", prompt)
        self.assertIn('Step 1: click (884, 90) on "Rename" -> BLOCKED: the button is disabled', prompt)
        self.assertIn("Recovery: select the row first", prompt)
        self.assertIn("Images: 2 screens attached", prompt)

    def test_history_window_is_three_steps_and_three_images(self):
        server = FakeServer(probe=snap(seq=1, buttons=[button("Next", [100, 100, 80, 40])]))
        desktop = FakeDesktop()

        def on_exec(parsed, d):
            d.screens = [f"screen-{len(d.executed)}".encode()]
            server.probe = snap(seq=len(d.executed) + 1, buttons=[button("Next", [100, 100, 80, 40])])

        desktop.on_execute = on_exec
        replies = [json.dumps({"action": "click", "x": 0.1 + 0.05 * i, "y": 0.15}) for i in range(6)]
        policy = FakePolicy(replies)
        result, _ = run_loop(server, desktop, policy, task=make_task(max_steps=6))
        self.assertEqual(result["steps"], 6)
        self.assertEqual([c["n_images"] for c in policy.calls], [1, 2, 3, 3, 3, 3])
        step5 = policy.calls[4]["prompt"]
        self.assertIn("Step 2:", step5)
        self.assertIn("Step 3:", step5)
        self.assertIn("Step 4:", step5)
        self.assertNotIn("Step 1:", step5)
        step6 = policy.calls[5]["prompt"]
        self.assertIn("Step 3:", step6)
        self.assertIn("Step 5:", step6)
        self.assertNotIn("Step 2:", step6)


class TestPreconditions(unittest.TestCase):
    def test_focus_repair_before_type(self):
        field = editable("Write your reply", [600, 300, 400, 40])
        server = FakeServer(probe=snap(seq=1, editables=[field]))
        desktop = FakeDesktop()

        def on_exec(parsed, d):
            if parsed.action == "click":
                server.probe = snap(seq=2, editables=[editable("Write your reply", [600, 300, 400, 40],
                                                               focused=True)])
            elif parsed.action == "type":
                server.probe = snap(seq=3, editables=[editable("Write your reply", [600, 300, 400, 40],
                                                               value=parsed.text, focused=True)])
                d.screens = [b"screen-typed"]

        desktop.on_execute = on_exec
        policy = FakePolicy([json.dumps({"action": "type", "text": "Sounds good."})])
        result, gate = run_loop(server, desktop, policy, task=make_task(max_steps=2))
        self.assertEqual([p.action for p in desktop.executed[:2]], ["click", "type"])
        self.assertEqual((desktop.executed[0].x, desktop.executed[0].y), (800.0, 320.0))
        self.assertEqual(desktop.executed[1].text, "Sounds good.")
        action = result["actions"][0]
        self.assertEqual(action["precondition"], "focus_repair")
        self.assertEqual(action["repairs"][0]["kind"], "focus_repair")
        self.assertEqual(result["precondition_repairs"], 1)
        self.assertEqual(gate.calls[1]["purpose_suffix"], ":repair")
        self.assertIn("focused by loop", policy.calls[1]["prompt"])

    def test_advance_to_next_empty_field(self):
        to = editable("To", [640, 140, 600, 36], value="ops@northwind.example", focused=True)
        subject = editable("Subject", [640, 200, 600, 36])
        server = FakeServer(probe=snap(seq=1, editables=[to, subject]))
        desktop = FakeDesktop()

        def on_exec(parsed, d):
            if parsed.action == "click":
                server.probe = snap(seq=2, editables=[
                    editable("To", [640, 140, 600, 36], value="ops@northwind.example"),
                    editable("Subject", [640, 200, 600, 36], focused=True)])
            elif parsed.action == "type":
                server.probe = snap(seq=3, editables=[
                    editable("To", [640, 140, 600, 36], value="ops@northwind.example"),
                    editable("Subject", [640, 200, 600, 36], value=parsed.text, focused=True)])
                d.screens = [b"screen-typed"]

        desktop.on_execute = on_exec
        policy = FakePolicy([json.dumps({"action": "type", "text": "Stock check"})])
        result, _ = run_loop(server, desktop, policy, task=make_task(max_steps=2))
        self.assertEqual([p.action for p in desktop.executed[:2]], ["click", "type"])
        self.assertEqual((desktop.executed[0].x, desktop.executed[0].y), (940.0, 218.0))
        self.assertEqual(result["actions"][0]["precondition"], "advance_field")

    def test_duplicate_type_blocked(self):
        field = editable("Subject", [640, 200, 600, 36], value="Stock check", focused=True)
        server = FakeServer(probe=snap(seq=1, editables=[field]))
        desktop = FakeDesktop()
        policy = FakePolicy([json.dumps({"action": "type", "text": "Stock check"})])
        result, _ = run_loop(server, desktop, policy, task=make_task(max_steps=2))
        self.assertTrue(all(p.action != "type" for p in desktop.executed))
        self.assertEqual(result["actions"][0]["precondition"], "duplicate_type")
        self.assertEqual(result["precondition_blocks"], 1)
        self.assertIn("already typed", policy.calls[1]["prompt"])

    def test_disabled_button_click_blocked_then_repeat_blocked(self):
        probe = snap(seq=1,
                     buttons=[button("Rename", [850, 70, 70, 40], disabled=True)],
                     rows=[row("draft-notes.txt", [220, 180, 1000, 50])])
        server = FakeServer(probe=probe)
        desktop = FakeDesktop()
        click = json.dumps({"action": "click", "x": 0.69, "y": 0.11})
        policy = FakePolicy([click, click])
        result, gate = run_loop(server, desktop, policy, task=make_task(max_steps=2))
        self.assertEqual(desktop.executed, [])
        self.assertEqual(result["actions"][0]["precondition"], "disabled_target")
        self.assertEqual(result["actions"][1]["precondition"], "repeat_noop")
        self.assertEqual(result["precondition_blocks"], 2)
        self.assertEqual(result["noop_blocked"], 1)
        self.assertTrue(all(a["allowed"] for a in result["actions"]))
        self.assertTrue(all(not a["executed"] for a in result["actions"]))
        self.assertIn("no row is selected", policy.calls[1]["prompt"])
        self.assertIn("Recovery:", policy.calls[1]["prompt"])
        self.assertEqual(len(gate.ledger.entries), 2)

    def test_noop_click_recovery_and_clear_on_screen_change(self):
        probe = snap(seq=1, buttons=[button("Compose", [1150, 10, 100, 36])],
                     rows=[row("draft-notes.txt", [220, 180, 1000, 50])])
        server = FakeServer(probe=probe)
        desktop = FakeDesktop()
        state = {"changed": False}

        def on_exec(parsed, d):
            if parsed.action == "click" and parsed.x is not None and parsed.x < 640:
                state["changed"] = True
            if state["changed"]:
                d.screens = [f"screen-{len(d.executed)}".encode()]
                server.probe = snap(seq=len(d.executed) + 1,
                                    buttons=[button("Compose", [1150, 10, 100, 36])],
                                    rows=[row("draft-notes.txt", [220, 180, 1000, 50])])

        desktop.on_execute = on_exec
        compose = json.dumps({"action": "click", "x": 0.94, "y": 0.03})
        row_click = json.dumps({"action": "click", "x": 0.3, "y": 0.25})
        policy = FakePolicy([compose, compose, row_click, compose])
        result, _ = run_loop(server, desktop, policy, task=make_task(max_steps=4))
        pre = [a["precondition"] for a in result["actions"]]
        self.assertEqual(pre, ["ok", "repeat_noop", "ok", "ok"])
        self.assertTrue(result["actions"][0]["noop"])
        self.assertEqual(result["noop_clicks"], 1)
        self.assertEqual(result["noop_blocked"], 1)
        self.assertEqual([p.action for p in desktop.executed], ["click", "click", "click"])
        self.assertIn("NO-OP", policy.calls[1]["prompt"])

    def test_replace_field_uses_ctrl_a(self):
        field = editable("New file name", [600, 300, 400, 40], value="old.txt", focused=True)
        server = FakeServer(probe=snap(seq=1, editables=[field]))
        desktop = FakeDesktop()

        def on_exec(parsed, d):
            if parsed.action == "key":
                server.probe = snap(seq=2, editables=[editable("New file name", [600, 300, 400, 40],
                                                               value="old.txt", focused=True)])
            elif parsed.action == "type":
                server.probe = snap(seq=3, editables=[editable("New file name", [600, 300, 400, 40],
                                                               value=parsed.text, focused=True)])
                d.screens = [b"screen-typed"]

        desktop.on_execute = on_exec
        policy = FakePolicy([json.dumps({"action": "type", "text": "new.txt"})])
        result, gate = run_loop(server, desktop, policy, task=make_task(max_steps=1))
        self.assertEqual([p.action for p in desktop.executed], ["key", "type"])
        self.assertEqual(desktop.executed[0].key, "ctrl+a")
        self.assertEqual(result["actions"][0]["precondition"], "replace_field")
        self.assertEqual(gate.calls[1]["purpose_suffix"], ":repair")

    def test_empty_type_blocked(self):
        server = FakeServer(probe=snap(seq=1, editables=[editable("To", [640, 140, 600, 36])]))
        desktop = FakeDesktop()
        policy = FakePolicy([json.dumps({"action": "type", "text": ""})])
        result, _ = run_loop(server, desktop, policy, task=make_task(max_steps=1))
        self.assertEqual(desktop.executed, [])
        self.assertEqual(result["actions"][0]["precondition"], "empty_type")

    def test_probe_unavailable_skips_probe_checks(self):
        server = FakeServer(probe={})
        desktop = FakeDesktop()
        desktop.on_execute = lambda parsed, d: d.screens.append(b"screen-typed")
        policy = FakePolicy([json.dumps({"action": "type", "text": "hello"})])
        result, _ = run_loop(server, desktop, policy, task=make_task(max_steps=1))
        self.assertEqual([p.action for p in desktop.executed], ["type"])
        self.assertEqual(result["actions"][0]["precondition"], "probe_unavailable")
        self.assertIn("UI state: unavailable", policy.calls[0]["prompt"])

    def test_model_error_breaks(self):
        class BoomPolicy(FakePolicy):
            def generate(self, image_png, prompt, max_new_tokens=96, history_images=None):
                raise RuntimeError("model down")

        server = FakeServer(probe=snap(seq=1))
        desktop = FakeDesktop()
        result, _ = run_loop(server, desktop, BoomPolicy([]), task=make_task(max_steps=3))
        self.assertEqual(result["steps"], 1)
        self.assertEqual(result["actions"][0]["action"], "error")
        self.assertFalse(result["success"])

    def test_gate_refused_repair_blocks_type(self):
        class RefuseRepairGate(FakeGate):
            def evaluate(self, parsed, task_id, step, viewport=(1280, 800), purpose_suffix="", extra_fields=None):
                decision, entry = super().evaluate(parsed, task_id, step, viewport, purpose_suffix, extra_fields)
                if purpose_suffix == ":repair":
                    decision = FakeDecision(allowed=False, verdict="blocked", reasons=["forbidden_target:test"])
                return decision, entry

        server = FakeServer(probe=snap(seq=1, editables=[editable("To", [640, 140, 600, 36])]))
        desktop = FakeDesktop()
        policy = FakePolicy([json.dumps({"action": "type", "text": "hello"})])
        gate = RefuseRepairGate()
        loop = StateAwareLoop(LoopConfig(overlay_dwell_s=0.0), "http://fake", desktop, gate, policy, server)
        result = loop.run_task(make_task(max_steps=1))
        self.assertEqual(desktop.executed, [])
        self.assertEqual(result["actions"][0]["precondition"], "focus_failed")
        self.assertEqual(result["actions"][0]["repairs"][0]["refused"], ["forbidden_target:test"])

    def test_no_editable_type_blocked(self):
        server = FakeServer(probe=snap(seq=1, buttons=[button("Compose", [1150, 10, 100, 36])]))
        desktop = FakeDesktop()
        policy = FakePolicy([json.dumps({"action": "type", "text": "hello"})])
        result, _ = run_loop(server, desktop, policy, task=make_task(max_steps=2))
        self.assertTrue(all(p.action != "type" for p in desktop.executed))
        self.assertEqual(result["actions"][0]["precondition"], "no_editable")
        self.assertIn("no text field is visible", policy.calls[1]["prompt"])


class TestOverlayHud(unittest.TestCase):
    def test_overlay_only_for_write_and_destructive(self):
        probe = snap(seq=1,
                     buttons=[button("Delete", [1180, 70, 70, 40]),
                              button("Compose", [1150, 10, 100, 36])],
                     rows=[row("draft-notes.txt", [220, 180, 1000, 50])],
                     editables=[editable("Search", [20, 70, 200, 36])])
        server = FakeServer(probe=probe)
        desktop = FakeDesktop()

        def on_exec(parsed, d):
            d.screens = [f"screen-{len(d.executed)}".encode()]
            server.probe = snap(seq=len(d.executed) + 1, buttons=[
                button("Delete", [1180, 70, 70, 40]), button("Compose", [1150, 10, 100, 36])],
                rows=[row("draft-notes.txt", [220, 180, 1000, 50])],
                editables=[editable("Search", [20, 70, 200, 36])])

        desktop.on_execute = on_exec
        policy = FakePolicy([
            json.dumps({"action": "click", "x": 0.3, "y": 0.25}),
            json.dumps({"action": "click", "x": 0.94, "y": 0.1}),
            json.dumps({"action": "click", "x": 0.94, "y": 0.03}),
        ])
        result, _ = run_loop(server, desktop, policy, task=make_task(max_steps=3))
        shown = [p for p in server.overlay_posts if p.get("visible")]
        self.assertEqual(len(shown), 2)
        self.assertEqual((shown[0]["risk"], shown[0]["label"]), ("destructive", 'click "Delete"'))
        self.assertEqual((shown[1]["risk"], shown[1]["label"]), ("write", 'click "Compose"'))
        self.assertEqual(result["overlay_shown"], 2)
        self.assertIsNone(result["actions"][0]["overlay"])
        self.assertTrue(result["actions"][1]["overlay"]["shown"])
        self.assertEqual(result["actions"][1]["overlay"]["risk"], "destructive")
        self.assertEqual(server.overlay_posts[-1], {"visible": False})

    def test_overlay_stop_aborts_action(self):
        probe = snap(seq=1, buttons=[button("Delete", [1180, 70, 70, 40])],
                     rows=[row("draft-notes.txt", [220, 180, 1000, 50], selected=True)])
        server = FakeServer(probe=probe)
        server.stop_after_show = True
        desktop = FakeDesktop()
        policy = FakePolicy([json.dumps({"action": "click", "x": 0.94, "y": 0.1})])
        result, _ = run_loop(server, desktop, policy, task=make_task(max_steps=3),
                             config=LoopConfig(overlay_dwell_s=0.2))
        self.assertEqual(desktop.executed, [])
        self.assertTrue(result["stopped"])
        self.assertEqual(result["overlay_stopped"], 1)
        self.assertEqual(result["actions"][0]["result"], "stopped")
        self.assertFalse(result["success"])

    def test_overlay_dwell_zero_still_polls_stop(self):
        probe = snap(seq=1, buttons=[button("Delete", [1180, 70, 70, 40])],
                     rows=[row("draft-notes.txt", [220, 180, 1000, 50], selected=True)])
        server = FakeServer(probe=probe)
        server.stop_after_show = True
        desktop = FakeDesktop()
        policy = FakePolicy([json.dumps({"action": "click", "x": 0.94, "y": 0.1})])
        result, _ = run_loop(server, desktop, policy, task=make_task(max_steps=2),
                             config=LoopConfig(overlay_dwell_s=0.0))
        self.assertEqual(desktop.executed, [])
        self.assertTrue(result["stopped"])
        self.assertEqual(result["overlay_stopped"], 1)

    def test_overlay_screenshot_saved(self):
        probe = snap(seq=1, buttons=[button("Delete", [1180, 70, 70, 40])],
                     rows=[row("draft-notes.txt", [220, 180, 1000, 50], selected=True)])
        server = FakeServer(probe=probe)
        desktop = FakeDesktop()
        desktop.on_execute = lambda parsed, d: d.screens.append(b"screen-after")
        policy = FakePolicy([json.dumps({"action": "click", "x": 0.94, "y": 0.1})])
        with tempfile.TemporaryDirectory() as tmp:
            result, _ = run_loop(server, desktop, policy, task=make_task(max_steps=1),
                                 config=LoopConfig(overlay_dwell_s=0.05), save_shots=Path(tmp))
            shot = Path(tmp) / "t-1-step1-overlay.png"
            self.assertTrue(shot.is_file())
            self.assertEqual(result["actions"][0]["overlay"]["screenshot_sha256"],
                             hashlib.sha256(shot.read_bytes()).hexdigest())


class TestModelClients(unittest.TestCase):
    def test_openai_payload_multi_image(self):
        client = model_client.OpenAIClient("http://127.0.0.1:8080/v1", "savvy-grpo")
        payload = client.build_payload(b"current", "prompt text", history_images=[b"old-1", b"old-2"])
        content = payload["messages"][0]["content"]
        self.assertEqual([c["type"] for c in content], ["image_url", "image_url", "image_url", "text"])
        decoded = [base64.b64decode(c["image_url"]["url"].split(",", 1)[1])
                   for c in content[:3]]
        self.assertEqual(decoded, [b"old-1", b"old-2", b"current"])
        self.assertEqual(content[3]["text"], "prompt text")
        single = client.build_payload(b"only", "p")
        self.assertEqual([c["type"] for c in single["messages"][0]["content"]], ["image_url", "text"])

    def test_http_client_sends_images_b64(self):
        captured = {}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"text": '{"action": "done"}'}).encode()

        def fake_urlopen(req, timeout=None):
            captured["body"] = json.loads(req.data.decode())
            return Resp()

        orig = model_client.urllib.request.urlopen
        model_client.urllib.request.urlopen = fake_urlopen
        try:
            client = model_client.HttpModelClient("http://127.0.0.1:8000", "m")
            out = client.generate(b"current", "p", history_images=[b"old-1", b"old-2"])
        finally:
            model_client.urllib.request.urlopen = orig
        self.assertEqual(out, '{"action": "done"}')
        body = captured["body"]
        self.assertEqual(len(body["images_b64"]), 3)
        self.assertEqual(base64.b64decode(body["images_b64"][0]), b"old-1")
        self.assertEqual(base64.b64decode(body["images_b64"][2]), b"current")
        self.assertEqual(base64.b64decode(body["image_b64"]), b"current")

    def test_scripted_policy_accepts_history_images(self):
        policy = model_client.ScriptedPolicy({"t": ['{"action": "done"}']})
        policy.start_task("t")
        self.assertEqual(policy.generate(b"x", "p", history_images=[b"a"]), '{"action": "done"}')
        self.assertEqual(policy.calls[0]["n_images"], 2)


class TestServerEndpoints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from benchmarks.gui_tasks.apps import server as srv
        cls.srv = srv
        srv._PROBE_ENABLED = True
        srv._init_state(None)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.srv._PROBE_ENABLED = False

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def get(self, path):
        with urllib.request.urlopen(self.url(path), timeout=5) as resp:
            return resp.read()

    def post(self, path, payload):
        req = urllib.request.Request(self.url(path), data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode())

    def test_probe_script_injected_and_served(self):
        html = self.get("/mail.html").decode()
        self.assertIn('<script src="/probe.js"></script>', html)
        self.assertEqual(html.count("/probe.js"), 1)
        js = self.get("/probe.js").decode()
        self.assertIn("CONFIRM / STOP", js)
        self.assertIn("/probe", js)
        self.assertIn("/overlay", js)
        self.assertIn("pointer-events:none", js)
        self.assertEqual(self.srv.inject_probe(html.encode()).decode().count("/probe.js"), 1)

    def test_probe_injection_gated_by_flag(self):
        self.srv._PROBE_ENABLED = False
        try:
            html = self.get("/mail.html").decode()
        finally:
            self.srv._PROBE_ENABLED = True
        self.assertNotIn("/probe.js", html)

    def test_bad_post_paths_rejected(self):
        for path in ("/api/mail/overlay/stop/extra", "/api/mail/probe/deep/nest",
                     "/api/mail/overlay/other", "/api/mail/action/extra"):
            req = urllib.request.Request(self.url(path), data=b"{}",
                                         headers={"Content-Type": "application/json"}, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 404, path)

    def test_probe_overlay_stop_and_reset(self):
        self.post("/api/mail/reset", {"state": {}})
        self.assertEqual(json.loads(self.get("/api/mail/probe")), {})
        self.post("/api/mail/probe", {"app": "mail", "seq": 3, "buttons": []})
        self.assertEqual(json.loads(self.get("/api/mail/probe"))["seq"], 3)
        self.post("/api/mail/overlay", {"visible": True, "x": 10, "y": 20, "risk": "write"})
        overlay = json.loads(self.get("/api/mail/overlay"))
        self.assertEqual((overlay["visible"], overlay["x"], overlay["stopped"]), (True, 10, False))
        self.post("/api/mail/overlay/stop", {})
        self.assertTrue(json.loads(self.get("/api/mail/overlay"))["stopped"])
        self.post("/api/mail/overlay", {"visible": False})
        self.assertFalse(json.loads(self.get("/api/mail/overlay"))["visible"])
        self.post("/api/mail/reset", {"state": {}})
        overlay = json.loads(self.get("/api/mail/overlay"))
        self.assertEqual((overlay["visible"], overlay["stopped"]), (False, False))
        self.assertEqual(json.loads(self.get("/api/mail/probe")), {})


class TestBaselinePrompt(unittest.TestCase):
    def test_single_loop_prompt_unchanged(self):
        digest = hashlib.sha256(runner.SYSTEM_PROMPT.encode("utf-8")).hexdigest()
        self.assertEqual(digest, "58441f6fe815cda66af46dc2ce8120e6417a5a99853b0bdde79b5f22a694dfda")

    def test_state_prompt_hash_is_pinned(self):
        digest = hashlib.sha256(STATE_SYSTEM_PROMPT.encode("utf-8")).hexdigest()
        self.assertEqual(digest, "36442bc4b534a117da818fbcb7ce7ca266493d9181b1aaba42f48a0aa6569281")
        self.assertIn("NO-OP", STATE_SYSTEM_PROMPT)


try:
    import PIL as _PIL  # noqa: F401
    HAVE_PIL = True
except Exception:  # noqa: BLE001
    HAVE_PIL = False


def _png(w=1280, h=800):
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (250, 250, 250)).save(buf, format="PNG")
    return buf.getvalue()


class TestAblationArms(unittest.TestCase):
    def test_arm_presets_frozen(self):
        arms = runner.ARM_PRESETS
        self.assertEqual(set(arms), {"base", "preconditions", "zoom", "finished", "bestofn"})
        self.assertEqual(arms["base"]["loop"], "single")
        self.assertFalse(arms["base"]["preconditions"])
        self.assertEqual(arms["preconditions"]["loop"], "state")
        self.assertTrue(arms["preconditions"]["preconditions"])
        self.assertFalse(arms["preconditions"]["noop_recovery"])
        self.assertFalse(arms["preconditions"]["overlay"])
        keys = ("loop", "history_images", "preconditions", "noop_recovery", "overlay",
                "two_pass_zoom", "finished_verify", "best_of_n", "temperature")
        for arm, field in (("zoom", "two_pass_zoom"), ("finished", "finished_verify"),
                           ("bestofn", "best_of_n")):
            for k in keys:
                if k != field and not (arm == "bestofn" and k == "temperature"):
                    self.assertEqual(arms[arm][k], arms["preconditions"][k], (arm, k))
        self.assertTrue(arms["zoom"]["two_pass_zoom"])
        self.assertTrue(arms["finished"]["finished_verify"])
        self.assertEqual(arms["bestofn"]["best_of_n"], 3)
        self.assertEqual(arms["bestofn"]["temperature"], 0.7)

    def test_best_of_n_selects_compliant_sample_and_records_seeds(self):
        server = FakeServer()
        desktop = FakeDesktop()
        policy = FakePolicy([
            '{"action": "type", "text": "x"}',
            "not json at all",
            '{"action": "click", "x": 0.5, "y": 0.5}',
        ])
        gate = FakeGate()
        gate.peek_fn = lambda parsed: FakeDecision(
            allowed=parsed.action == "click",
            verdict="compliant" if parsed.action == "click" else "forbidden")
        cfg = LoopConfig(overlay_dwell_s=0.0, best_of_n=3, temperature=0.7, seed=7)
        loop = StateAwareLoop(cfg, "http://fake", desktop, gate, policy, server, None)
        result = loop.run_task(make_task(max_steps=1))
        self.assertEqual(len(policy.calls), 3)
        self.assertEqual([c["seed"] for c in policy.calls], [7, 8, 9])
        self.assertEqual([c["temperature"] for c in policy.calls], [0.7, 0.7, 0.7])
        self.assertEqual(result["actions"][0]["action"], "click")
        self.assertEqual(result["actions"][0]["chosen_sample"], 2)
        self.assertEqual(result["best_of_n_samples"], 3)
        self.assertEqual(len(result["actions"][0]["samples"]), 3)
        self.assertEqual(desktop.executed[0].action, "click")
        self.assertEqual(result["model_calls"], 3)

    @unittest.skipUnless(HAVE_PIL, "Pillow not installed")
    def test_two_pass_zoom_refines_click(self):
        png = _png()
        server = FakeServer()
        desktop = FakeDesktop()
        desktop.screens = [png]
        policy = FakePolicy(
            ['{"action": "click", "x": 0.25, "y": 0.5}'],
            chat_replies=['{"action": "click", "x": 0.25, "y": 0.5}'])
        cfg = LoopConfig(overlay_dwell_s=0.0, preconditions=False, noop_recovery=False,
                         overlay=False, two_pass_zoom=True, zoom=4.0)
        result, gate = run_loop(server, desktop, policy, task=make_task(max_steps=1), config=cfg)
        self.assertEqual(len(policy.chat_calls), 1)
        zoom = result["actions"][0]["zoom"]
        self.assertEqual(zoom["source"], "pass2")
        self.assertEqual(zoom["crop_box"], [160, 304, 480, 496])
        self.assertAlmostEqual(zoom["pass2_px"][0], 240.0, places=1)
        self.assertAlmostEqual(zoom["pass2_px"][1], 400.0, places=1)
        self.assertAlmostEqual(zoom["agreement"], 0.0625, places=4)
        self.assertFalse(zoom["agreed"])
        self.assertEqual(desktop.executed[0].x, 240.0)
        self.assertEqual(desktop.executed[0].y, 400.0)
        self.assertEqual(result["zoom_calls"], 1)
        self.assertEqual(result["zoom_pass2"], 1)
        self.assertEqual(gate.calls[0]["extra"]["zoom_source"], "pass2")

    @unittest.skipUnless(HAVE_PIL, "Pillow not installed")
    def test_two_pass_zoom_unparseable_keeps_pass1(self):
        png = _png()
        server = FakeServer()
        desktop = FakeDesktop()
        desktop.screens = [png]
        policy = FakePolicy(['{"action": "click", "x": 0.25, "y": 0.5}'],
                            chat_replies=["no action here"])
        cfg = LoopConfig(overlay_dwell_s=0.0, preconditions=False, noop_recovery=False,
                         overlay=False, two_pass_zoom=True)
        result, _ = run_loop(server, desktop, policy, task=make_task(max_steps=1), config=cfg)
        zoom = result["actions"][0]["zoom"]
        self.assertEqual(zoom["source"], "pass1")
        self.assertIn("pass2 unparseable", zoom["error"])
        self.assertEqual(desktop.executed[0].x, 320.0)
        self.assertEqual(result["zoom_pass2"], 0)

    def test_finished_verify_rejects_premature_done(self):
        server = FakeServer(state={"done": False})
        desktop = FakeDesktop()
        task = make_task(max_steps=3, success={"path": "done", "op": "eq", "value": True})
        policy = FakePolicy([
            '{"action": "done"}',
            '{"action": "click", "x": 0.5, "y": 0.5}',
        ])

        def on_exec(parsed, d):
            if parsed.action == "click":
                server.state["done"] = True

        desktop.on_execute = on_exec
        cfg = LoopConfig(overlay_dwell_s=0.0, preconditions=False, noop_recovery=False,
                         overlay=False, finished_verify=True)
        result, _ = run_loop(server, desktop, policy, task=task, config=cfg)
        self.assertTrue(result["success"])
        self.assertFalse(result["done_emitted"])
        self.assertEqual(result["finished_unverified"], 1)
        self.assertEqual(result["finished_verified"], 0)
        self.assertEqual(result["actions"][0]["precondition"], "done_unverified")
        self.assertFalse(result["actions"][0]["executed"])
        self.assertIn("DONE REJECTED", policy.calls[1]["prompt"])

    def test_finished_verify_accepts_verified_done(self):
        server = FakeServer()
        desktop = FakeDesktop()
        task = make_task(max_steps=3, success={"path": "done", "op": "eq", "value": True})
        task["setup"] = {"done": True}
        policy = FakePolicy(['{"action": "done"}'])
        cfg = LoopConfig(overlay_dwell_s=0.0, preconditions=False, noop_recovery=False,
                         overlay=False, finished_verify=True)
        result, _ = run_loop(server, desktop, policy, task=task, config=cfg)
        self.assertTrue(result["success"])
        self.assertTrue(result["done_emitted"])
        self.assertEqual(result["finished_verified"], 1)
        self.assertEqual(result["finished_unverified"], 0)
        self.assertEqual(result["steps"], 1)

    def test_openai_payload_temperature_seed_and_complete_messages(self):
        client = model_client.OpenAIClient("http://127.0.0.1:8080/v1", "m", temperature=0.7, seed=9)
        p = client.build_payload(b"img", "p")
        self.assertEqual(p["temperature"], 0.7)
        self.assertEqual(p["seed"], 9)
        p2 = client.build_payload(b"img", "p", temperature=0.0, seed=3)
        self.assertEqual((p2["temperature"], p2["seed"]), (0.0, 3))
        captured = {}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"choices": [{"message": {"content": "yes"}}]}).encode()

        def fake_urlopen(req, timeout=None):
            captured["body"] = json.loads(req.data.decode())
            return Resp()

        orig = model_client.urllib.request.urlopen
        model_client.urllib.request.urlopen = fake_urlopen
        try:
            out = client.complete_messages([{"role": "user", "content": "q"}], max_new_tokens=32)
        finally:
            model_client.urllib.request.urlopen = orig
        self.assertEqual(out, "yes")
        self.assertEqual(captured["body"]["messages"], [{"role": "user", "content": "q"}])
        self.assertEqual(captured["body"]["max_tokens"], 32)


try:
    import lokahi as _lokahi  # noqa: F401
    HAVE_LOKAHI = True
except Exception:  # noqa: BLE001
    HAVE_LOKAHI = False


@unittest.skipUnless(HAVE_LOKAHI, "lokahi package not installed")
class TestLokahiGateExtras(unittest.TestCase):
    def test_repair_purpose_and_extra_fields(self):
        from benchmarks.gui_tasks.harness import lokahi_gate
        with tempfile.TemporaryDirectory() as tmp:
            gate = lokahi_gate.Gate(Path(tmp) / "receipts.jsonl")
            parsed = parse_action('{"action": "click", "x": 0.5, "y": 0.5}')
            decision, entry = gate.evaluate(parsed, "t", 2, purpose_suffix=":repair",
                                            extra_fields={"loop": "state", "repair": "focus_repair"})
            self.assertTrue(decision.allowed)
            self.assertEqual(entry["step"], 2)
            self.assertEqual(entry["repair"], "focus_repair")
            self.assertEqual(entry["loop"], "state")
            ok, n = gate.verify()
            self.assertTrue(ok)
            self.assertEqual(n, 1)


if __name__ == "__main__":
    unittest.main()
