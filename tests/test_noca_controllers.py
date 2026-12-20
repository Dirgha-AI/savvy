"""NOCA controller tests: catalog allowlist, path traversal, mutating tags,
state_id, artifact hashing and health - all through an injected fake transport.

No network and no device: the transport protocol is the seam faked here.
"""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "noca"
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(FIXTURES))

import noca_fake_service  # noqa: E402

from savvy.noca_controllers import (  # noqa: E402
    ArtifactError,
    ArtifactStore,
    CatalogError,
    InvalidMethod,
    InvalidPath,
    MutatingRouteDenied,
    NocaControlError,
    NocaController,
    RouteCatalog,
    RouteUnavailable,
    StateIdRequired,
    UnknownRoute,
    decode_image_payload,
    extract_image,
    validate_path,
)
from savvy.noca_transport import (  # noqa: E402
    NocaResponse,
    NocaUnreachable,
)


class FakeTransport:
    """Records calls and returns scripted responses; satisfies the Protocol."""

    def __init__(self, responses=None, error=None):
        self.calls = []
        self.responses = list(responses or [])
        self.error = error
        self.closed = False

    def request(self, method, path, *, json_body=None, params=None):
        self.calls.append({"method": method, "path": path,
                           "json_body": json_body, "params": params})
        if self.error is not None:
            raise self.error
        if self.responses:
            return self.responses.pop(0)
        return NocaResponse(200, {}, b'{"session_id": "sess", "seq": 7}')

    def close(self):
        self.closed = True


def envelope(**body):
    return json.dumps(body).encode()


def catalog():
    return RouteCatalog.from_payload(noca_fake_service.CATALOG)


class CatalogTests(unittest.TestCase):
    def test_parses_routes_and_indexes_them(self):
        routes = catalog()
        self.assertEqual(len(routes.routes), 8)
        self.assertEqual(len(routes.for_service("computer")), 3)
        self.assertEqual(routes.by_name("terminal.exec").method, "POST")
        self.assertTrue(routes.by_name("terminal.exec").mutating)

    def test_resolves_exactly_one_triple(self):
        routes = catalog()
        route = routes.resolve("computer", "get", "/v1/computer/state")
        self.assertEqual(route.name, "computer.state")
        with self.assertRaises(UnknownRoute):
            routes.resolve("computer", "GET", "/v1/computer/click")
        with self.assertRaises(UnknownRoute):
            routes.by_name("nope")

    def test_duplicate_route_rejected(self):
        tools = list(noca_fake_service.CATALOG["tools"])
        tools.append(dict(tools[0], name="computer.state.dupe"))
        with self.assertRaises(CatalogError):
            RouteCatalog(tools)

    def test_duplicate_name_rejected(self):
        tools = list(noca_fake_service.CATALOG["tools"])
        tools.append(dict(tools[0], path="/v1/computer/other"))
        with self.assertRaises(CatalogError):
            RouteCatalog(tools)

    def test_version_is_enforced(self):
        with self.assertRaises(CatalogError):
            RouteCatalog.from_payload({"version": 3, "tools": []})
        with self.assertRaises(CatalogError):
            RouteCatalog.from_payload({"version": 2})

    def test_malformed_entries_rejected(self):
        with self.assertRaises(CatalogError):
            RouteCatalog([{"name": "x"}])
        with self.assertRaises(CatalogError):
            RouteCatalog(["not-an-object"])
        with self.assertRaises(InvalidMethod):
            RouteCatalog([{"name": "x", "service": "computer",
                           "method": "PATCH", "path": "/x"}])
        with self.assertRaises(InvalidPath):
            RouteCatalog([{"name": "x", "service": "computer",
                           "method": "GET", "path": "/../etc/passwd"}])
        with self.assertRaises(CatalogError):
            RouteCatalog.from_payload([])


class PathTests(unittest.TestCase):
    def test_accepts_plain_service_paths(self):
        for path in ("/v1/computer/state", "/health/live", "/a-b_c/1",
                     "/v1/browser/page", "/"):
            with self.subTest(path=path):
                self.assertEqual(validate_path(path), path)

    def test_rejects_traversal_and_smuggling(self):
        bad = [
            "", "v1/computer/state", "//evil", "/a/../b", "/a/./b",
            "/..", "/a\\b", "/a?x=1", "/a#frag", "/a/%2e%2e/b", "/a/%2Fb",
            "/a/%5c..", "/a//b", "/a/\x00b", "/a/\nb", "http://evil/x",
            "/http://evil",
        ]
        for path in bad:
            with self.subTest(path=path):
                with self.assertRaises(InvalidPath):
                    validate_path(path)

    def test_encoded_dot_is_rejected_even_when_harmless(self):
        with self.assertRaises(InvalidPath):
            validate_path("/v1/%2E/computer")


