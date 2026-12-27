"""blood-browser optional backend tests: discovery, launch, page target, live smoke.

Unit tests use a fake binary script and a loopback HTTP server, so CI needs no
real blood-browser binary. The live smoke test skips itself when the binary is
absent.
"""
import json
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.browser_blood import (  # noqa: E402
    BloodBrowserProcess,
    find_blood_browser,
    launch_blood_browser,
)
from savvy.browser_cdp import CdpError, CdpTransport  # noqa: E402
from savvy.browser_dom import DomDriver  # noqa: E402


class FakeProcess:
    def __init__(self, poll_value=None):
        self.args = None
        self.poll_value = poll_value
        self.terminated = False
        self.killed = False
        self.wait_timeouts = []

    def poll(self):
        return self.poll_value

    def terminate(self):
        self.terminated = True
        self.poll_value = 0

    def kill(self):
        self.killed = True
        self.poll_value = -9

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        return self.poll_value


class LoopbackServer(ThreadingHTTPServer):
    """ThreadingHTTPServer without the reverse-DNS lookup in server_bind."""

    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


class FakeCdpServer:
    """Loopback HTTP server answering /json/version and /json/new."""

    def __init__(self, new_status=200, new_body=None):
        self.requests = []
        self.new_status = new_status
        self.new_body = new_body
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, status, body):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                outer.requests.append(("GET", self.path))
                if self.path == "/json/version":
                    self._reply(200, json.dumps({
                        "Browser": "Chrome/151.0.0.0",
                        "Protocol-Version": "1.3",
                    }).encode())
                else:
                    self._reply(404, b"{}")

            def do_PUT(self):
                outer.requests.append(("PUT", self.path))
                if not self.path.startswith("/json/new"):
                    self._reply(404, b"{}")
                    return
                if outer.new_body is not None:
                    body = outer.new_body
                else:
                    body = json.dumps({
                        "id": "PAGE1",
                        "type": "page",
                        "url": "about:blank",
                        "webSocketDebuggerUrl": (
                            f"ws://127.0.0.1:{outer.port}/devtools/page/PAGE1"
                        ),
                    }).encode()
                self._reply(outer.new_status, body)

        self.server = LoopbackServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


FAKE_BINARY = '''\
import json
import os
import socketserver
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class LoopbackServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port

args = sys.argv[1:]
port = 0
for index, arg in enumerate(args):
    if arg == "--port" and index + 1 < len(args):
        port = int(args[index + 1])
    elif arg.startswith("--port="):
        port = int(arg.split("=", 1)[1])

log_path = os.environ.get("FAKE_BLOOD_LOG")
args_path = os.environ.get("FAKE_BLOOD_ARGS")

if args_path:
    with open(args_path, "w", encoding="utf-8") as handle:
        json.dump(args, handle)

def log(method, path):
    if log_path:
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps([method, path]) + "\\n")

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        log("GET", self.path)
        if self.path == "/json/version":
            self.reply(200, {"Browser": "Chrome/151.0.0.0", "Protocol-Version": "1.3"})
        elif self.path == "/json/list":
            self.reply(200, [])
        else:
            self.reply(404, {})

    def do_PUT(self):
        log("PUT", self.path)
        if self.path.startswith("/json/new"):
            self.reply(200, {
                "id": "PAGE1",
                "type": "page",
                "url": "about:blank",
                "webSocketDebuggerUrl": "ws://127.0.0.1:%d/devtools/page/PAGE1" % port,
            })
        else:
            self.reply(404, {})

LoopbackServer(("127.0.0.1", port), Handler).serve_forever()
'''


