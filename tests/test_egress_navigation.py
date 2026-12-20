"""Egress guard wired into browser navigation and the live transports.

The fake transports here record every call, so "blocked means nothing was
dispatched" is asserted on the call list rather than on an error message.
DNS is injected: no test touches the network.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.browser_cdp import CdpTransport  # noqa: E402
from savvy.browser_device import Approval  # noqa: E402
from savvy.browser_executor import BrowserExecutor  # noqa: E402
from savvy.browser_extension import ExtensionBridge, ExtensionNotConnected  # noqa: E402
from savvy.egress import EgressBlockedError, EgressGuard, SessionAllowlist  # noqa: E402
from savvy.egress_navigation import NavigationEgress, hop_urls  # noqa: E402
from savvy.gate import ActuationMode  # noqa: E402

PUBLIC = "93.184.216.34"
ALLOWED = "api.example.test"


def resolver_for(mapping=None, default=PUBLIC):
    mapping = dict(mapping or {})

    def resolve(host, port):
        value = mapping.get(host, default)
        if isinstance(value, list):
            return tuple(value.pop(0) for _ in range(1)) if value else ()
        if value is None:
            raise OSError("no such host")
        return (value,)

    return resolve


def guard(mapping=None, hosts=(ALLOWED,), resolver=None):
    return EgressGuard(
        SessionAllowlist(hosts),
        resolver=resolver or resolver_for(mapping),
        allow_loopback_http=True,
    )


class RecordingTransport:
    def __init__(self, navigate_result=None):
        self.calls = []
        self.navigate_result = navigate_result if navigate_result is not None else {"ok": True}

    def call(self, method, params):
        self.calls.append((method, dict(params)))
        if method == "navigate":
            return dict(self.navigate_result)
        if method == "a11y_snapshot":
            return {"elements": []}
        return {"ok": True}


class HopExtractionTests(unittest.TestCase):
    def test_explicit_hops_and_final_url(self):
        result = {"redirects": [{"url": "https://a.test/1"}, "https://b.test/2"],
                  "url": "https://c.test/3"}
        self.assertEqual(hop_urls(result, "https://start.test/"),
                         ("https://a.test/1", "https://b.test/2", "https://c.test/3"))

    def test_echoed_request_is_not_a_hop(self):
        self.assertEqual(hop_urls({"ok": True, "url": "https://a.test/"}, "https://a.test/"), ())

    def test_unknown_shapes_are_ignored(self):
        for bad in (None, [], "x", {"redirects": "nope"}, {"hops": [None, 3, {}]}):
            self.assertEqual(hop_urls(bad, "https://a.test/"), ())


class ExecutorNavigationTests(unittest.TestCase):
    def test_blocked_host_never_navigates_and_never_touches_transport(self):
        transport = RecordingTransport()
        ex = BrowserExecutor(transport=transport, mode=ActuationMode.DRIVE,
                             egress=guard())
        out = ex.act({"kind": "navigate", "url": "https://169.254.169.254/latest"})
        self.assertEqual(out.status, "blocked")
        self.assertEqual(transport.calls, [])

    def test_private_resolution_is_blocked_before_dispatch(self):
        transport = RecordingTransport()
        ex = BrowserExecutor(transport=transport, mode=ActuationMode.DRIVE,
                             egress=guard({ALLOWED: "10.0.0.7"}))
        out = ex.act({"kind": "navigate", "url": f"https://{ALLOWED}/"})
        self.assertEqual(out.status, "blocked")
        self.assertEqual(transport.calls, [])
        self.assertNotIn("api.example.test", out.reason)

    def test_unlisted_host_needs_approval_then_navigates(self):
        transport = RecordingTransport()
        ex = BrowserExecutor(transport=transport, mode=ActuationMode.DRIVE,
                             egress=guard())
        out = ex.act({"kind": "navigate", "url": "https://new.example.test/"})
        self.assertEqual(out.status, "needs_approval")
        self.assertEqual(transport.calls, [])
        out = ex.act({"kind": "navigate", "url": "https://new.example.test/"},
                     approval=Approval(granted=True))
        self.assertEqual(out.status, "executed")
        self.assertEqual(transport.calls[0][0], "navigate")

    def test_redirect_hop_from_transport_is_revalidated(self):
        transport = RecordingTransport({"ok": True, "url": "https://169.254.169.254/x"})
        ex = BrowserExecutor(transport=transport, mode=ActuationMode.DRIVE,
                             egress=guard())
        out = ex.act({"kind": "navigate", "url": f"https://{ALLOWED}/go"})
        self.assertEqual(out.status, "blocked")
        self.assertIn("egress", out.reason)
        self.assertEqual(len(transport.calls), 1)

    def test_explicit_relative_and_absolute_hops_are_checked(self):
        transport = RecordingTransport(
            {"ok": True, "redirects": ["/inbox", "https://169.254.169.254/"]})
        ex = BrowserExecutor(transport=transport, mode=ActuationMode.DRIVE,
                             egress=guard())
        out = ex.act({"kind": "navigate", "url": f"https://{ALLOWED}/start"})
        self.assertEqual(out.status, "blocked")

    def test_dns_flip_between_gate_and_dispatch_is_refused(self):
        answers = {ALLOWED: [PUBLIC, "10.0.0.9"]}

        def resolve(host, port):
            return (answers[host].pop(0),) if answers.get(host) else (PUBLIC,)

        transport = RecordingTransport()
        ex = BrowserExecutor(transport=transport, mode=ActuationMode.DRIVE,
                             egress=guard(resolver=resolve))
        out = ex.act({"kind": "navigate", "url": f"https://{ALLOWED}/"})
        self.assertEqual(out.status, "blocked")
        self.assertEqual(transport.calls, [])

    def test_no_guard_keeps_default_behaviour(self):
        transport = RecordingTransport()
        ex = BrowserExecutor(transport=transport, mode=ActuationMode.DRIVE)
        out = ex.act({"kind": "navigate", "url": "https://anything.example.test/"})
        self.assertEqual(out.status, "executed")
        self.assertEqual(transport.calls[0], ("navigate", {"url": "https://anything.example.test/"}))

    def test_guard_is_per_session(self):
        guarded = BrowserExecutor(transport=RecordingTransport(),
                                  mode=ActuationMode.DRIVE, egress=guard())
        open_ex = BrowserExecutor(transport=RecordingTransport(), mode=ActuationMode.DRIVE)
        self.assertEqual(guarded.act({"kind": "navigate",
                                      "url": "https://169.254.169.254/"}).status, "blocked")
        self.assertEqual(open_ex.act({"kind": "navigate",
                                      "url": "https://169.254.169.254/"}).status, "executed")

    def test_dry_run_navigate_plans_nothing_blocked(self):
        ex = BrowserExecutor(mode=ActuationMode.DRY_RUN, egress=guard())
        out = ex.act({"kind": "navigate", "url": "https://169.254.169.254/"})
        self.assertEqual(out.status, "blocked")
        self.assertEqual(ex.planned, [])


class LiveTransportTests(unittest.TestCase):
    def test_cdp_navigate_refuses_blocked_host_without_a_socket(self):
        transport = CdpTransport(port=1, egress=guard())
        with self.assertRaises(EgressBlockedError):
            transport._navigate({"url": "https://169.254.169.254/"})

    def test_extension_send_refuses_before_connecting(self):
        bridge = ExtensionBridge(port=9, egress=guard())
        with self.assertRaises(EgressBlockedError):
            bridge.send("navigate", {"url": "https://169.254.169.254/"})

    def test_unguarded_transports_are_unchanged(self):
        bridge = ExtensionBridge(port=9)
        with self.assertRaises(ExtensionNotConnected):
            bridge.send("navigate", {"url": "https://169.254.169.254/"})


class NavigationEgressUnitTests(unittest.TestCase):
    def test_requires_a_guard(self):
        with self.assertRaises(ValueError):
            NavigationEgress(None)

    def test_too_many_hops_is_a_block(self):
        nav = NavigationEgress(EgressGuard(SessionAllowlist((ALLOWED,)),
                                           resolver=resolver_for(), max_redirects=1))
        with self.assertRaises(EgressBlockedError):
            nav.require_hops(f"https://{ALLOWED}/", ["/a", "/b"])

    def test_check_result_reports_first_refusal(self):
        nav = NavigationEgress(guard())
        verdict = nav.check_result(f"https://{ALLOWED}/",
                                   {"redirects": ["/ok", "https://10.0.0.1/"]})
        self.assertIsNotNone(verdict)
        self.assertFalse(verdict.allowed)


if __name__ == "__main__":
    unittest.main()
