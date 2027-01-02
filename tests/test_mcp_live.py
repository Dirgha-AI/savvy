"""Tests for live MCP screenshot/read_screen/observe and task screenshot capture.

Zero mocks on protected capture, gate, or receipt paths: fail-closed tests run
real ``savvy.mcp_server`` / ``savvy.mcp_live`` against an empty display
environment, and the live Xvfb test drives a real ``Xvfb`` server, real
``savvy mcp`` stdio subprocess, real ``savvy task`` CLI, and offline Ed25519
``verify_v1`` receipt verification.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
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

from savvy import mcp_server  # noqa: E402
from savvy.mcp_server import McpSession, dispatch  # noqa: E402
from savvy.receipt_v1 import verify_v1  # noqa: E402
from savvy.receipts import verify as verify_v0  # noqa: E402

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _call(tool: str, args: dict | None = None, req_id: int = 1) -> str:
    return json.dumps({
        "jsonrpc": "2.0", "id": req_id, "method": "tools/call",
        "params": {"name": tool, "arguments": args or {}},
    })


def _free_x_display() -> int:
    for num in range(91, 130):
        if not Path(f"/tmp/.X{num}-lock").exists() and not Path(f"/tmp/.X11-unix/X{num}").exists():
            return num
    raise RuntimeError("no free Xvfb display number in 91..129")


def _start_xvfb() -> tuple[subprocess.Popen, str]:
    num = _free_x_display()
    display = f":{num}"
    proc = subprocess.Popen(
        ["Xvfb", display, "-screen", "0", "640x480x24"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    sock = Path(f"/tmp/.X11-unix/X{num}")
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"Xvfb exited early with code {proc.returncode}")
        if sock.exists():
            return proc, display
        time.sleep(0.05)
    proc.kill()
    proc.wait(timeout=5)
    raise RuntimeError(f"Xvfb did not create socket {sock}")


class LiveMcpFailClosedTests(unittest.TestCase):
    """Fail-closed semantics across dry-run, disabled, invalid, and headless live modes."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="savvy-mcp-live-")
        self.state = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_dry_run_default_preserves_stub_without_io(self) -> None:
        session = McpSession(mode="dry-run", state_dir=self.state)
        for tool, expected in (
            ("savvy_screenshot", "dry-run screenshot: scope=screen; no capture in core"),
            ("savvy_read_screen", "dry-run read_screen: scope=screen; no capture in core"),
            ("savvy_observe", "dry-run observe: scope=screen; no capture in core"),
        ):
            raw = json.loads(dispatch(_call(tool), "1", session=session))
            self.assertNotIn("isError", raw["result"])
            self.assertEqual(raw["result"]["content"][0]["text"], expected)
        self.assertFalse((self.state / "receipts.v1.jsonl").exists())

    def test_disabled_and_invalid_modes_fail_closed(self) -> None:
        for mode in ("disabled", "bogus-mode"):
            session = McpSession(mode=mode, state_dir=self.state)
            raw = json.loads(dispatch(_call("savvy_screenshot"), "1", session=session))
            self.assertTrue(raw["result"].get("isError"))
            payload = json.loads(raw["result"]["content"][0]["text"])
            self.assertEqual(payload["code"], "capture_unavailable")
            self.assertNotIn("no capture in core", payload["error"])

    def test_live_unsupported_scope_fails_closed_with_signed_receipt(self) -> None:
        session = McpSession(mode="live", state_dir=self.state)
        for tool in ("savvy_screenshot", "savvy_read_screen", "savvy_observe"):
            raw = json.loads(dispatch(_call(tool, {"scope": "browser"}), "1", session=session))
            self.assertTrue(raw["result"].get("isError"), tool)
            payload = json.loads(raw["result"]["content"][0]["text"])
            self.assertEqual(payload["code"], "capture_unavailable")
            self.assertEqual(payload["scope"], "browser")
            self.assertTrue(payload["receipt_hash"])
            self.assertEqual(payload["receipt_sig_alg"], "Ed25519")
        pub_hex = (self.state / "mcp-receipt.pub").read_text(encoding="utf-8").strip()
        ok, errors = verify_v1(self.state / "receipts.v1.jsonl", pub_hex)
        self.assertTrue(ok, errors)

    def test_headless_live_subprocess_fails_closed_without_display(self) -> None:
        if sys.platform != "linux":
            self.skipTest("headless X11 unset-display test is Linux-specific")
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        env["SAVVY_MODE"] = "live"
        env["SAVVY_MCP_STATE_DIR"] = str(self.state)
        for key in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS"):
            env.pop(key, None)
        reqs = "\n".join([
            _call("savvy_screenshot", {"scope": "screen"}, 1),
            _call("savvy_read_screen", {"scope": "screen"}, 2),
            _call("savvy_observe", {"scope": "screen"}, 3),
        ]) + "\n"
        proc = subprocess.run(
            [sys.executable, "-m", "savvy.cli", "mcp"],
            input=reqs, text=True, capture_output=True, env=env, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 3)
        for resp in lines:
            self.assertTrue(resp["result"].get("isError"), resp)
            body = json.loads(resp["result"]["content"][0]["text"])
            self.assertEqual(body["code"], "capture_unavailable")
            self.assertNotIn("no capture in core", body["error"])
            self.assertTrue(body.get("receipt_hash"))
        pub_hex = (self.state / "mcp-receipt.pub").read_text(encoding="utf-8").strip()
        ok, errors = verify_v1(self.state / "receipts.v1.jsonl", pub_hex)
        self.assertTrue(ok, errors)


