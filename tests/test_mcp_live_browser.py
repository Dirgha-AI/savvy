"""Live browser CDP tests for stdio MCP ``scope="browser"`` (zero mocks).

Unit tests prove fail-closed ``capture_unavailable`` plus an Ed25519-signed
receipt when ``SAVVY_CDP_URL`` is unset, its port is closed, or a non-loopback
endpoint is refused. The integration test launches real headless Chromium
(when installed on Linux) against a local ``http.server`` fixture, drives a
real ``savvy mcp`` stdio subprocess with ``SAVVY_MODE=live`` and
``SAVVY_CDP_URL=http://127.0.0.1:<port>``, and checks real PNG bytes, MCP
``ImageContent``, live DOM/AX observation and offline Ed25519 ``verify_v1``.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from savvy import mcp_browser  # noqa: E402
from savvy.mcp_live import LiveCaptureError  # noqa: E402
from savvy.mcp_server import McpSession, dispatch  # noqa: E402
from savvy.receipt_v1 import verify_v1  # noqa: E402

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
FIXTURE_TITLE = "Savvy Browser MCP Fixture"
FIXTURE_HTML = f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>{FIXTURE_TITLE}</title></head>
<body>
<h1>{FIXTURE_TITLE}</h1>
<a id="docs" href="/details">Read details</a>
<label for="name">Savvy name</label>
<input id="name" aria-label="Savvy name">
<button id="go" type="button" aria-label="Press Me">Press Me</button>
</body>
</html>
"""


def _call(tool: str, args: dict | None = None, req_id: int = 1) -> str:
    return json.dumps({
        "jsonrpc": "2.0", "id": req_id, "method": "tools/call",
        "params": {"name": tool, "arguments": args or {}},
    })


