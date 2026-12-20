"""NOCA Lite session tests: one session, route templates, fresh state_id,
envelopes with HTTP errors as data, and redacted request summaries."""
import base64
import json
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from savvy.noca_controllers import (  # noqa: E402
    ArtifactStore,
    InvalidPath,
    MutatingRouteDenied,
    RouteCatalog,
    StateIdRequired,
    UnknownRoute,
    validate_path,
)
from savvy.noca_lite import (  # noqa: E402
    InvalidSessionId,
    LiteClient,
    LiteError,
    NoSession,
    SessionExists,
    SessionRunning,
    SessionTerminated,
    StaleStateId,
)
from savvy.noca_state import StateIdTracker, resolve_pattern  # noqa: E402
from savvy.noca_transport import NocaResponse  # noqa: E402

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA"
    "60e6kgAAAABJRU5ErkJggg==")
TINY_PNG_B64 = base64.b64encode(TINY_PNG).decode("ascii")


def make_catalog():
    return RouteCatalog.from_payload({
        "version": 2,
        "tools": [
            {"name": "computer.view", "service": "computer", "method": "GET",
             "path": "/v1/computer/view", "mutating": False, "available": True,
             "description": "Capture a screenshot state"},
            {"name": "computer.click", "service": "computer", "method": "POST",
             "path": "/v1/computer/click", "mutating": True, "available": True,
             "description": "Click at x,y"},
            {"name": "computer.action", "service": "computer", "method": "POST",
             "path": "/v1/computer/actions/{operation_id}", "mutating": True,
             "available": True, "description": "Parameterized action"},
            {"name": "browser.page", "service": "browser", "method": "GET",
             "path": "/v1/browser/page", "mutating": False, "available": True,
             "description": "Current page"},
            {"name": "browser.upload", "service": "browser", "method": "POST",
             "path": "/v1/browser/upload", "mutating": True, "available": False,
             "description": "Unavailable in this deployment"},
        ],
    })


def envelope(body, *, seq=1, status=200, session="fake-session"):
    payload = {
        "session_id": session, "seq": seq, "service": "computer",
        "method": "POST", "path": "/x", "route": "computer.click",
        "mutating": True, "status_code": status, "headers": {}, "body": body,
    }
    return NocaResponse(200, {}, json.dumps(payload).encode("utf-8"))


class FakeTransport:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = list(responses or [])
        self.closed = False

    def request(self, method, path, *, json_body=None, params=None):
        self.calls.append({"method": method, "path": path,
                           "json_body": json_body, "params": params})
        if self.responses:
            return self.responses.pop(0)
        return NocaResponse(200, {}, b'{"session_id": "fake-session", "seq": 1}')

    def close(self):
        self.closed = True


class RouteTemplateTests(unittest.TestCase):
    def setUp(self):
        self.catalog = make_catalog()

    def test_exact_route_resolves_without_params(self):
        route, params = resolve_pattern(self.catalog, "browser", "GET", "/v1/browser/page")
        self.assertEqual(route.name, "browser.page")
        self.assertEqual(params, {})

    def test_template_route_captures_valid_param(self):
        route, params = resolve_pattern(
            self.catalog, "computer", "POST", "/v1/computer/actions/op_1.a:b-c")
        self.assertEqual(route.name, "computer.action")
        self.assertEqual(params, {"operation_id": "op_1.a:b-c"})

    def test_template_param_rejects_bad_characters_and_length(self):
        for bad in ("op%20x", "a" * 129):
            with self.assertRaises(InvalidPath):
                resolve_pattern(self.catalog, "computer", "POST",
                                f"/v1/computer/actions/{bad}")

    def test_unknown_path_and_traversal(self):
        with self.assertRaises(UnknownRoute):
            resolve_pattern(self.catalog, "computer", "GET", "/v1/computer/nope")
        with self.assertRaises(InvalidPath):
            resolve_pattern(self.catalog, "computer", "GET", "/v1/computer/../view")
        with self.assertRaises(InvalidPath):
            validate_path("/v1/x?y=1")


class StateIdTrackerTests(unittest.TestCase):
    def test_fresh_id_accepted_and_superseded_id_refused(self):
        tracker = StateIdTracker()
        tracker.issue("state-1")
        self.assertEqual(tracker.check("state-1"), "state-1")
        tracker.issue("state-2")
        self.assertEqual(tracker.check("state-2"), "state-2")
        with self.assertRaises(StaleStateId) as ctx:
            tracker.check("state-1")
        self.assertEqual(ctx.exception.code, "stale_state_id")

    def test_unknown_and_missing_ids_refused(self):
        tracker = StateIdTracker()
        with self.assertRaises(StateIdRequired):
            tracker.check(None)
        tracker.issue("state-1")
        with self.assertRaises(StaleStateId):
            tracker.check("never-issued")