class ControllerTests(unittest.TestCase):
    def make(self, responses=None, error=None, artifacts=None, service="computer"):
        transport = FakeTransport(responses, error)
        controller = NocaController(service, transport, catalog(), artifacts=artifacts)
        return controller, transport

    def test_rejects_unknown_service(self):
        with self.assertRaises(ValueError):
            NocaController("android", FakeTransport(), catalog())

    def test_unlisted_route_rejected_before_dispatch(self):
        controller, transport = self.make()
        with self.assertRaises(UnknownRoute):
            controller.send("POST", "/v1/computer/type", json_body={"text": "x"})
        self.assertEqual(transport.calls, [])

    def test_traversal_rejected_before_dispatch(self):
        controller, transport = self.make()
        for path in ("/v1/computer/../terminal/exec", "/v1/computer/%2e%2e/state",
                     "/v1/computer/state/../../terminal/exec"):
            with self.subTest(path=path):
                with self.assertRaises(InvalidPath):
                    controller.send("POST", path)
        self.assertEqual(transport.calls, [])

    def test_mutating_route_needs_approval(self):
        controller, transport = self.make()
        with self.assertRaises(MutatingRouteDenied):
            controller.send("POST", "/v1/computer/click", json_body={"x": 1, "y": 2})
        self.assertEqual(transport.calls, [])
        result = controller.send("POST", "/v1/computer/click",
                                 json_body={"x": 1, "y": 2}, state_id="state-1",
                                 approved=True)
        self.assertTrue(result.mutating)
        self.assertEqual(transport.calls[-1]["json_body"],
                         {"x": 1, "y": 2, "state_id": "state-1"})

    def test_computer_screen_action_requires_state_id(self):
        controller, transport = self.make()
        with self.assertRaises(StateIdRequired):
            controller.send("POST", "/v1/computer/click", json_body={"x": 1}, approved=True)
        self.assertEqual(transport.calls, [])
        controller.send("POST", "/v1/computer/click", json_body={"x": 1},
                        state_id="state-9", approved=True)
        self.assertEqual(transport.calls[-1]["json_body"]["state_id"], "state-9")

    def test_conflicting_state_id_rejected(self):
        controller, _ = self.make()
        with self.assertRaises(ValueError):
            controller.send("POST", "/v1/computer/click",
                            json_body={"state_id": "a"}, state_id="b", approved=True)

    def test_read_route_dispatches_without_approval(self):
        controller, transport = self.make()
        result = controller.send("GET", "/v1/computer/state")
        self.assertEqual(result.route, "computer.state")
        self.assertFalse(result.mutating)
        self.assertEqual(result.session_id, "sess")
        self.assertEqual(result.seq, 7)
        self.assertEqual(transport.calls[0]["method"], "GET")

    def test_unavailable_route_rejected_before_dispatch(self):
        controller, transport = self.make(service="browser")
        with self.assertRaises(RouteUnavailable):
            controller.send("POST", "/v1/browser/upload", approved=True)
        self.assertEqual(transport.calls, [])

    def test_http_error_status_is_returned_as_data(self):
        controller, _ = self.make([NocaResponse(500, {}, b'{"error": "boom"}')],
                                  service="browser")
        result = controller.send("GET", "/v1/browser/page")
        self.assertEqual(result.status_code, 500)
        self.assertFalse(result.ok)
        self.assertEqual(result.json(), {"error": "boom"})

    def test_params_are_forwarded(self):
        controller, transport = self.make(service="terminal")
        controller.send("GET", "/v1/terminal/output", params={"tail": "10"})
        self.assertEqual(transport.calls[0]["params"], {"tail": "10"})

    def test_health_reports_each_route(self):
        controller, transport = self.make()
        health = controller.health()
        self.assertTrue(health["ok"])
        self.assertEqual([check["path"] for check in health["checks"]],
                         ["/health/live", "/health/ready"])
        self.assertEqual(len(transport.calls), 2)
        broken, _ = self.make(error=NocaUnreachable("down"))
        self.assertFalse(broken.health()["ok"])
        self.assertEqual(broken.health()["checks"][0]["error"], "unreachable")

    def test_browser_health_is_one_route(self):
        controller, transport = self.make(service="browser")
        self.assertEqual(controller.health()["checks"][0]["path"], "/health")
        self.assertEqual(len(transport.calls), 1)


class ArtifactTests(unittest.TestCase):
    def test_store_is_content_addressed_and_deduplicated(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ArtifactStore(tmp)
            first = store.put(b"hello", "text/plain")
            second = store.put(b"hello", "text/plain")
            self.assertEqual(first.digest, hashlib.sha256(b"hello").hexdigest())
            self.assertEqual(first.path, second.path)
            self.assertEqual(store.get(first.digest), b"hello")
            files = [p for p in Path(tmp).rglob("*") if p.is_file()]
            self.assertEqual(len(files), 1)

    def test_store_rejects_bad_digests_and_missing_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ArtifactStore(tmp)
            with self.assertRaises(ArtifactError):
                store.get("../../etc/passwd")
            with self.assertRaises(ArtifactError):
                store.get("0" * 64)

    def test_controller_hashes_response_and_screenshot(self):
        body = json.dumps({"screenshot": noca_fake_service.TINY_PNG_B64}).encode()
        with tempfile.TemporaryDirectory() as tmp:
            store = ArtifactStore(tmp)
            transport = FakeTransport([NocaResponse(200, {}, body)])
            controller = NocaController("computer", transport, catalog(), artifacts=store)
            result = controller.send("GET", "/v1/computer/screen")
            self.assertEqual(result.body_sha256, hashlib.sha256(body).hexdigest())
            self.assertEqual(result.response_artifact.digest,
                             hashlib.sha256(body).hexdigest())
            self.assertEqual(result.screen_artifact.digest,
                             hashlib.sha256(noca_fake_service.TINY_PNG).hexdigest())
            self.assertEqual(store.get(result.screen_artifact.digest),
                             noca_fake_service.TINY_PNG)

    def test_extract_image_variants(self):
        raw = NocaResponse(200, {}, noca_fake_service.TINY_PNG)
        self.assertEqual(extract_image(raw), noca_fake_service.TINY_PNG)
        data_url = "data:image/png;base64," + noca_fake_service.TINY_PNG_B64
        nested = NocaResponse(200, {}, json.dumps({"body": {"image": data_url}}).encode())
        self.assertEqual(extract_image(nested), noca_fake_service.TINY_PNG)
        plain = NocaResponse(200, {}, b'{"text": "no image"}')
        self.assertIsNone(extract_image(plain))
        with self.assertRaises(NocaControlError):
            decode_image_payload("not base64 at all")


if __name__ == "__main__":
    unittest.main()
