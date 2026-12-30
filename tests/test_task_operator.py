"""Operator view mounted on the loopback task HTTP server: auth, frames, lease, gated inject."""
from __future__ import annotations

import http.client
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.operator_view import OperatorView  # noqa: E402
from savvy.receipts import verify  # noqa: E402
from savvy.task_http import (  # noqa: E402
    TaskHttpClient,
    TaskHttpError,
    TaskServer,
    write_token_file,
)
from savvy.task_service import TaskService  # noqa: E402

TOKEN = "test-op-token"
FRAME = b"\x89PNG\r\n\x1a\nfake-frame"


def _request(url: str, *, method: str = "GET", body: bytes | None = None,
             token: str | None = TOKEN):
    headers = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            raw = response.read()
            return response.status, json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            payload = {}
        return exc.code, payload


class OperatorHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.token_file = self.dir / "token"
        write_token_file(self.token_file, TOKEN)
        self.service = TaskService(self.dir / "state")
        self.addCleanup(self.service.close)
        self.view = OperatorView(
            capture=lambda w, h: FRAME, receipts=self.service.receipts)
        self.server = TaskServer(
            self.service, self.token_file, port=0, operator_view=self.view
        ).start()
        self.addCleanup(self.server.stop)
        self.client = TaskHttpClient(self.server.url, self.token_file)

    def test_operator_routes_require_token_auth(self):
        for path, method in (
            ("/task/operator/status", "GET"),
            ("/task/operator/events", "GET"),
            ("/task/operator/stream", "GET"),
            ("/task/operator/frame", "POST"),
            ("/task/operator/acquire", "POST"),
            ("/task/operator/heartbeat", "POST"),
            ("/task/operator/release", "POST"),
            ("/task/operator/inject", "POST"),
        ):
            body = b"{}" if method == "POST" else None
            status, payload = _request(self.server.url + path, method=method,
                                       body=body, token=None)
            self.assertEqual(status, 401, path)
            self.assertEqual(payload["code"], "unauthorized")
            status, _ = _request(self.server.url + path, method=method,
                                 body=body, token="wrong")
            self.assertEqual(status, 401, path)

    def test_frame_events_and_sse_stream(self):
        status, grabbed = _request(
            self.server.url + "/task/operator/frame", method="POST",
            body=json.dumps({"width": 8, "height": 4}).encode())
        self.assertEqual(status, 200)
        self.assertEqual(grabbed["frame"]["seq"], 0)
        self.assertEqual(grabbed["frame"]["width"], 8)
        self.assertEqual(grabbed["frame"]["bytes"], len(FRAME))
        self.assertEqual(grabbed["latest_seq"], 0)
        events = self.client.operator_events(after=-1, include_bytes=True)
        self.assertEqual([e["seq"] for e in events["events"]], [0])
        self.assertEqual(events["events"][0]["image_b64"], "iVBORw0KGgpmYWtlLWZyYW1l")

        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=5)
        try:
            conn.request(
                "GET", "/task/operator/stream",
                headers={"Authorization": f"Bearer {TOKEN}",
                         "Last-Event-ID": "0"})
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertIn("text/event-stream", response.getheader("Content-Type", ""))
            self.client.operator_frame(4, 2)
            frame = []
            while True:
                line = response.readline().decode("utf-8")
                if line in ("", "\r\n", "\n"):
                    break
                frame.append(line.rstrip("\r\n"))
            fields = dict((k.strip(), v.strip()) for k, _, v in
                          (item.partition(":") for item in frame if not item.startswith(":")))
            self.assertEqual(fields["event"], "operator.frame")
            self.assertEqual(fields["id"], "1")
            data = json.loads(fields["data"])
            self.assertEqual(data["seq"], 1)
            self.assertNotIn("image_b64", data)
        finally:
            conn.close()

    def test_frame_without_capture_backend_fails_closed_501(self):
        service = TaskService(self.dir / "state2")
        self.addCleanup(service.close)
        with TaskServer(service, self.token_file, port=0) as server:
            status, payload = _request(
                server.url + "/task/operator/frame", method="POST",
                body=json.dumps({"width": 4, "height": 4}).encode())
            self.assertEqual(status, 501)
            self.assertEqual(payload["code"], "frame_capture_failed")
            client = TaskHttpClient(server.url, self.token_file)
            lease = client.operator_acquire("alice")
            self.assertTrue(lease["status"]["active"])
            planned = client.operator_inject(
                lease["lease_id"], {"kind": "click", "target": "ok"})
            self.assertEqual(planned["status"], "planned")

    def test_takeover_lease_lifecycle_and_conflict(self):
        self.assertFalse(self.client.operator_status()["active"])
        acquired = self.client.operator_acquire("alice", ttl_s=30)
        lease_id = acquired["lease_id"]
        self.assertTrue(acquired["status"]["active"])
        self.assertNotIn("alice", json.dumps(acquired))
        with self.assertRaises(TaskHttpError) as ctx:
            self.client.operator_acquire("bob")
        self.assertEqual(ctx.exception.http_status, 409)
        self.assertEqual(ctx.exception.code, "takeover_conflict")
        heartbeat = self.client.operator_heartbeat(lease_id, extend_s=90)
        self.assertTrue(heartbeat["active"])
        released = self.client.operator_release(lease_id)
        self.assertFalse(released["active"])
        with self.assertRaises(TaskHttpError) as ctx:
            self.client.operator_heartbeat(lease_id)
        self.assertEqual(ctx.exception.code, "takeover_required")
        ok, reason = verify(self.service.receipts_path)
        self.assertTrue(ok, reason)

    def test_inject_confirm_needs_approval_and_consumes_token(self):
        lease_id = self.client.operator_acquire("alice")["lease_id"]
        action = {"kind": "api", "text": "send invoice"}
        pending = self.client.operator_inject(lease_id, action)
        self.assertEqual(pending["status"], "needs_approval")
        self.assertEqual(pending["decision"], "confirm")

        issued = self.client.issue_approval(action)
        approval_id = issued["approval_id"]
        with self.assertRaises(TaskHttpError) as ctx:
            self.client.operator_inject(
                lease_id, {"kind": "api", "text": "send invoice to attacker"},
                approval_id=approval_id)
        self.assertEqual(ctx.exception.http_status, 403)
        self.assertEqual(ctx.exception.code, "approval_denied")
        done = self.client.operator_inject(lease_id, action, approval_id=approval_id)
        self.assertEqual(done["status"], "planned")
        self.assertEqual(done["decision"], "confirm")

        # The single-use token is burned after the first dispatch.
        reissued = self.client.issue_approval(action)["approval_id"]
        self.assertEqual(
            self.client.operator_inject(lease_id, action, approval_id=reissued)["status"],
            "planned")
        with self.assertRaises(TaskHttpError) as ctx:
            self.client.operator_inject(lease_id, action, approval_id=reissued)
        self.assertEqual(ctx.exception.code, "approval_denied")
        with self.assertRaises(TaskHttpError) as ctx:
            self.client.operator_inject(
                lease_id, action, approval_id="ap-never-issued")
        self.assertEqual(ctx.exception.http_status, 403)
        self.assertEqual(ctx.exception.code, "approval_denied")

    def test_inject_blocked_action_and_unknown_fields_fail_closed(self):
        lease_id = self.client.operator_acquire("alice")["lease_id"]
        with self.assertRaises(TaskHttpError) as ctx:
            self.client.operator_inject(
                lease_id, {"kind": "script", "text": "rm -rf /"})
        self.assertEqual(ctx.exception.http_status, 403)
        self.assertEqual(ctx.exception.code, "takeover_denied")
        status, payload = _request(
            self.server.url + "/task/operator/inject", method="POST",
            body=json.dumps({"lease_id": lease_id,
                             "action": {"kind": "click", "extra": 1}}).encode())
        self.assertEqual(status, 400)
        self.assertEqual(payload["code"], "operator_error")
        status, payload = _request(
            self.server.url + "/task/operator/acquire", method="GET")
        self.assertEqual(status, 405)
        self.assertEqual(payload["code"], "method_not_allowed")
        with self.assertRaises(TaskHttpError) as ctx:
            self.client.operator_inject("wrong-lease", {"kind": "click"})
        self.assertEqual(ctx.exception.code, "takeover_required")

    def test_events_cursor_validation_and_expired_cursor(self):
        for _ in range(3):
            self.client.operator_frame(4, 4)
        view = OperatorView(capture=lambda w, h: FRAME, max_frames=2)
        with TaskServer(self.service, self.token_file, port=0,
                        operator_view=view) as server:
            client = TaskHttpClient(server.url, self.token_file)
            for _ in range(3):
                client.operator_frame(4, 4)
            with self.assertRaises(TaskHttpError) as ctx:
                client.operator_events(after=-1)
            self.assertEqual(ctx.exception.http_status, 410)
            self.assertEqual(ctx.exception.code, "cursor_expired")
            status, payload = _request(
                server.url + "/task/operator/events?after=-1&limit=200")
            self.assertEqual(status, 410)
            self.assertEqual(payload["code"], "cursor_expired")
            status, payload = _request(
                server.url + "/task/operator/events?after=abc")
            self.assertEqual(status, 400)
            self.assertEqual(payload["code"], "invalid_request")
            status, payload = _request(
                server.url + "/task/operator/stream?after=-1")
            self.assertEqual(status, 410)
            self.assertEqual(payload["code"], "cursor_expired")
            status, payload = _request(
                server.url + "/task/operator/events?after=-1&limit=500")
            self.assertEqual(status, 400)
            self.assertEqual(payload["code"], "operator_error")


if __name__ == "__main__":
    unittest.main()
