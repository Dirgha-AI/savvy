"""Task HTTP API tests: loopback binding, token auth, limits, verbs, SSE."""
import http.client
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.receipts import verify  # noqa: E402
from savvy.task_http import (  # noqa: E402
    MAX_REQUEST_BYTES,
    TaskHttpClient,
    TaskHttpError,
    TaskServer,
    TokenFileError,
    TokenAuth,
    TransportError,
    write_token_file,
)
from savvy.task_service import TaskService, TaskError  # noqa: E402

TOKEN = "test-token-0123456789abcdef"


class FakeAdapter:
    def __init__(self, capture_bytes: bytes | None = None) -> None:
        self.calls = []
        self.capture_bytes = capture_bytes

    def execute(self, action, context, *, approved=False):
        self.calls.append((action.kind, action.text, approved))
        return {"status": "executed", "reason": "fake"}

    def capture(self, context):
        if self.capture_bytes is None:
            raise TaskError("screenshot_unsupported: no fake image")
        return self.capture_bytes


def _request(url: str, *, method: str = "GET", body: bytes | None = None,
             token: str | None = TOKEN, headers: dict | None = None):
    req_headers = dict(headers or {})
    if token is not None:
        req_headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        req_headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            raw = response.read()
            return response.status, json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            payload = {}
        return exc.code, payload


class TokenFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_write_token_file_is_0600_and_loads(self):
        path = self.dir / "token"
        token = write_token_file(path)
        # Windows has no POSIX mode bits; _read_token_file skips the mode
        # check there on purpose, so only assert 0600 where it is meaningful.
        if os.name == "posix":
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        auth = TokenAuth(path)
        self.assertTrue(auth.verify_headers({"Authorization": f"Bearer {token}"}))
        self.assertTrue(auth.verify_headers({"X-Savvy-Token": token}))
        self.assertFalse(auth.verify_headers({"Authorization": "Bearer wrong"}))
        self.assertFalse(auth.verify_headers({}))
        self.assertFalse(auth.verify_headers({"Authorization": "Basic abc"}))

    def test_missing_empty_bad_mode_and_symlink_rejected(self):
        missing = self.dir / "missing"
        with self.assertRaises(TokenFileError):
            TokenAuth(missing)

        loose = self.dir / "loose"
        loose.write_text(TOKEN + "\n", encoding="utf-8")
        os.chmod(loose, 0o644)
        # Mode-bit and symlink rejection are POSIX-only behaviours: Windows
        # reports a synthetic mode and has no O_NOFOLLOW.
        if os.name == "posix":
            with self.assertRaises(TokenFileError) as ctx:
                TokenAuth(loose)
            self.assertEqual(ctx.exception.code, "invalid_token_file")

        empty = self.dir / "empty"
        empty.write_text("  \n", encoding="utf-8")
        os.chmod(empty, 0o600)
        with self.assertRaises(TokenFileError):
            TokenAuth(empty)

        if os.name == "posix":
            target = self.dir / "real"
            write_token_file(target, TOKEN)
            link = self.dir / "link"
            os.symlink(target, link)
            with self.assertRaises(TokenFileError):
                TokenAuth(link)

    def test_token_file_lost_or_loosened_after_start_fails_closed(self):
        path = self.dir / "token"
        write_token_file(path, TOKEN)
        auth = TokenAuth(path)
        self.assertTrue(auth.verify_headers({"Authorization": f"Bearer {TOKEN}"}))
        if os.name == "posix":  # chmod is not enforced on Windows
            os.chmod(path, 0o644)
            self.assertFalse(auth.verify_headers({"Authorization": f"Bearer {TOKEN}"}))
            os.chmod(path, 0o600)
            self.assertTrue(auth.verify_headers({"Authorization": f"Bearer {TOKEN}"}))
        path.unlink()
        self.assertFalse(auth.verify_headers({"Authorization": f"Bearer {TOKEN}"}))


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.token_file = self.dir / "token"
        write_token_file(self.token_file, TOKEN)
        self.adapter = FakeAdapter(capture_bytes=b"\x89PNG\r\n\x1a\nfake")
        self.service = TaskService(self.dir / "state", adapter=self.adapter)
        self.addCleanup(self.service.close)
        self.server = TaskServer(self.service, self.token_file, port=0).start()
        self.addCleanup(self.server.stop)

    def test_binds_loopback_only(self):
        self.assertEqual(self.server.host, "127.0.0.1")
        self.assertTrue(self.server.url.startswith("http://127.0.0.1:"))
        for bad in ("0.0.0.0", "::", "::1", "192.168.1.10", "example.com", ""):
            with self.assertRaises(ValueError):
                TaskServer(self.service, self.token_file, host=bad, port=0)
        # "localhost" is normalized to literal loopback.
        srv = TaskServer(self.service, self.token_file, host="localhost", port=0).start()
        try:
            self.assertEqual(srv.host, "127.0.0.1")
        finally:
            srv.stop()

    def test_server_refuses_missing_or_unsafe_token_file(self):
        missing = self.dir / "nope"
        with self.assertRaises(TokenFileError):
            TaskServer(self.service, missing, port=0)
        loose = self.dir / "loose"
        loose.write_text(TOKEN, encoding="utf-8")
        os.chmod(loose, 0o666)
        if os.name == "posix":  # Windows has no POSIX mode bits to enforce
            with self.assertRaises(TokenFileError):
                TaskServer(self.service, loose, port=0)

    def test_auth_failures_and_success(self):
        url = self.server.url + "/task/status"
        for token in (None, "wrong", "Bearer", ""):
            status, payload = _request(url, token=token)
            self.assertEqual(status, 401, token)
            self.assertEqual(payload["code"], "unauthorized")
        status, payload = _request(
            url, token=None, headers={"Authorization": "Basic dXNlcjpwYXNz"}
        )
        self.assertEqual(status, 401)
        status, payload = _request(url, token=TOKEN)
        self.assertEqual(status, 404)  # no tasks yet, but auth succeeded
        self.assertEqual(payload["code"], "task_not_found")

    def test_token_rotation_after_start_denies_old_token(self):
        client = TaskHttpClient(self.server.url, self.token_file)
        write_token_file(self.token_file, "rotated-token-0123456789")
        status, payload = _request(self.server.url + "/task/status", token=TOKEN)
        self.assertEqual(status, 401)
        self.assertEqual(payload["code"], "unauthorized")
        # The client re-reads the token file per request, so it picks up the
        # rotated token and succeeds (there are no tasks -> 404).
        with self.assertRaises(TaskHttpError) as ctx:
            client.status()
        self.assertEqual(ctx.exception.http_status, 404)

    def test_request_limits_and_json_validation(self):
        url = self.server.url + "/task/start"
        big = b'{"goal":"' + b"x" * (MAX_REQUEST_BYTES + 10) + b'"}'
        status, payload = _request(url, method="POST", body=big)
        self.assertEqual(status, 413)
        self.assertEqual(payload["code"], "payload_too_large")
        status, payload = _request(url, method="POST", body=b"{not json")
        self.assertEqual(status, 400)
        self.assertEqual(payload["code"], "invalid_json")
        status, payload = _request(url, method="POST", body=b"[1,2,3]")
        self.assertEqual(status, 400)
        self.assertEqual(payload["code"], "invalid_body")
        status, payload = _request(self.server.url + "/nope")
        self.assertEqual(status, 404)
        status, payload = _request(self.server.url + "/task/pause", method="GET")
        self.assertEqual(status, 405)
        status, payload = _request(self.server.url + "/task/status", method="PUT")
        self.assertEqual(status, 405)

    def test_verbs_over_http_and_alias(self):
        client = TaskHttpClient(self.server.url, self.token_file)
        started = client.start("open mail", task_id="http-1")
        self.assertEqual(started["state"], "running")
        self.assertEqual(client.status("http-1")["goal"], "open mail")
        injected = client.inject("type hello", task_id="http-1")
        self.assertEqual(injected["event"]["kind"], "task.injected")
        self.assertEqual(client.pause("http-1")["state"], "paused")
        self.assertEqual(client.resume("http-1")["state"], "running")
        events = client.events("http-1", after=1)
        self.assertEqual([e["seq"] for e in events["events"]], [2, 3, 4])
        self.assertEqual([e["kind"] for e in events["events"]],
                         ["task.injected", "task.paused", "task.resumed"])
        stopped = client.stop("http-1")
        self.assertEqual(stopped["state"], "stopped")
        # /v1/task alias and POST status also work.
        status, payload = _request(self.server.url + "/v1/task/status?task_id=http-1")
        self.assertEqual(status, 200)
        self.assertEqual(payload["state"], "stopped")
        status, payload = _request(
            self.server.url + "/task/status", method="POST",
            body=json.dumps({"task_id": "http-1"}).encode(),
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["state"], "stopped")

    def test_respond_and_screenshots_over_http(self):
        client = TaskHttpClient(self.server.url, self.token_file)
        client.start("ask", task_id="http-2")
        req = self.service.request_input("http-2", "which file?")
        answered = client.respond("report.csv", task_id="http-2", request_id=req)
        self.assertEqual(answered["event"]["kind"], "task.responded")
        with self.assertRaises(TaskHttpError) as ctx:
            client.respond("again", task_id="http-2", request_id=req)
        self.assertEqual(ctx.exception.code, "request_already_answered")
        with self.assertRaises(TaskHttpError) as ctx:
            client.respond("x", task_id="http-2", request_id="req-99")
        self.assertEqual(ctx.exception.code, "unknown_request")

        captured = client.capture_screenshot("http-2", name="shot-1")
        self.assertEqual(captured["artifact_kind"], "screenshot")
        listing = client.screenshots("http-2")
        self.assertEqual(len(listing["screenshots"]), 1)
        self.assertEqual(listing["screenshots"][0]["sha256"],
                         captured["artifact_sha256"])
        ok, detail = verify(self.service.receipts_path)
        self.assertTrue(ok, detail)

    def test_screenshot_verb_unsupported_returns_501(self):
        # The default service adapter is the dry-run actuator (no capture
        # backend), so screenshot capture fails closed with a clear code.
        service = TaskService(self.dir / "state2")
        self.addCleanup(service.close)
        with TaskServer(service, self.token_file, port=0) as server:
            client = TaskHttpClient(server.url, self.token_file)
            client.start("g", task_id="s-http")
            with self.assertRaises(TaskHttpError) as ctx:
                client.capture_screenshot("s-http")
            self.assertEqual(ctx.exception.code, "screenshot_unsupported")
            self.assertEqual(ctx.exception.http_status, 501)
            self.assertEqual(client.screenshots("s-http")["screenshots"], [])

    def test_approval_decision_is_idempotent_over_http(self):
        client = TaskHttpClient(self.server.url, self.token_file)
        client.start("g", task_id="http-decide")
        action = {"kind": "click", "text": "save", "target": "save-button"}
        first = client.decide_approval(
            "ap-http-decide", "approved", action=action,
            task_id="http-decide", actor="operator-http",
        )
        replay = client.decide_approval(
            "ap-http-decide", "approved", action=action,
            task_id="http-decide", actor="operator-http",
        )
        self.assertEqual(replay, first)
        self.assertEqual(first["decision"], "approved")
        self.assertEqual(first["actor"], "operator-http")
        with self.assertRaises(TaskHttpError) as ctx:
            client.decide_approval(
                "ap-http-decide", "approved",
                action={"kind": "click", "text": "delete", "target": "save-button"},
                task_id="http-decide", actor="operator-http",
            )
        self.assertEqual(ctx.exception.code, "approval_denied")

    def test_approval_gating_over_http(self):
        client = TaskHttpClient(self.server.url, self.token_file)
        client.start("g", task_id="http-3")
        action = {"kind": "click", "text": "save", "target": "save-button"}
        with self.assertRaises(TaskHttpError) as ctx:
            client.submit_action(action, task_id="http-3")
        self.assertEqual(ctx.exception.http_status, 409)
        self.assertEqual(ctx.exception.code, "approval_required")
        self.assertEqual(self.adapter.calls, [])
        issued = client.issue_approval(action, task_id="http-3")
        ran = client.submit_action(
            action, task_id="http-3", approval_id=issued["approval_id"]
        )
        self.assertEqual(ran["status"], "executed")
        with self.assertRaises(TaskHttpError) as ctx:
            client.submit_action(
                action, task_id="http-3", approval_id=issued["approval_id"]
            )
        self.assertEqual(ctx.exception.http_status, 403)
        self.assertEqual(ctx.exception.code, "approval_denied")
        destructive = {"kind": "click", "text": "delete all files", "target": "button"}
        with self.assertRaises(TaskHttpError) as ctx:
            client.submit_action(destructive, task_id="http-3")
        self.assertEqual(ctx.exception.code, "approval_required")
        with self.assertRaises(TaskHttpError) as ctx:
            client.issue_approval(
                {"kind": "script", "text": "sudo rm -rf /"}, task_id="http-3"
            )
        self.assertEqual(ctx.exception.code, "gate_block")

    def test_sse_stream_ordering(self):
        client = TaskHttpClient(self.server.url, self.token_file)
        client.start("stream", task_id="sse-1")
        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=5)
        try:
            conn.request(
                "GET",
                "/task/events/stream?task_id=sse-1&after=1",
                headers={"Authorization": f"Bearer {TOKEN}"},
            )
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertIn("text/event-stream", response.getheader("Content-Type", ""))
            client.inject("one", task_id="sse-1")
            client.pause("sse-1")
            client.resume("sse-1")
            client.stop("sse-1")
            received = []
            while len(received) < 4:
                frame = []
                while True:
                    line = response.readline()
                    if not line:
                        break
                    text = line.decode("utf-8").rstrip("\r\n")
                    if text == "":
                        break
                    frame.append(text)
                if not frame:
                    break
                fields = {}
                for text in frame:
                    if text.startswith(":"):
                        continue
                    key, _, value = text.partition(":")
                    fields[key] = value.strip()
                data = json.loads(fields["data"])
                received.append((int(fields["id"]), fields["event"], data))
            self.assertEqual([item[0] for item in received], [2, 3, 4, 5])
            self.assertEqual([item[1] for item in received],
                             ["task.injected", "task.paused",
                              "task.resumed", "task.stopped"])
            for seq, event, data in received:
                self.assertEqual(data["seq"], seq)
                self.assertEqual(data["kind"], event)
                self.assertEqual(data["task_id"], "sse-1")
        finally:
            conn.close()

    def test_http_client_refuses_non_loopback_url(self):
        with self.assertRaises(ValueError):
            TaskHttpClient("http://example.com:8080", self.token_file)
        with self.assertRaises(ValueError):
            TaskHttpClient("http://user:pass@127.0.0.1:8080", self.token_file)
        with self.assertRaises(TokenFileError):
            TaskHttpClient("http://127.0.0.1:8080", self.dir / "missing-token")


class SourceHygieneTests(unittest.TestCase):
    def test_task_modules_do_not_use_a_shell(self):
        root = Path(__file__).resolve().parents[1] / "src" / "savvy"
        for name in ("task_service.py", "task_http.py", "task_cli.py"):
            text = (root / name).read_text(encoding="utf-8")
            self.assertNotIn("import subprocess", text, name)
            self.assertNotIn("os.system(", text, name)
            self.assertNotIn("os.popen(", text, name)
            self.assertNotIn("shell=True", text, name)


if __name__ == "__main__":
    unittest.main()