class FindBloodBrowserTests(unittest.TestCase):
    def test_env_override_wins(self):
        with mock.patch.dict(os.environ, {"SAVVY_BLOOD_BROWSER": "/custom/blood-browser"}, clear=False), \
                mock.patch("savvy.browser_blood.os.path.isfile",
                           side_effect=lambda path: path == "/custom/blood-browser"), \
                mock.patch("savvy.browser_blood.os.access", return_value=True):
            self.assertEqual(find_blood_browser(), "/custom/blood-browser")

    def test_path_lookup_when_no_override(self):
        with mock.patch.dict(os.environ, {"SAVVY_BLOOD_BROWSER": ""}, clear=False), \
                mock.patch("savvy.browser_blood.shutil.which",
                           side_effect=lambda name: "/usr/bin/blood-browser"
                           if name == "blood-browser" else None):
            self.assertEqual(find_blood_browser(), "/usr/bin/blood-browser")

    def test_common_install_path_found_when_not_on_path(self):
        expected = os.path.expanduser("~/.local/bin/blood-browser")
        with mock.patch.dict(os.environ, {"SAVVY_BLOOD_BROWSER": ""}, clear=False), \
                mock.patch("savvy.browser_blood.shutil.which", return_value=None), \
                mock.patch("savvy.browser_blood.os.path.isfile",
                           side_effect=lambda path: path == expected), \
                mock.patch("savvy.browser_blood.os.access", return_value=True):
            self.assertEqual(find_blood_browser(), expected)

    def test_missing_binary_returns_none(self):
        with mock.patch.dict(os.environ, {"SAVVY_BLOOD_BROWSER": ""}, clear=False), \
                mock.patch("savvy.browser_blood.shutil.which", return_value=None), \
                mock.patch("savvy.browser_blood.os.path.isfile", return_value=False):
            self.assertIsNone(find_blood_browser())

    def test_unusable_override_returns_none(self):
        with mock.patch.dict(os.environ, {"SAVVY_BLOOD_BROWSER": "/missing/blood-browser"}, clear=False), \
                mock.patch("savvy.browser_blood.os.path.isfile", return_value=False), \
                mock.patch("savvy.browser_blood.shutil.which",
                           side_effect=lambda name: "/usr/bin/blood-browser"
                           if name == "blood-browser" else None):
            self.assertIsNone(find_blood_browser())