def _free_closed_port() -> int:
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def _find_browser() -> str | None:
    for name in ("chromium", "google-chrome", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    for path in ("/usr/bin/chromium", "/usr/bin/google-chrome"):
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - stdlib handler name
        body = FIXTURE_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _serve_fixture() -> tuple[ThreadingHTTPServer, int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, int(server.server_address[1])


def _wait_for_page(port: int, wanted_url: str, timeout: float = 20.0) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        try:
            with opener.open(f"http://127.0.0.1:{port}/json/list", timeout=1.0) as resp:
                pages = json.loads(resp.read().decode("utf-8"))
            for page in pages:
                if (page.get("type") == "page"
                        and str(page.get("url", "")).startswith(wanted_url)
                        and page.get("title") == FIXTURE_TITLE):
                    return
            last = json.dumps(pages)[:200]
        except Exception as exc:
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(0.1)
    raise AssertionError(f"Chromium page never reached {wanted_url}: {last}")


class BrowserMcpFailClosedTests(unittest.TestCase):
    """Fail-closed browser scope: unset, closed port, non-loopback."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="savvy-mcp-browser-")
        self.state = Path(self._tmp.name) / "state"
        self._saved = dict(os.environ)
        os.environ.pop("SAVVY_CDP_URL", None)
        os.environ.pop("SAVVY_CDP_ALLOW_REMOTE", None)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._saved)
        self._tmp.cleanup()

    def _fail_closed(self, tool: str, expected_kind: str) -> dict:
        session = McpSession(mode="live", state_dir=self.state)
        raw = json.loads(dispatch(_call(tool, {"scope": "browser"}), "1", session=session))
        self.assertTrue(raw["result"].get("isError"), raw)
        body = json.loads(raw["result"]["content"][0]["text"])
        self.assertEqual(body["code"], "capture_unavailable")
        self.assertEqual(body["scope"], "browser")
        self.assertEqual(body["tool_name"], tool)
        self.assertTrue(body.get("receipt_hash"))
        self.assertEqual(body.get("receipt_sig_alg"), "Ed25519")
        pub = (self.state / "mcp-receipt.pub").read_text(encoding="utf-8").strip()
        ok, errors = verify_v1(self.state / "receipts.v1.jsonl", pub)
        self.assertTrue(ok, errors)
        lines = [
            json.loads(line)
            for line in (self.state / "receipts.v1.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(lines[-1]["kind"], expected_kind)
        self.assertEqual(lines[-1]["payload"]["scope"], "browser")
        return body

    def test_unset_cdp_url_fails_closed_with_verified_receipts(self) -> None:
        for tool, kind in (
            ("savvy_screenshot", "mcp.capture_failed"),
            ("savvy_read_screen", "mcp.read_screen_failed"),
            ("savvy_observe", "mcp.observe_failed"),
        ):
            body = self._fail_closed(tool, kind)
            self.assertIn("SAVVY_CDP_URL", body["error"])

    def test_closed_port_fails_closed_with_verified_receipt(self) -> None:
        port = _free_closed_port()
        os.environ["SAVVY_CDP_URL"] = f"http://127.0.0.1:{port}"
        body = self._fail_closed("savvy_screenshot", "mcp.capture_failed")
        self.assertIn(f"127.0.0.1:{port}", body["error"])
        body = self._fail_closed("savvy_observe", "mcp.observe_failed")
        self.assertIn(f"127.0.0.1:{port}", body["error"])

    def test_non_loopback_endpoint_rejected_fail_closed_by_default(self) -> None:
        os.environ["SAVVY_CDP_URL"] = "http://192.0.2.10:9222"
        body = self._fail_closed("savvy_read_screen", "mcp.read_screen_failed")
        self.assertIn("not loopback", body["error"])
        self.assertIn("SAVVY_CDP_ALLOW_REMOTE", body["error"])

        with self.assertRaises(LiveCaptureError):
            mcp_browser.resolve_cdp_endpoint({"SAVVY_CDP_URL": "http://192.0.2.10:9222"})
        with self.assertRaises(LiveCaptureError):
            mcp_browser.resolve_cdp_endpoint({"SAVVY_CDP_URL": "https://127.0.0.1:9222"})
        with self.assertRaises(LiveCaptureError):
            mcp_browser.resolve_cdp_endpoint({"SAVVY_CDP_URL": "http://u:p@127.0.0.1:9222"})
        endpoint = mcp_browser.resolve_cdp_endpoint({
            "SAVVY_CDP_URL": "http://192.0.2.10:9222",
            "SAVVY_CDP_ALLOW_REMOTE": "1",
        })
        self.assertEqual((endpoint["host"], endpoint["port"]), ("192.0.2.10", 9222))
        local = mcp_browser.resolve_cdp_endpoint({"SAVVY_CDP_URL": "http://127.0.0.1:9222"})
        self.assertEqual((local["host"], local["port"]), ("127.0.0.1", 9222))


_HAS_LINUX_CHROMIUM = sys.platform == "linux" and _find_browser() is not None


@unittest.skipUnless(_HAS_LINUX_CHROMIUM, "requires Linux with chromium or google-chrome")
class BrowserMcpChromiumIntegrationTests(unittest.TestCase):
    """Real headless Chromium CDP driven through a real ``savvy mcp`` subprocess."""

    def setUp(self) -> None:
        from savvy.browser_cdp import launch_chromium

        self._tmp = tempfile.TemporaryDirectory(prefix="savvy-mcp-chromium-")
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "mcp-state"
        self._saved_env = dict(os.environ)
        os.environ.pop("SAVVY_CDP_URL", None)
        os.environ.pop("SAVVY_CDP_ALLOW_REMOTE", None)
        self.server, self.http_port = _serve_fixture()
        self.fixture_url = f"http://127.0.0.1:{self.http_port}/"
        self.chromium = launch_chromium(
            _find_browser(),
            headless=True,
            timeout=25.0,
            extra_args=["--no-sandbox", "--disable-dev-shm-usage", self.fixture_url],
        )
        try:
            _wait_for_page(self.chromium.port, self.fixture_url)
        except Exception:
            self.chromium.close()
            self.server.shutdown()
            self.server.server_close()
            self._tmp.cleanup()
            raise

    def tearDown(self) -> None:
        self.chromium.close()
        self.server.shutdown()
        self.server.server_close()
        os.environ.clear()
        os.environ.update(self._saved_env)
        self._tmp.cleanup()

    def test_browser_scope_over_real_chromium_cdp(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        env["SAVVY_MODE"] = "live"
        env["SAVVY_MCP_STATE_DIR"] = str(self.state_dir)
        env["SAVVY_CDP_URL"] = f"http://127.0.0.1:{self.chromium.port}"
        env.pop("SAVVY_CDP_ALLOW_REMOTE", None)
        reqs = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            _call("savvy_screenshot", {"scope": "browser"}, 2),
            _call("savvy_read_screen", {"scope": "browser"}, 3),
            _call("savvy_observe", {"scope": "browser"}, 4),
        ]) + "\n"
        proc = subprocess.run(
            [sys.executable, "-m", "savvy.cli", "mcp"],
            input=reqs, text=True, capture_output=True, env=env, timeout=90,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        replies = {
            r["id"]: r for r in (json.loads(line) for line in proc.stdout.splitlines() if line.strip())
        }

        # savvy_screenshot: real PNG artifact + MCP ImageContent + signed receipt
        shot_res = replies[2]["result"]
        self.assertFalse(shot_res.get("isError", False), shot_res)
        content = shot_res["content"]
        self.assertEqual(len(content), 2)
        self.assertEqual(content[0]["type"], "text")
        self.assertEqual(content[1]["type"], "image")
        self.assertEqual(content[1]["mimeType"], "image/png")
        meta = json.loads(content[0]["text"])
        self.assertEqual(meta["mode"], "live")
        self.assertEqual(meta["scope"], "browser")
        self.assertEqual(meta["platform"], "chromium-cdp")
        self.assertGreater(meta["width"], 0)
        self.assertGreater(meta["height"], 0)
        self.assertEqual(
            meta["page_url_sha256"],
            hashlib.sha256(self.fixture_url.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(meta["page_title"], FIXTURE_TITLE)
        self.assertTrue(meta["browser_name"])
        self.assertTrue(meta["image_inline"])
        artifact_path = Path(meta["artifact_path"])
        self.assertTrue(artifact_path.is_file())
        self.assertEqual(artifact_path.parent, self.state_dir / "artifacts")
        png_bytes = artifact_path.read_bytes()
        self.assertTrue(png_bytes.startswith(_PNG_MAGIC))
        self.assertEqual(len(png_bytes), meta["artifact_size"])
        self.assertEqual(hashlib.sha256(png_bytes).hexdigest(), meta["artifact_sha256"])
        self.assertEqual(base64.b64decode(content[1]["data"]), png_bytes)

        # savvy_read_screen and savvy_observe: live title/URL + interactive DOM/AX
        for rid, expected_tool in ((3, "savvy_read_screen"), (4, "savvy_observe")):
            res = replies[rid]["result"]
            self.assertFalse(res.get("isError", False), res)
            body = json.loads(res["content"][0]["text"])
            self.assertEqual(body["tool_name"], expected_tool)
            self.assertEqual(body["mode"], "live")
            self.assertEqual(body["scope"], "browser")
            self.assertEqual(body["url"], self.fixture_url)
            self.assertEqual(body["title"], FIXTURE_TITLE)
            self.assertEqual(body["heading"], FIXTURE_TITLE)
            self.assertGreaterEqual(body["counts"]["interactive"], 3)
            self.assertGreaterEqual(body["counts"]["links"], 1)
            self.assertGreaterEqual(body["counts"]["buttons"], 1)
            self.assertGreaterEqual(body["counts"]["inputs"], 1)
            self.assertGreater(body["accessibility"]["nodes"], 0)
            self.assertTrue(body["receipt_hash"])
            by_name = {el["name"]: el for el in body["interactive"]}
            button = by_name["Press Me"]
            self.assertEqual(button["tag"], "button")
            self.assertTrue(button["visible"])
            self.assertGreater(button["bbox"]["width"], 0)
            self.assertGreater(button["bbox"]["height"], 0)
            field = by_name["Savvy name"]
            self.assertEqual(field["tag"], "input")
            self.assertTrue(field["visible"])
            self.assertNotIn("value", field)
            self.assertIn("http", str(body["interactive"]).lower() + body["url"])

        # Offline Ed25519 receipt verification, metadata only, no pixels/DOM text
        receipts_path = Path(meta["receipt_path"])
        pub_hex = Path(meta["receipt_public_key_path"]).read_text(encoding="utf-8").strip()
        ok, errors = verify_v1(receipts_path, pub_hex)
        self.assertTrue(ok, errors)
        receipts_text = receipts_path.read_text(encoding="utf-8")
        lines = [json.loads(line) for line in receipts_text.splitlines() if line.strip()]
        self.assertEqual(
            [line["kind"] for line in lines],
            ["mcp.capture", "mcp.read_screen", "mcp.observe"],
        )
        self.assertNotIn(content[1]["data"][:32], receipts_text)
        self.assertNotIn("Press Me", receipts_text)
        self.assertNotIn("Savvy name", receipts_text)
        for line in lines:
            self.assertTrue(str(line["payload"].get("page_url_sha256", "")))
            lowered = json.dumps(line["payload"]).lower()
            self.assertNotIn("cookie", lowered)


if __name__ == "__main__":
    unittest.main()