class LiteSessionTests(unittest.TestCase):
    def setUp(self):
        self.catalog = make_catalog()
        self.transport = FakeTransport()

    def client(self, transport=None):
        return LiteClient(transport or self.transport, self.catalog)

    def test_no_session_refuses_view_and_send(self):
        client = self.client()
        with self.assertRaises(NoSession):
            client.view()
        with self.assertRaises(NoSession):
            client.send("browser", "GET", "/v1/browser/page")
        self.assertEqual(client.status()["session"], None)

    def test_one_running_session_and_force_interrupts(self):
        client = self.client()
        started = client.session_start()
        self.assertEqual(started["status"], "running")
        with self.assertRaises(SessionRunning):
            client.session_start("other")
        forced = client.session_start("other", force=True)
        self.assertEqual(forced["session_id"], "other")
        self.assertEqual(client.status(started["session_id"])["status"], "interrupted")
        with self.assertRaises(SessionRunning):
            client.session_start("other")
        # force with the running id restarts it cleanly
        restarted = client.session_start("other", force=True)
        self.assertEqual(restarted["status"], "running")
        # an existing id is refused once no session is running
        client.session_terminate()
        with self.assertRaises(SessionExists):
            client.session_start("other")

    def test_invalid_session_id_and_terminate_status(self):
        client = self.client()
        with self.assertRaises(InvalidSessionId):
            client.session_start("  ")
        client.session_start("s1")
        with self.assertRaises(ValueError):
            client.session_terminate("bogus")
        done = client.session_terminate("failed")
        self.assertEqual(done, {"session_id": "s1", "status": "failed"})
        with self.assertRaises(SessionTerminated):
            client.view()
        with self.assertRaises(SessionTerminated):
            client.session_terminate()

    def test_view_issues_state_id_and_stores_screenshot_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifacts = ArtifactStore(tmp)
            transport = FakeTransport([envelope(
                {"state_id": "state-1", "width": 800, "height": 600,
                 "screenshot": TINY_PNG_B64}, seq=3)])
            client = LiteClient(transport, self.catalog, artifacts=artifacts)
            client.session_start("s1")
            view = client.view()
            self.assertEqual(view.state_id, "state-1")
            self.assertEqual(view.seq, 3)
            self.assertEqual((view.width, view.height), (800, 600))
            self.assertIsNotNone(view.screenshot)
            self.assertEqual(view.screenshot.size, len(TINY_PNG))
            self.assertEqual(artifacts.get(view.screenshot.digest), TINY_PNG)
            self.assertEqual(transport.calls[0]["path"], "/v1/computer/view")

    def test_view_without_state_id_fails_closed(self):
        transport = FakeTransport([envelope({"width": 1, "height": 1})])
        client = LiteClient(transport, self.catalog)
        client.session_start()
        with self.assertRaises(LiteError):
            client.view()

    def test_screen_action_requires_fresh_state_id(self):
        transport = FakeTransport([
            envelope({"state_id": "state-1", "screenshot": TINY_PNG_B64}, seq=1),
            envelope({"state_id": "state-2", "screenshot": TINY_PNG_B64}, seq=2),
            envelope({"clicked": True}, seq=3),
        ])
        client = LiteClient(transport, self.catalog)
        client.session_start()
        with self.assertRaises(StateIdRequired):
            client.send("computer", "POST", "/v1/computer/click",
                        json_body={"x": 1, "y": 2}, approved=True)
        view1 = client.view()
        view2 = client.view()
        with self.assertRaises(StaleStateId):
            client.send("computer", "POST", "/v1/computer/click",
                        json_body={"x": 1, "y": 2, "state_id": view1.state_id},
                        approved=True)
        with self.assertRaises(StaleStateId):
            client.send("computer", "POST", "/v1/computer/click",
                        json_body={"x": 1, "y": 2}, state_id="never-issued",
                        approved=True)
        result = client.send("computer", "POST", "/v1/computer/click",
                             json_body={"x": 1, "y": 2}, state_id=view2.state_id,
                             approved=True)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(transport.calls[-1]["json_body"]["state_id"], view2.state_id)

    def test_mutating_route_needs_approval_and_unavailable_route_refused(self):
        client = self.client()
        client.session_start()
        with self.assertRaises(MutatingRouteDenied):
            client.send("computer", "POST", "/v1/computer/click",
                        json_body={"x": 1, "y": 2})
        with self.assertRaises(Exception) as ctx:
            client.send("browser", "POST", "/v1/browser/upload", approved=True)
        self.assertEqual(getattr(ctx.exception, "code", ""), "route_unavailable")
        self.assertEqual(self.transport.calls, [])

    def test_http_error_status_is_data_and_counted(self):
        transport = FakeTransport([envelope({"error": "boom"}, seq=5, status=500)])
        client = LiteClient(transport, self.catalog)
        client.session_start()
        result = client.send("browser", "GET", "/v1/browser/page")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.envelope["status_code"], 500)
        status = client.status()
        self.assertEqual(status["request_count"], 1)
        self.assertEqual(status["error_count"], 1)

    def test_requests_are_redacted_truncated_and_response_body_not_stored(self):
        transport = FakeTransport([envelope({"token": "leak", "big": "x" * 4000},
                                            seq=2)])
        client = LiteClient(transport, self.catalog)
        client.session_start()
        client.send("browser", "GET", "/v1/browser/page",
                    json_body={"token": "super-secret", "q": "y" * 3000})
        stored = client.status()["requests"][0]
        self.assertNotIn("response_body", stored)
        self.assertEqual(stored["request_body"]["token"], "[REDACTED]")
        self.assertIn("truncated", stored["request_body"]["q"])
        self.assertLess(len(stored["request_body"]["q"]), 1200)
        self.assertNotIn("super-secret", json.dumps(client.status()))

    def test_template_route_send_merges_params_and_rejects_conflict(self):
        transport = FakeTransport([envelope({"ok": True}, seq=1)])
        client = LiteClient(transport, self.catalog)
        client.session_start()
        view = client.view() if False else None  # noqa: F841 - explicit below
        client.state_ids.issue("state-x")
        result = client.send("computer", "POST", "/v1/computer/actions/op-9",
                             json_body={"state_id": "state-x"}, approved=True)
        self.assertEqual(result.route, "computer.action")
        self.assertEqual(transport.calls[0]["json_body"]["operation_id"], "op-9")
        with self.assertRaises(InvalidPath):
            client.send("computer", "POST", "/v1/computer/actions/op-9",
                        json_body={"operation_id": "other", "state_id": "state-x"},
                        approved=True)


if __name__ == "__main__":
    unittest.main()