class LaunchBloodBrowserTests(unittest.TestCase):
    def test_launch_with_fake_binary_creates_page_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "blood-browser.py"
            script.write_text(FAKE_BINARY, encoding="utf-8")
            args_path = Path(tmp) / "args.json"
            log_path = Path(tmp) / "requests.jsonl"
            env = {
                "FAKE_BLOOD_ARGS": str(args_path),
                "FAKE_BLOOD_LOG": str(log_path),
            }

            def python_popen(args, **kwargs):
                return subprocess.Popen([sys.executable, *args], **kwargs)

            with mock.patch.dict(os.environ, env, clear=False):
                launched = launch_blood_browser(
                    binary=str(script), timeout=20.0, popen=python_popen)
                try:
                    self.assertIsInstance(launched, BloodBrowserProcess)
                    self.assertFalse(launched.closed)
                    self.assertEqual(launched.binary, str(script))
                    self.assertTrue(1 <= launched.port <= 65535)
                    self.assertEqual(
                        json.loads(args_path.read_text(encoding="utf-8")),
                        ["serve", "--cdp", "--port", str(launched.port)],
                    )
                    requests = [
                        tuple(json.loads(line))
                        for line in log_path.read_text(encoding="utf-8").splitlines()
                    ]
                    self.assertIn(("GET", "/json/version"), requests)
                    self.assertIn(("PUT", "/json/new?url=about:blank"), requests)
                finally:
                    launched.close()
                self.assertTrue(launched.closed)
                self.assertIsNotNone(launched.process.poll())
                launched.close()  # idempotent

    def test_launch_uses_injected_popen_and_probe(self):
        server = FakeCdpServer()
        self.addCleanup(server.close)
        proc = FakeProcess()
        seen = {}

        def popen(args, **kwargs):
            seen["args"] = args
            seen["kwargs"] = kwargs
            return proc

        launched = launch_blood_browser(
            binary="/usr/bin/blood-browser", port=server.port, timeout=1.0,
            popen=popen, probe=lambda port: True, sleep=lambda _: None)
        self.assertEqual(seen["args"],
                         ["/usr/bin/blood-browser", "serve", "--cdp",
                          "--port", str(server.port)])
        self.assertEqual(seen["kwargs"]["stdin"], subprocess.DEVNULL)
        self.assertEqual(seen["kwargs"]["stdout"], subprocess.DEVNULL)
        self.assertEqual(seen["kwargs"]["stderr"], subprocess.DEVNULL)
        if os.name != "nt":
            self.assertTrue(seen["kwargs"]["start_new_session"])
        self.assertIn(("PUT", "/json/new?url=about:blank"), server.requests)
        self.assertFalse(proc.terminated)
        launched.close()
        self.assertTrue(proc.terminated)

    def test_default_probe_waits_for_json_version(self):
        server = FakeCdpServer()
        self.addCleanup(server.close)
        proc = FakeProcess()
        launched = launch_blood_browser(
            binary="/usr/bin/blood-browser", port=server.port, timeout=1.0,
            popen=lambda args, **kwargs: proc, sleep=lambda _: None)
        self.assertIn(("GET", "/json/version"), server.requests)
        self.assertIn(("PUT", "/json/new?url=about:blank"), server.requests)
        launched.close()

    def test_context_manager_closes_child(self):
        server = FakeCdpServer()
        self.addCleanup(server.close)
        proc = FakeProcess()
        with launch_blood_browser(
                binary="/usr/bin/blood-browser", port=server.port, timeout=1.0,
                popen=lambda args, **kwargs: proc,
                probe=lambda port: True, sleep=lambda _: None) as launched:
            self.assertFalse(launched.closed)
            self.assertEqual(launched.port, server.port)
        self.assertTrue(launched.closed)
        self.assertTrue(proc.terminated)

    def test_launch_timeout_stops_child(self):
        proc = FakeProcess(poll_value=None)
        ticks = iter([0.0, 0.0, 1.0, 2.0])
        with self.assertRaises(CdpError) as caught:
            launch_blood_browser(
                binary="/usr/bin/blood-browser", port=9222, timeout=0.05,
                popen=lambda args, **kwargs: proc,
                probe=lambda port: False,
                sleep=lambda _: None,
                monotonic=lambda: next(ticks, 99.0))
        self.assertEqual(caught.exception.method, "launch")
        self.assertIn("within", str(caught.exception))
        self.assertTrue(proc.terminated)

    def test_launch_child_exit_is_reported(self):
        proc = FakeProcess(poll_value=3)
        with self.assertRaises(CdpError) as caught:
            launch_blood_browser(
                binary="/usr/bin/blood-browser", port=9222, timeout=1.0,
                popen=lambda args, **kwargs: proc,
                probe=lambda port: True, sleep=lambda _: None)
        self.assertEqual(caught.exception.method, "launch")
        self.assertIn("exited with code 3", str(caught.exception))

    def test_page_target_failure_stops_child(self):
        server = FakeCdpServer(new_status=500, new_body=b"{}")
        self.addCleanup(server.close)
        proc = FakeProcess()
        with self.assertRaises(CdpError) as caught:
            launch_blood_browser(
                binary="/usr/bin/blood-browser", port=server.port, timeout=1.0,
                popen=lambda args, **kwargs: proc,
                probe=lambda port: True, sleep=lambda _: None)
        self.assertEqual(caught.exception.method, "launch")
        self.assertIn("HTTP 500", str(caught.exception))
        self.assertTrue(proc.terminated)

    def test_page_target_empty_body_is_failure(self):
        server = FakeCdpServer(new_body=b"")
        self.addCleanup(server.close)
        proc = FakeProcess()
        with self.assertRaises(CdpError) as caught:
            launch_blood_browser(
                binary="/usr/bin/blood-browser", port=server.port, timeout=1.0,
                popen=lambda args, **kwargs: proc,
                probe=lambda port: True, sleep=lambda _: None)
        self.assertEqual(caught.exception.method, "launch")
        self.assertIn("invalid JSON", str(caught.exception))
        self.assertTrue(proc.terminated)

    def test_page_target_without_websocket_url_is_failure(self):
        server = FakeCdpServer(new_body=b'{"type": "page"}')
        self.addCleanup(server.close)
        proc = FakeProcess()
        with self.assertRaises(CdpError) as caught:
            launch_blood_browser(
                binary="/usr/bin/blood-browser", port=server.port, timeout=1.0,
                popen=lambda args, **kwargs: proc,
                probe=lambda port: True, sleep=lambda _: None)
        self.assertEqual(caught.exception.method, "launch")
        self.assertIn("no page target", str(caught.exception))
        self.assertTrue(proc.terminated)

    def test_launch_missing_binary_is_honest(self):
        with mock.patch.dict(os.environ, {"SAVVY_BLOOD_BROWSER": ""}, clear=False), \
                mock.patch("savvy.browser_blood.find_blood_browser", return_value=None):
            with self.assertRaises(CdpError) as caught:
                launch_blood_browser(timeout=0.1)
        self.assertEqual(caught.exception.method, "launch")
        self.assertIn("no blood-browser binary found", str(caught.exception))
        self.assertIn("SAVVY_BLOOD_BROWSER", str(caught.exception))

    def test_launch_reports_unusable_override(self):
        with mock.patch.dict(os.environ, {"SAVVY_BLOOD_BROWSER": "/missing/blood-browser"}, clear=False), \
                mock.patch("savvy.browser_blood.os.path.isfile", return_value=False):
            with self.assertRaises(CdpError) as caught:
                launch_blood_browser(timeout=0.1)
        self.assertEqual(caught.exception.method, "launch")
        self.assertIn("SAVVY_BLOOD_BROWSER", str(caught.exception))
        self.assertIn("/missing/blood-browser", str(caught.exception))

    def test_launch_rejects_non_positive_timeout(self):
        with self.assertRaises(CdpError) as caught:
            launch_blood_browser(binary="/usr/bin/blood-browser", timeout=0)
        self.assertEqual(caught.exception.method, "launch")
        self.assertIn("timeout must be positive", str(caught.exception))

    def test_launch_rejects_bad_port(self):
        for bad in (70000, -1, True, False, 0.0):
            with self.subTest(port=bad):
                with self.assertRaises(CdpError) as caught:
                    launch_blood_browser(
                        binary="/usr/bin/blood-browser", port=bad, timeout=1.0)
                self.assertEqual(caught.exception.method, "launch")
                self.assertIn("port must be 1..65535", str(caught.exception))

    def test_keyboard_interrupt_during_wait_stops_child(self):
        proc = FakeProcess(poll_value=None)

        def interrupt(_):
            raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            launch_blood_browser(
                binary="/usr/bin/blood-browser", port=9222, timeout=10.0,
                popen=lambda args, **kwargs: proc,
                probe=lambda port: False,
                sleep=interrupt)
        self.assertTrue(proc.terminated)

    def test_keyboard_interrupt_during_page_target_stops_child(self):
        proc = FakeProcess(poll_value=None)
        with mock.patch("savvy.browser_blood._create_page_target",
                        side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                launch_blood_browser(
                    binary="/usr/bin/blood-browser", port=9222, timeout=1.0,
                    popen=lambda args, **kwargs: proc,
                    probe=lambda port: True, sleep=lambda _: None)
        self.assertTrue(proc.terminated)

    def test_page_target_timeout_uses_remaining_budget(self):
        proc = FakeProcess()
        seen = {}

        def create(port, timeout=2.0):
            seen["timeout"] = timeout

        ticks = iter([0.0, 9.9])
        with mock.patch("savvy.browser_blood._create_page_target", side_effect=create):
            launched = launch_blood_browser(
                binary="/usr/bin/blood-browser", port=9222, timeout=10.0,
                popen=lambda args, **kwargs: proc,
                probe=lambda port: True, sleep=lambda _: None,
                monotonic=lambda: next(ticks, 99.0))
        self.assertEqual(seen["timeout"], 0.5)
        launched.close()

    def test_launch_popen_failure_raises_cdp_error(self):
        def popen(args, **kwargs):
            raise OSError("no such file")

        with self.assertRaises(CdpError) as caught:
            launch_blood_browser(
                binary="/missing/blood-browser", port=9222, timeout=1.0,
                popen=popen)
        self.assertEqual(caught.exception.method, "launch")
        self.assertIn("failed to start", str(caught.exception))


@unittest.skipUnless(find_blood_browser(), "blood-browser binary not installed")
class LiveBloodBrowserSmokeTests(unittest.TestCase):
    def test_launch_and_drive_dom(self):
        with launch_blood_browser(timeout=10.0) as proc:
            cdp = CdpTransport(port=proc.port)
            try:
                dom = DomDriver(cdp)
                cdp.call("navigate", {"url": (
                    "data:text/html,<title>hi</title>"
                    "<button id=b onclick=\"document.title='clicked:Ada'\">Click</button>"
                    "<input id=i aria-label='Name'>"
                )})
                elements = dom.snapshot()
                self.assertEqual([e["role"] for e in elements],
                                 ["button", "textbox"])
                dom.fill(2, "Ada")
                value = cdp.send_cdp(
                    "Runtime.evaluate",
                    {"expression": "document.getElementById('i').value",
                     "returnByValue": True},
                )
                self.assertEqual(value["result"]["value"], "Ada")
                dom.click(1)
                title = cdp.send_cdp(
                    "Runtime.evaluate",
                    {"expression": "document.title", "returnByValue": True},
                )
                self.assertEqual(title["result"]["value"], "clicked:Ada")
                a11y = cdp.call("a11y_snapshot", {})
                self.assertTrue(a11y.get("elements"))
                shot = cdp.call("screenshot", {})
                self.assertTrue(shot.get("data"))
            finally:
                cdp.close()


if __name__ == "__main__":
    unittest.main()
