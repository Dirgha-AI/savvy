"""Live CDP attach path tests: hermetic fakes for the endpoint and transport."""
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from savvy import cdp_cli, cdp_live  # noqa: E402
from savvy.cdp_live import CdpLiveError, CdpSession  # noqa: E402

VERSION = {"Browser": "Chrome/131.0.0.0", "Protocol-Version": "1.3",
           "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/abc"}
TARGETS = [
    {"type": "service_worker", "id": "sw", "url": "chrome-extension://x/bg.js"},
    {"type": "page", "id": "p1", "url": "http://127.0.0.1:8000/fixture.html",
     "title": "Savvy Browser Acceptance Fixture",
     "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/p1"},
    {"type": "page", "id": "p2", "url": "https://example.test/other",
     "title": "Other", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/p2"},
]


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload if isinstance(payload, str) else json.dumps(payload)

    def read(self):
        return self.payload.encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def fake_opener(url, timeout):
    if url.endswith("/json/version"):
        return FakeResponse(VERSION)
    if url.endswith("/json/list"):
        return FakeResponse(TARGETS)
    raise OSError("unexpected url " + url)


class FakeTransport:
    """CDP transport double: scripted snapshots and recorded actions."""

    def __init__(self, target=None):
        self.target = target
        self.calls = []
        self.closed = False
        self._snapshots = [
            {"elements": [{"role": "textbox", "name": "Savvy name", "value": ""},
                          {"role": "button", "name": "Press Me"}]},
            {"elements": [{"role": "textbox", "name": "Savvy name", "value": "ada"},
                          {"role": "button", "name": "Press Me"}]},
        ]

    def call(self, method, params):
        self.calls.append((method, params))
        if method == "snapshot":
            return self._snapshots[0] if len(self._snapshots) == 1 else self._snapshots.pop(0)
        if method == "navigate":
            return {"ok": True, "url": params.get("url", "")}
        return {"ok": True}

    def close(self):
        self.closed = True


class DiscoveryTests(unittest.TestCase):
    def test_read_version_and_list_pages(self):
        version = cdp_live.read_version(opener=fake_opener)
        self.assertEqual(version["browser"], "Chrome/131.0.0.0")
        self.assertEqual(version["protocol"], "1.3")
        pages = cdp_live.list_pages(opener=fake_opener)
        self.assertEqual([page["id"] for page in pages], ["p1", "p2"])
        self.assertEqual(pages[0]["title"], "Savvy Browser Acceptance Fixture")

    def test_read_version_rejects_bad_payloads(self):
        with self.assertRaises(CdpLiveError) as ctx:
            cdp_live.read_version(opener=lambda url, timeout: FakeResponse({}))
        self.assertEqual(ctx.exception.step, "version")
        with self.assertRaises(CdpLiveError):
            cdp_live.read_version(opener=lambda url, timeout: FakeResponse("not json"))
        with self.assertRaises(CdpLiveError):
            cdp_live.list_pages(opener=lambda url, timeout: FakeResponse({"pages": []}))

        def unreachable(url, timeout):
            raise OSError("connection refused")

        with self.assertRaises(CdpLiveError) as ctx:
            cdp_live.read_version(opener=unreachable)
        self.assertIn("remote-debugging-port", str(ctx.exception))
        self.assertIn("connection refused", str(ctx.exception))

    def test_pick_page_matches_substring_and_fails_on_empty(self):
        pages = cdp_live.list_pages(opener=fake_opener)
        self.assertEqual(cdp_live.pick_page(pages)["id"], "p1")
        self.assertEqual(cdp_live.pick_page(pages, "other")["id"], "p2")
        with self.assertRaises(CdpLiveError) as ctx:
            cdp_live.pick_page(pages, "missing")
        self.assertEqual(ctx.exception.step, "targets")
        with self.assertRaises(CdpLiveError):
            cdp_live.pick_page([])


class SessionTests(unittest.TestCase):
    def test_gate_required_before_any_http(self):
        touched = []
        session = CdpSession(env={}, opener=lambda *a: touched.append(a))
        with self.assertRaises(CdpLiveError) as ctx:
            session.connect()
        self.assertIn("SAVVY_LIVE", str(ctx.exception))
        self.assertEqual(touched, [])

    def test_connect_snapshot_and_actions(self):
        transport = FakeTransport()
        session = CdpSession(env={"SAVVY_LIVE": "1"}, opener=fake_opener,
                             transport_factory=lambda target: transport)
        session.connect()
        self.assertEqual(session.info["browser"], "Chrome/131.0.0.0")
        self.assertEqual(session.info["page_url"], "http://127.0.0.1:8000/fixture.html")
        self.assertEqual(session.info["targets"], 2)
        first = session.snapshot()
        self.assertEqual([e["name"] for e in first], ["Savvy name", "Press Me"])
        session.fill(first[0]["ref"], "ada")
        session.click(first[1]["ref"])
        session.press("Enter")
        session.navigate("https://example.test/next")
        second = session.snapshot()
        self.assertEqual(second[0]["value"], "ada")
        self.assertIn(("fill", {"ref": 1, "text": "ada"}), transport.calls)
        self.assertIn(("click", {"ref": 2}), transport.calls)
        self.assertIn(("press", {"key": "Enter"}), transport.calls)
        self.assertIn(("navigate", {"url": "https://example.test/next"}), transport.calls)
        self.assertEqual(session.info["page_url"], "https://example.test/next")
        session.close()
        self.assertTrue(transport.closed)
        with self.assertRaises(CdpLiveError):
            session.snapshot()

    def test_default_transport_attaches_the_selected_target(self):
        class FakeCdpTransport:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.ws_url = None
                self.page_url = None
                self.discover_calls = 0
                self.closed = False

            def discover(self):
                self.discover_calls += 1
                return self.ws_url

            def close(self):
                self.closed = True

        built = []

        def factory(**kwargs):
            transport = FakeCdpTransport(**kwargs)
            built.append(transport)
            return transport

        session = CdpSession(env={"SAVVY_LIVE": "1"}, opener=fake_opener,
                             target_url="other")
        with mock.patch.object(cdp_live, "CdpTransport", side_effect=factory):
            session.connect()
        self.assertEqual(len(built), 1)
        self.assertEqual(built[0].ws_url, TARGETS[2]["webSocketDebuggerUrl"])
        self.assertEqual(built[0].page_url, TARGETS[2]["url"])
        self.assertEqual(session.info["page_url"], TARGETS[2]["url"])
        self.assertEqual(built[0].discover_calls, 0)
        session.close()
        self.assertTrue(built[0].closed)

    def test_transport_factory_failure_is_named(self):
        def broken(target):
            raise cdp_live.CdpError("discover", "no page target")

        session = CdpSession(env={"SAVVY_LIVE": "1"}, opener=fake_opener,
                             transport_factory=broken)
        with self.assertRaises(CdpLiveError) as ctx:
            session.connect()
        self.assertEqual(ctx.exception.step, "connect")

    def test_navigate_failure_and_readback(self):
        class Clock:
            def __init__(self):
                self.t = 0.0

            def __call__(self):
                return self.t

            def sleep(self, seconds):
                self.t += seconds

        class FailingNavigate:
            def __init__(self, result):
                self.result = result
                self.calls = []

            def call(self, method, params):
                self.calls.append((method, params))
                if method == "snapshot":
                    return {"elements": []}
                return dict(self.result)

        session = CdpSession(env={"SAVVY_LIVE": "1"}, opener=fake_opener,
                             transport_factory=lambda target: FailingNavigate({"ok": False}))
        session.connect()
        before = session.info["page_url"]
        with self.assertRaises(CdpLiveError) as ctx:
            session.navigate("https://example.test/next")
        self.assertEqual(ctx.exception.step, "navigate")
        self.assertEqual(session.info["page_url"], before)

        session2 = CdpSession(env={"SAVVY_LIVE": "1"}, opener=fake_opener,
                              transport_factory=lambda target: FailingNavigate(
                                  {"ok": True, "error_text": "net::ERR_NAME_NOT_RESOLVED"}))
        session2.connect()
        with self.assertRaises(CdpLiveError) as ctx:
            session2.navigate("https://nope.invalid")
        self.assertIn("ERR_NAME_NOT_RESOLVED", str(ctx.exception))

        class ReadingTransport:
            def __init__(self, urls):
                self.urls = list(urls)
                self.calls = []

            def call(self, method, params):
                self.calls.append((method, params))
                return {"ok": True}

            def _evaluate(self, expression, method):
                return self.urls.pop(0) if len(self.urls) > 1 else self.urls[0]

        clock = Clock()
        reader = ReadingTransport(["https://old.test/", "https://example.test/next"])
        session3 = CdpSession(env={"SAVVY_LIVE": "1"}, opener=fake_opener,
                              transport_factory=lambda target: reader,
                              clock=clock, sleep=clock.sleep)
        session3.connect()
        result = session3.navigate("https://example.test/next")
        self.assertEqual(result["url"], "https://example.test/next")
        self.assertEqual(session3.info["page_url"], "https://example.test/next")

        clock2 = Clock()
        stuck = ReadingTransport(["https://old.test/"])
        session4 = CdpSession(env={"SAVVY_LIVE": "1"}, opener=fake_opener,
                              transport_factory=lambda target: stuck, clock=clock2,
                              sleep=clock2.sleep, poll_timeout=0.5)
        session4.connect()
        with self.assertRaises(CdpLiveError) as ctx:
            session4.navigate("https://example.test/next")
        self.assertIn("did not settle", str(ctx.exception))

    def test_factory_non_cdp_error_is_wrapped(self):
        def broken(target):
            raise RuntimeError("layout exploded")

        session = CdpSession(env={"SAVVY_LIVE": "1"}, opener=fake_opener,
                             transport_factory=broken)
        with self.assertRaises(CdpLiveError) as ctx:
            session.connect()
        self.assertEqual(ctx.exception.step, "connect")
        self.assertIn("layout exploded", str(ctx.exception))

    def test_reconnect_closes_previous_transport(self):
        transports = []

        def factory(target):
            transport = FakeTransport()
            transports.append(transport)
            return transport

        session = CdpSession(env={"SAVVY_LIVE": "1"}, opener=fake_opener,
                             transport_factory=factory)
        session.connect()
        session.connect()
        self.assertEqual(len(transports), 2)
        self.assertTrue(transports[0].closed)
        self.assertFalse(transports[1].closed)

    def test_driver_errors_become_cdp_live_errors(self):
        class Failing:
            def call(self, method, params):
                raise RuntimeError("socket closed")

        session = CdpSession(env={"SAVVY_LIVE": "1"}, opener=fake_opener,
                             transport_factory=lambda target: Failing())
        session.connect()
        for action in (lambda: session.snapshot(), lambda: session.click(1),
                       lambda: session.fill(1, "x"), lambda: session.press("a"),
                       lambda: session.navigate("https://x.test")):
            with self.assertRaises(CdpLiveError):
                action()

    def test_find_elements(self):
        elements = [{"ref": 1, "role": "button", "name": "Press Me"},
                    {"ref": 2, "role": "textbox", "name": "Savvy name"}]
        self.assertEqual(cdp_live.find_elements(elements, "press me")["ref"], 1)
        self.assertIsNone(cdp_live.find_elements(elements, "Press Me", "textbox"))
        self.assertIsNone(cdp_live.find_elements(elements, "absent"))


class CliTests(unittest.TestCase):
    def test_dry_run(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cdp_cli.main(["status"])
        self.assertEqual(code, 0)
        self.assertIn("dry run", out.getvalue())

    def test_live_status_snapshot_and_errors(self):
        transport = FakeTransport()
        with mock.patch.object(cdp_cli, "CdpSession", lambda **kw: CdpSession(
                opener=fake_opener, transport_factory=lambda target: transport, **kw)):
            out = io.StringIO()
            with redirect_stdout(out):
                code = cdp_cli.main(["status", "--live", "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["browser"], "Chrome/131.0.0.0")

            out = io.StringIO()
            with redirect_stdout(out):
                code = cdp_cli.main(["snapshot", "--live", "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["count"], 2)
            self.assertEqual(payload["elements"][0]["name"], "Savvy name")

            out = io.StringIO()
            with redirect_stdout(out):
                code = cdp_cli.main(["click", "2", "--live"])
            self.assertEqual(code, 0)
            self.assertIn("click ok", out.getvalue())

            for argv, expected in (
                    (["fill", "1", "ada", "--live"], "fill ok"),
                    (["press", "Enter", "--live"], "press ok"),
                    (["navigate", "https://example.test/next", "--live"], "navigated")):
                out = io.StringIO()
                with redirect_stdout(out):
                    code = cdp_cli.main(argv)
                self.assertEqual(code, 0, argv)
                self.assertIn(expected, out.getvalue())

    def test_live_error_exits_nonzero(self):
        with mock.patch("savvy.cdp_live.read_version",
                        side_effect=CdpLiveError("version", "connection refused")):
            err = io.StringIO()
            from contextlib import redirect_stderr
            with redirect_stderr(err):
                code = cdp_cli.main(["status", "--live"])
        self.assertEqual(code, 1)
        self.assertIn("cdp failed", err.getvalue())

    def test_options_work_after_the_subcommand(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cdp_cli.main(["status", "--port", "9333", "--json"])
        self.assertEqual(code, 0)
        self.assertIn("9333", out.getvalue())

    def test_cli_dispatch(self):
        from savvy import cli

        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["cdp", "status"])
        self.assertEqual(code, 0)
        self.assertIn("cdp status", out.getvalue())


if __name__ == "__main__":
    unittest.main()