_HAS_LINUX_XVFB = (
    sys.platform == "linux"
    and shutil.which("Xvfb") is not None
    and any(shutil.which(t) is not None for t in ("scrot", "import"))
)


@unittest.skipUnless(_HAS_LINUX_XVFB, "requires Linux with Xvfb and scrot/import")
class LiveXvfbIntegrationTests(unittest.TestCase):
    """End-to-end live capture tests against a real Xvfb display (zero mocks)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="savvy-xvfb-live-")
        self.root = Path(self._tmp.name)
        self.xvfb, self.display = _start_xvfb()

    def tearDown(self) -> None:
        if self.xvfb.poll() is None:
            self.xvfb.terminate()
            try:
                self.xvfb.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.xvfb.kill()
                self.xvfb.wait(timeout=5)
        self._tmp.cleanup()

    def test_mcp_live_screenshot_and_read_screen_under_xvfb(self) -> None:
        state_dir = self.root / "mcp-state"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        env["SAVVY_MODE"] = "live"
        env["SAVVY_MCP_STATE_DIR"] = str(state_dir)
        env["DISPLAY"] = self.display
        reqs = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            _call("savvy_screenshot", {"scope": "screen"}, 2),
            _call("savvy_read_screen", {"scope": "screen"}, 3),
            _call("savvy_observe", {"scope": "screen"}, 4),
        ]) + "\n"
        proc = subprocess.run(
            [sys.executable, "-m", "savvy.cli", "mcp"],
            input=reqs, text=True, capture_output=True, env=env, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        replies = {r["id"]: r for r in (json.loads(l) for l in proc.stdout.splitlines() if l.strip())}

        # 1. savvy_screenshot: real PNG artifact + inline MCP ImageContent + signed receipt
        shot_res = replies[2]["result"]
        self.assertFalse(shot_res.get("isError", False), shot_res)
        content = shot_res["content"]
        self.assertEqual(len(content), 2)
        self.assertEqual(content[0]["type"], "text")
        self.assertEqual(content[1]["type"], "image")
        self.assertEqual(content[1]["mimeType"], "image/png")

        meta = json.loads(content[0]["text"])
        self.assertEqual(meta["mode"], "live")
        self.assertEqual(meta["width"], 640)
        self.assertEqual(meta["height"], 480)
        self.assertTrue(meta["image_inline"])
        artifact_path = Path(meta["artifact_path"])
        self.assertTrue(artifact_path.is_file())
        png_bytes = artifact_path.read_bytes()
        self.assertTrue(png_bytes.startswith(_PNG_MAGIC))
        self.assertEqual(len(png_bytes), meta["artifact_size"])
        self.assertEqual(hashlib.sha256(png_bytes).hexdigest(), meta["artifact_sha256"])
        self.assertEqual(base64.b64decode(content[1]["data"]), png_bytes)

        # 2. savvy_read_screen & savvy_observe: real live observation + signed receipt
        for rid, expected_tool in ((3, "savvy_read_screen"), (4, "savvy_observe")):
            res = replies[rid]["result"]
            self.assertFalse(res.get("isError", False), res)
            body = json.loads(res["content"][0]["text"])
            self.assertEqual(body["mode"], "live")
            self.assertEqual(body["tool_name"], expected_tool)
            self.assertTrue(body["capture"]["available"])
            self.assertEqual(body["capture"]["width"], 640)
            self.assertTrue(body["receipt_hash"])

        # 3. Offline Ed25519 receipt chain verification + no raw PNG in receipts
        receipts_path = Path(meta["receipt_path"])
        pub_hex = Path(meta["receipt_public_key_path"]).read_text(encoding="utf-8").strip()
        ok, errors = verify_v1(receipts_path, pub_hex)
        self.assertTrue(ok, errors)
        lines = [line for line in receipts_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 3)
        self.assertNotIn(content[1]["data"][:32], receipts_path.read_text(encoding="utf-8"))

    def test_task_screenshots_capture_live_and_dry_run(self) -> None:
        task_dir = self.root / "task-state"
        base_env = dict(os.environ)
        base_env["PYTHONPATH"] = str(ROOT / "src")
        base_env["DISPLAY"] = self.display
        base_env.pop("SAVVY_MODE", None)
        base_env.pop("SAVVY_LIVE", None)

        start = subprocess.run(
            [sys.executable, "-m", "savvy.cli", "task", "--state-dir", str(task_dir),
             "start", "--goal", "xvfb screenshot check"],
            text=True, capture_output=True, env=base_env, timeout=15,
        )
        self.assertEqual(start.returncode, 0, start.stderr)

        # Dry-run default still fails closed with screenshot_unsupported
        dry = subprocess.run(
            [sys.executable, "-m", "savvy.cli", "task", "--state-dir", str(task_dir),
             "screenshots", "--capture"],
            text=True, capture_output=True, env=base_env, timeout=15,
        )
        self.assertNotEqual(dry.returncode, 0)
        self.assertIn("screenshot_unsupported", dry.stderr)

        # Live opt-in captures real PNG bytes, stores artifact, returns data_base64 + receipt
        live = subprocess.run(
            [sys.executable, "-m", "savvy.cli", "task", "--state-dir", str(task_dir),
             "screenshots", "--capture", "--live", "--include-base64", "--name", "xvfb-shot"],
            text=True, capture_output=True, env=base_env, timeout=15,
        )
        self.assertEqual(live.returncode, 0, live.stderr)
        payload = json.loads(live.stdout)
        artifact = Path(payload["artifact_path"])
        self.assertTrue(artifact.is_file())
        png_bytes = artifact.read_bytes()
        self.assertTrue(png_bytes.startswith(_PNG_MAGIC))
        self.assertEqual(payload["artifact_size"], len(png_bytes))
        self.assertEqual(hashlib.sha256(png_bytes).hexdigest(), payload["artifact_sha256"])
        self.assertEqual(base64.b64decode(payload["data_base64"]), png_bytes)
        ok, detail = verify_v0(task_dir / "receipts.jsonl")
        self.assertTrue(ok, detail)


if __name__ == "__main__":
    unittest.main()
