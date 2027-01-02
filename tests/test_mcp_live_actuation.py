"""Zero-mock live actuation tests for the Python stdio MCP server.
Gate, approval, receipt and execution paths are never mocked: tests drive the
real ``savvy mcp`` stdio subprocess against a real ``Xvfb`` display, real
``xdotool`` injection, a real GTK 3.0 window (AT-SPI named controls), and
offline Ed25519 ``verify_v1`` receipt verification.
"""
from __future__ import annotations
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
from savvy.mcp_server import McpSession, dispatch  # noqa: E402
from savvy.receipt_v1 import verify_v1  # noqa: E402
_TICKET_RE = re.compile(r"id=(ap-[0-9a-f]+) action_hash=([0-9a-f]{64})")
_TEXT = "hello-savvy"
_RECEIPT_KEYS = ("receipt_hash", "receipt_seq", "receipt_key_id",
                 "receipt_sig_alg", "receipt_path", "receipt_public_key_path")
_GTK_APP = r'''
import json, sys, gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import GLib, Gtk
log_path = sys.argv[1]
def log(event):
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event) + "\n")
window = Gtk.Window(title="Savvy Actuation Fixture")
window.set_decorated(False); window.set_default_size(400, 300); window.move(0, 0)
outer = Gtk.ScrolledWindow(); outer.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
button = Gtk.Button(label="Submit"); button.set_size_request(380, 100)
entry = Gtk.Entry(); entry.set_size_request(380, 50)
entry.get_accessible().set_name("Input")
canvas = Gtk.Label(label="Canvas"); canvas.get_accessible().set_name("Canvas")
canvas.set_size_request(380, 60)
spacer = Gtk.Box(); spacer.set_size_request(380, 900)
button.connect("clicked", lambda _b: log({"event": "clicked"}))
entry.connect("changed", lambda w: log({"event": "entry", "text": w.get_text()}))
window.connect("button-press-event", lambda _w, e: log({"event": "press", "button": e.button}) or False)
adj = outer.get_vadjustment()
adj.connect("value-changed", lambda a: log({"event": "scroll", "value": round(a.get_value(), 2)}))
for widget in (button, entry, canvas, spacer):
    box.pack_start(widget, False, False, 0)
outer.add(box); window.add(outer); window.show_all(); entry.grab_focus()
window.connect("destroy", Gtk.main_quit)
GLib.timeout_add_seconds(120, lambda: (Gtk.main_quit(), False)[1])
log({"event": "ready"}); Gtk.main()
'''.strip() + "\n"


def _call(tool: str, args: dict | None = None, req_id: int = 1) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": req_id, "method": "tools/call",
                       "params": {"name": tool, "arguments": args or {}}})


def _text_line(line: str) -> str:
    return json.loads(line)["result"]["content"][0]["text"]


def _ticket(text: str) -> tuple[str, str]:
    match = _TICKET_RE.search(text)
    if match is None:
        raise AssertionError(f"no approval ticket in {text!r}")
    return match.group(1), match.group(2)


def _live_env(state_dir: Path, **extra: str) -> dict[str, str]:
    drop = ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS",
            "AT_SPI_BUS_ADDRESS", "SAVVY_MODE", "SAVVY_LIVE", "NO_AT_BRIDGE")
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.update({"PYTHONPATH": str(ROOT / "src"), "SAVVY_MODE": "live",
                "SAVVY_MCP_STATE_DIR": str(state_dir), **extra})
    return env


def _wait(predicate, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return bool(predicate())


class _McpStdio:
    """Line-by-line client for a real ``savvy mcp`` subprocess."""
    def __init__(self, env: dict[str, str]) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "savvy.cli", "mcp"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        self._id = 0
    def call(self, tool: str, args: dict | None = None) -> dict:
        self._id += 1
        self.proc.stdin.write(_call(tool, args, self._id) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            raise AssertionError(f"server closed early: {self.proc.stderr.read()}")
        return json.loads(line)["result"]
    def approve(self, approval_id: str, digest: str) -> None:
        reply = self.call("savvy_approval", {
            "verb": "decide", "approval_id": approval_id,
            "action_hash": digest, "decision": "approve"})
        payload = json.loads(reply["content"][0]["text"])
        if payload["status"] != "approved":
            raise AssertionError(f"approval not granted: {payload}")
    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.stdin.close()
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream is not None:
                stream.close()


class DryRunDefaultTests(unittest.TestCase):
    """SAVVY_MODE unset/dry-run keeps the byte-identical dry-run replies."""
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="savvy-act-dry-")
        self.state = Path(self._tmp.name)
    def tearDown(self) -> None:
        self._tmp.cleanup()
    def test_dry_run_click_and_type_replies_unchanged_after_approval(self) -> None:
        session = McpSession(mode="dry-run", state_dir=self.state)
        first = _text_line(dispatch(_call(
            "savvy_click", {"target": "OK", "approved": True}), "1", session=session))
        self.assertIn("dry-run click: kind=click risk=Write decision=Allow", first)
        self.assertIn("caller-supplied approved flag grants nothing", first)
        approval_id, digest = _ticket(first)
        dispatch(_call("savvy_approval", {
            "verb": "decide", "approval_id": approval_id,
            "action_hash": digest, "decision": "approve"}), "2", session=session)
        args = {"target": "OK", "approved": True,
                "approval_id": approval_id, "action_hash": digest}
        executed = _text_line(dispatch(_call("savvy_click", args), "3", session=session))
        self.assertTrue(executed.endswith(
            f"; approval accepted: id={approval_id} action_hash={digest} "
            "(dry-run executed once; no live actuation in this core)"), executed)
        replay = _text_line(dispatch(_call("savvy_click", args), "4", session=session))
        self.assertIn("approval replay", replay)
        self.assertIn("already executed once; not executed again", replay)
        typed = _text_line(dispatch(_call("savvy_type", {"text": "hello"}), "5", session=session))
        self.assertIn("dry-run type: kind=type risk=Write decision=Allow", typed)
        t_id, t_hash = _ticket(typed)
        dispatch(_call("savvy_approval", {
            "verb": "decide", "approval_id": t_id,
            "action_hash": t_hash, "decision": "approve"}), "6", session=session)
        done = _text_line(dispatch(_call("savvy_type", {
            "text": "hello", "approval_id": t_id, "action_hash": t_hash}),
            "7", session=session))
        self.assertTrue(done.endswith(
            f"; approval accepted: id={t_id} action_hash={t_hash} "
            "(dry-run executed once; no live actuation in this core)"), done)
        self.assertFalse((self.state / "receipts.v1.jsonl").exists())


class LiveFailClosedTests(unittest.TestCase):
    """Approved actions fail closed when no executor/display is usable."""
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="savvy-act-fail-")
        self.state = Path(self._tmp.name)
    def tearDown(self) -> None:
        self._tmp.cleanup()
    def _assert_failed_receipt(self, body: dict) -> None:
        self.assertEqual(body["status"], "failed")
        self.assertEqual(body["receipt_sig_alg"], "Ed25519")
        receipts = Path(body["receipt_path"])
        pub_hex = Path(body["receipt_public_key_path"]).read_text(encoding="utf-8").strip()
        ok, errors = verify_v1(receipts, pub_hex)
        self.assertTrue(ok, errors)
        record = json.loads(receipts.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(record["kind"], "mcp.act_failed")
        self.assertEqual(record["payload"]["action_hash"], body["action_hash"])
        self.assertEqual(record["payload"]["approval_id"], body["approval_id"])
    def test_headless_live_fails_closed_with_executor_unavailable(self) -> None:
        if sys.platform != "linux":
            self.skipTest("headless X11 probe is Linux-specific")
        client = _McpStdio(_live_env(self.state))
        try:
            first = client.call("savvy_click", {"target": "10,10"})
            approval_id, digest = _ticket(first["content"][0]["text"])
            client.approve(approval_id, digest)
            result = client.call("savvy_click", {
                "target": "10,10", "approval_id": approval_id, "action_hash": digest})
        finally:
            client.close()
        self.assertTrue(result.get("isError"), result)
        body = json.loads(result["content"][0]["text"])
        self.assertEqual(body["code"], "executor_unavailable")
        self.assertEqual(body["approval_id"], approval_id)
        self.assertEqual(body["action_hash"], digest)
        self._assert_failed_receipt(body)
    def test_disabled_and_invalid_modes_refuse_approved_action(self) -> None:
        for mode in ("disabled", "bogus-mode"):
            state = self.state / mode
            session = McpSession(mode=mode, state_dir=state)
            first = _text_line(dispatch(_call("savvy_click", {"target": "OK"}), "1", session=session))
            approval_id, digest = _ticket(first)
            dispatch(_call("savvy_approval", {
                "verb": "decide", "approval_id": approval_id,
                "action_hash": digest, "decision": "approve"}), "2", session=session)
            raw = json.loads(dispatch(_call("savvy_click", {
                "target": "OK", "approval_id": approval_id, "action_hash": digest}),
                "3", session=session))
            self.assertTrue(raw["result"].get("isError"), mode)
            body = json.loads(raw["result"]["content"][0]["text"])
            self.assertEqual(body["code"], "executor_unavailable")
            self._assert_failed_receipt(body)


def _gtk_prereqs() -> bool:
    if sys.platform != "linux":
        return False
    if any(shutil.which(tool) is None for tool in ("Xvfb", "xdotool", "dbus-daemon")):
        return False
    if not Path("/usr/libexec/at-spi-bus-launcher").exists():
        return False
    probe = subprocess.run(
        [sys.executable, "-c",
         "import gi; gi.require_version('Gtk','3.0');"
         "gi.require_version('Atspi','2.0');"
         "from gi.repository import Gtk, Atspi"],
        capture_output=True, timeout=60)
    return probe.returncode == 0


def _free_x_display() -> int:
    for num in range(81, 130):
        if (not Path(f"/tmp/.X{num}-lock").exists()
                and not Path(f"/tmp/.X11-unix/X{num}").exists()):
            return num
    raise RuntimeError("no free Xvfb display number in 81..129")


@unittest.skipUnless(_gtk_prereqs(), "requires Linux Xvfb, xdotool, dbus, GTK 3.0")
class XvfbGtkActuationTests(unittest.TestCase):
    """Real Xvfb + real GTK 3.0 window + real ``savvy mcp`` stdio subprocess."""
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="savvy-act-xvfb-")
        self.root = Path(self._tmp.name)
        self.state = self.root / "mcp-state"
        self.log = self.root / "gtk-events.jsonl"
        self.procs: list[subprocess.Popen] = []
        num = _free_x_display()
        self.display = f":{num}"
        self._spawn(["Xvfb", self.display, "-screen", "0", "640x480x24"])
        if not _wait(Path(f"/tmp/.X11-unix/X{num}").exists, 8.0):
            self.fail("Xvfb did not create its socket")
        dbus = subprocess.Popen(
            ["dbus-daemon", "--session", "--nofork", "--print-address=1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.procs.append(dbus)
        bus_address = dbus.stdout.readline().strip()
        dbus.stdout.close()
        if not bus_address:
            self.fail("dbus-daemon printed no address")
        self.bus_env = dict(os.environ)
        self.bus_env.update({
            "DISPLAY": self.display, "DBUS_SESSION_BUS_ADDRESS": bus_address,
            "NO_AT_BRIDGE": "0", "PYTHONPATH": str(ROOT / "src")})
        self.bus_env.pop("SAVVY_MODE", None)
        self._spawn(["/usr/libexec/at-spi-bus-launcher", "--launch-immediately"], self.bus_env)
        app_path = self.root / "gtk_app.py"
        app_path.write_text(_GTK_APP, encoding="utf-8")
        self._spawn([sys.executable, str(app_path), str(self.log)], self.bus_env)
        if not _wait(self._ready, 25.0):
            self.fail("GTK window never appeared on the AT-SPI bus")
        self.mcp = _McpStdio(_live_env(
            self.state, DISPLAY=self.display,
            DBUS_SESSION_BUS_ADDRESS=bus_address, NO_AT_BRIDGE="0"))
    def _spawn(self, argv: list[str], env: dict[str, str] | None = None):
        proc = subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(proc)
        return proc
    def tearDown(self) -> None:
        if getattr(self, "mcp", None) is not None:
            self.mcp.close()
        for proc in reversed(self.procs):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        self._tmp.cleanup()
    def _events(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in
                self.log.read_text(encoding="utf-8").splitlines() if line.strip()]
    def _clicks(self) -> int:
        return sum(1 for e in self._events() if e.get("event") == "clicked")
    def _rights(self) -> int:
        return sum(1 for e in self._events() if e.get("event") == "press" and e.get("button") == 3)
    def _entry_texts(self) -> list[str]:
        return [e["text"] for e in self._events() if e.get("event") == "entry"]
    def _scroll_values(self) -> list[float]:
        return [e["value"] for e in self._events() if e.get("event") == "scroll"]
    def _ready(self) -> bool:
        if not any(event.get("event") == "ready" for event in self._events()):
            return False
        dump = self.root / "dump.json"
        probe = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "atspi_smoke.py"),
             "--live", "--save", str(dump), "--limit", "0"],
            capture_output=True, text=True, env=self.bus_env, timeout=20)
        return probe.returncode == 0 and "Submit" in dump.read_text(encoding="utf-8")
    def _approve(self, tool: str, args: dict) -> tuple[str, str]:
        first = self.mcp.call(tool, args)
        self.assertFalse(first.get("isError"), first)
        approval_id, digest = _ticket(first["content"][0]["text"])
        self.mcp.approve(approval_id, digest)
        return approval_id, digest
    def _act(self, action: dict, **extra) -> tuple[dict, str, str]:
        args = {"action": action, **extra}
        approval_id, digest = self._approve("savvy_act", args)
        reply = self.mcp.call("savvy_act", {**args, "approval_id": approval_id, "action_hash": digest})
        self.assertFalse(reply.get("isError"), reply)
        text = reply["content"][0]["text"]
        body = json.loads(text)
        self.assertEqual(body["mode"], "live")
        self.assertEqual(body["status"], "executed")
        self.assertEqual(body["action_kind"], action["kind"])
        self.assertEqual(body["action_hash"], digest)
        self.assertEqual(body["approval_id"], approval_id)
        self.assertEqual(body["backend"], "xdotool")
        for key in _RECEIPT_KEYS:
            self.assertTrue(body.get(key) not in (None, ""), key)
        return body, text, digest
    def _verify_receipts(self, path: Path, pub_path: Path) -> list[dict]:
        pub_hex = pub_path.read_text(encoding="utf-8").strip()
        ok, errors = verify_v1(path, pub_hex)
        self.assertTrue(ok, errors)
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    def test_gated_live_click_and_type_drive_real_gtk_window(self) -> None:
        # 1. Unapproved click: ticket only, zero GTK clicks.
        first = self.mcp.call("savvy_click", {"target": "Submit"})
        first_text = first["content"][0]["text"]
        self.assertIn("approval required", first_text)
        approval_id, digest = _ticket(first_text)
        self.assertFalse(_wait(lambda: self._clicks() > 0, 0.5))
        # 2. Caller-supplied approved: true grants nothing.
        flag_text = self.mcp.call(
            "savvy_click", {"target": "Submit", "approved": True})["content"][0]["text"]
        self.assertIn("approval required", flag_text)
        self.assertIn("caller-supplied approved flag grants nothing", flag_text)
        self.assertFalse(_wait(lambda: self._clicks() > 0, 0.5))
        # 3. Destructive type is hard-blocked: no ticket, no execution.
        blocked_text = self.mcp.call(
            "savvy_type", {"text": "sudo rm -rf /"})["content"][0]["text"]
        self.assertIn("decision=Block", blocked_text)
        self.assertNotIn("approval required", blocked_text)
        self.assertNotIn("approval accepted", blocked_text)
        # 4. Approve the click ticket, execute once, replay refused.
        self.mcp.approve(approval_id, digest)
        executed = self.mcp.call("savvy_click", {
            "target": "Submit", "approval_id": approval_id, "action_hash": digest})
        self.assertFalse(executed.get("isError"), executed)
        body = json.loads(executed["content"][0]["text"])
        self.assertEqual(body["mode"], "live")
        self.assertEqual(body["status"], "executed")
        self.assertEqual(body["action_hash"], digest)
        self.assertEqual(body["approval_id"], approval_id)
        self.assertEqual(body["action_kind"], "click")
        self.assertEqual(body["backend"], "xdotool")
        self.assertEqual(body["resolved_via"], "a11y")
        self.assertEqual(len(body["point"]), 2)
        for key in _RECEIPT_KEYS:
            self.assertTrue(body.get(key) not in (None, ""), key)
        self.assertTrue(_wait(lambda: self._clicks() == 1, 8.0), self._events())
        replay_text = self.mcp.call("savvy_click", {
            "target": "Submit", "approval_id": approval_id,
            "action_hash": digest})["content"][0]["text"]
        self.assertIn("approval replay", replay_text)
        self.assertIn("not executed again", replay_text)
        self.assertFalse(_wait(lambda: self._clicks() > 1, 0.7))
        self.assertEqual(self._clicks(), 1)
        # 5. Approve a type action (a11y focus target), execute into GTK entry.
        typed_id, typed_hash = self._approve("savvy_type", {"text": _TEXT, "target": "Input"})
        typed = self.mcp.call("savvy_type", {
            "text": _TEXT, "target": "Input",
            "approval_id": typed_id, "action_hash": typed_hash})
        self.assertFalse(typed.get("isError"), typed)
        typed_text = typed["content"][0]["text"]
        self.assertNotIn(_TEXT, typed_text)
        typed_body = json.loads(typed_text)
        self.assertEqual(typed_body["action_kind"], "type")
        self.assertEqual(typed_body["resolved_via"], "a11y")
        self.assertEqual(typed_body["text_len"], len(_TEXT))
        self.assertEqual(typed_body["text_sha256"],
                         hashlib.sha256(_TEXT.encode("utf-8")).hexdigest())
        self.assertTrue(_wait(lambda: _TEXT in self._entry_texts(), 8.0), self._events())
        # 6. Receipt chain: verified Ed25519, no raw typed text/secrets.
        receipts = Path(typed_body["receipt_path"])
        self.assertNotIn(_TEXT, receipts.read_text(encoding="utf-8"))
        records = self._verify_receipts(receipts, Path(typed_body["receipt_public_key_path"]))
        acts = [r for r in records if r["kind"] == "mcp.act"]
        self.assertEqual(len(acts), 2)
        typed_payloads = [r["payload"] for r in acts if r["payload"]["action_kind"] == "type"]
        self.assertEqual(len(typed_payloads), 1)
        self.assertEqual(typed_payloads[0]["text_sha256"],
                         hashlib.sha256(_TEXT.encode("utf-8")).hexdigest())
        self.assertEqual(typed_payloads[0]["text_len"], len(_TEXT))
    def test_all_eight_gate_canonical_kinds_via_savvy_act(self) -> None:
        self.assertEqual(self._clicks(), 0)
        # Pointer kinds through the full savvy_act approval -> consume -> execute path.
        body, _, _ = self._act({"kind": "click", "target": "Submit"})
        self.assertEqual(body["resolved_via"], "a11y")
        self.assertTrue(_wait(lambda: self._clicks() == 1, 8.0), self._events())
        body, _, _ = self._act({"kind": "tap", "target": "Submit"})
        self.assertEqual(body["resolved_via"], "a11y")
        self.assertTrue(_wait(lambda: self._clicks() == 2, 8.0), self._events())
        body, _, _ = self._act({"kind": "double", "target": "Submit"})
        self.assertEqual(body["resolved_via"], "a11y")
        self.assertTrue(_wait(lambda: self._clicks() == 4, 8.0), self._events())
        body, _, _ = self._act({"kind": "right_click", "target": "Canvas"})
        self.assertEqual(body["resolved_via"], "a11y")
        self.assertTrue(_wait(lambda: self._rights() >= 1, 8.0), self._events())
        self.assertEqual(self._clicks(), 4)
        # Type, key and press into the focused GTK entry.
        body, text, _ = self._act({"kind": "type", "text": _TEXT, "target": "Input"})
        self.assertNotIn(_TEXT, text)
        self.assertEqual(body["text_len"], len(_TEXT))
        self.assertEqual(body["text_sha256"], hashlib.sha256(_TEXT.encode("utf-8")).hexdigest())
        self.assertTrue(_wait(lambda: _TEXT in self._entry_texts(), 8.0), self._events())
        body, _, _ = self._act({"kind": "key", "text": "a"})
        self.assertTrue(_wait(lambda: (_TEXT + "a") in self._entry_texts(), 8.0), self._events())
        body, _, _ = self._act({"kind": "press", "text": "b"})
        self.assertTrue(_wait(lambda: (_TEXT + "ab") in self._entry_texts(), 8.0), self._events())
        # Scroll over the window after the right click positioned the pointer there.
        body, _, _ = self._act({"kind": "scroll"}, dx=0, dy=3)
        self.assertIsNone(body["resolved_via"])
        self.assertTrue(_wait(lambda: any(v > 0 for v in self._scroll_values()), 8.0), self._events())
        # Receipts: all eight kinds recorded, raw typed text never logged.
        receipts = Path(body["receipt_path"])
        records = self._verify_receipts(receipts, Path(body["receipt_public_key_path"]))
        kinds = [r["payload"]["action_kind"] for r in records if r["kind"] == "mcp.act"]
        for kind in ("click", "tap", "double", "right_click", "type", "key", "press", "scroll"):
            self.assertIn(kind, kinds)
        self.assertNotIn(_TEXT, receipts.read_text(encoding="utf-8"))
        # Unknown kinds fail closed at the gate: Block, no ticket, no execution.
        for kind in ("double_click", "hotkey"):
            blocked = self.mcp.call("savvy_act", {"action": {"kind": kind, "text": "", "target": "Submit"}})
            blocked_text = blocked["content"][0]["text"]
            self.assertIn("decision=Block", blocked_text, kind)
            self.assertNotIn("approval required", blocked_text, kind)
            self.assertNotIn("approval accepted", blocked_text, kind)
        self.assertEqual(self._clicks(), 4)
    def test_unresolvable_target_fails_closed_with_signed_receipt(self) -> None:
        approval_id, digest = self._approve("savvy_click", {"target": "No Such Widget"})
        result = self.mcp.call("savvy_click", {
            "target": "No Such Widget", "approval_id": approval_id, "action_hash": digest})
        self.assertTrue(result.get("isError"), result)
        body = json.loads(result["content"][0]["text"])
        self.assertEqual(body["code"], "target_not_found")
        self.assertEqual(body["status"], "failed")
        self.assertTrue(body["receipt_hash"])
        records = self._verify_receipts(Path(body["receipt_path"]), Path(body["receipt_public_key_path"]))
        record = records[-1]
        self.assertEqual(record["kind"], "mcp.act_failed")
        self.assertEqual(record["payload"]["action_hash"], digest)
        self.assertEqual(record["payload"]["approval_id"], approval_id)


if __name__ == "__main__":
    unittest.main()
