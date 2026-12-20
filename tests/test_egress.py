"""Tests for the fail-closed egress domain guard (``savvy.egress``).

Every case uses an injected resolver, so no test touches DNS.
"""
from __future__ import annotations

import unittest

from savvy.egress import (
    EgressApprovalRequired,
    EgressBlockedError,
    EgressDecision,
    EgressGuard,
    EgressResolutionError,
    InvalidAllowlistEntry,
    SessionAllowlist,
    address_class,
    redact_host,
)
from savvy.gate import Action, GateDecision, Risk, classify

PUBLIC = "93.184.216.34"


def fake_resolver(mapping: dict[str, tuple[str, ...]]):
    def resolve(host: str, port: int) -> tuple[str, ...]:
        try:
            return mapping[host]
        except KeyError:
            raise OSError(f"no such host {host}")
    return resolve


def world(**overrides: tuple[str, ...]) -> EgressGuard:
    mapping = {
        "example.com": (PUBLIC,),
        "docs.example.com": (PUBLIC,),
        "other.test": (PUBLIC,),
        "rebind.example.com": ("127.0.0.1",),
        "internal.example.com": ("10.1.2.3",),
        "meta.example.com": ("169.254.169.254",),
        "app.docs.test": (PUBLIC,),
        "docs.test": (PUBLIC,),
        "deep.eu.api.other.test": (PUBLIC,),
    }
    mapping.update(overrides)
    return EgressGuard(
        SessionAllowlist(["example.com", "*.docs.test"]),
        resolver=fake_resolver(mapping),
    )


class AllowlistTests(unittest.TestCase):
    def test_bare_star_is_rejected(self):
        with self.assertRaises(InvalidAllowlistEntry):
            SessionAllowlist(["*"])

    def test_embedded_star_is_rejected(self):
        for bad in ("*example.com", "exa*mple.com", "a.*.example.com", "//x"):
            with self.assertRaises(InvalidAllowlistEntry, msg=bad):
                SessionAllowlist([bad])

    def test_exact_entry_does_not_cover_subdomains(self):
        allow = SessionAllowlist(["example.com"])
        self.assertTrue(allow.permits("example.com"))
        self.assertFalse(allow.permits("docs.example.com"))

    def test_wildcard_covers_subdomains_only(self):
        allow = SessionAllowlist(["*.example.com"])
        self.assertTrue(allow.permits("docs.example.com"))
        self.assertTrue(allow.permits("a.b.example.com"))
        self.assertFalse(allow.permits("example.com"))
        self.assertFalse(allow.permits("notexample.com"))
        self.assertFalse(allow.permits("example.com.evil.test"))

    def test_empty_allowlist_is_deny_by_default(self):
        self.assertEqual(len(SessionAllowlist(())), 0)
        self.assertFalse(SessionAllowlist(()).permits("example.com"))


class CheckTests(unittest.TestCase):
    def test_allowlisted_host_is_allowed(self):
        verdict = world().check_url("https://example.com/path?q=1")
        self.assertIs(verdict.decision, EgressDecision.ALLOW)
        self.assertEqual(verdict.reason_code, "allowlisted")

    def test_wildcard_subdomain_is_allowed_but_apex_is_not(self):
        guard = world(**{"docs.test": (PUBLIC,)})
        self.assertTrue(guard.check_url("https://app.docs.test/").allowed)
        self.assertIs(
            guard.check_url("https://docs.test/").decision,
            EgressDecision.APPROVAL_REQUIRED,
        )

    def test_unlisted_host_requires_approval_with_exact_host(self):
        verdict = world().check_url("https://other.test/")
        self.assertIs(verdict.decision, EgressDecision.APPROVAL_REQUIRED)
        self.assertEqual(verdict.host, "other.test")
        # The human sees the exact host...
        self.assertIn("other.test", verdict.approval_reason())
        # ...while the registry/log view is redacted.
        self.assertEqual(verdict.redacted_host, "other.test")

    def test_http_to_public_host_is_refused(self):
        verdict = world().check_url("http://example.com/")
        self.assertIs(verdict.decision, EgressDecision.BLOCKED)
        self.assertEqual(verdict.reason_code, "scheme_http")

    def test_http_to_loopback_is_allowed(self):
        guard = world()
        for url in ("http://localhost:8080/", "http://127.0.0.1/", "http://[::1]/"):
            self.assertTrue(guard.check_url(url).allowed, url)

    def test_loopback_http_can_be_disabled(self):
        guard = EgressGuard(resolver=fake_resolver({}), allow_loopback_http=False)
        self.assertEqual(guard.check_url("http://localhost/").reason_code,
                         "http_loopback_disabled")

    def test_metadata_address_literal_is_blocked(self):
        verdict = world().check_url("http://169.254.169.254/latest/meta-data/")
        self.assertIs(verdict.decision, EgressDecision.BLOCKED)
        self.assertEqual(verdict.reason_code, "ip_literal_metadata")

    def test_metadata_hostname_is_blocked(self):
        verdict = world().check_url("https://meta.example.com/")
        self.assertEqual(verdict.reason_code, "resolved_metadata")

    def test_private_resolution_is_blocked(self):
        verdict = world().check_url("https://internal.example.com/")
        self.assertEqual(verdict.reason_code, "resolved_private")

    def test_dns_rebinding_is_blocked(self):
        # The name is on the allowlist but resolves to loopback.
        verdict = world().check_url("https://rebind.example.com/")
        self.assertIs(verdict.decision, EgressDecision.BLOCKED)
        self.assertEqual(verdict.reason_code, "resolved_loopback")

    def test_dns_failure_fails_closed(self):
        verdict = world().check_url("https://nxdomain.test/")
        self.assertIs(verdict.decision, EgressDecision.BLOCKED)
        self.assertEqual(verdict.reason_code, "dns_OSError")

    def test_empty_resolution_fails_closed(self):
        guard = EgressGuard(["example.com"], resolver=lambda host, port: [])
        self.assertEqual(guard.check_url("https://example.com/").reason_code,
                         "dns_no_addresses")

    def test_other_schemes_are_blocked(self):
        for url in ("file:///etc/passwd", "ftp://example.com/x",
                    "javascript:alert(1)", "data:text/html,hi"):
            self.assertIs(world().check_url(url).decision, EgressDecision.BLOCKED, url)

    def test_userinfo_and_backslash_are_blocked(self):
        self.assertEqual(world().check_url("https://example.com@evil.test/").reason_code,
                         "userinfo_in_url")
        self.assertEqual(world().check_url("https://example.com\\@evil.test/").reason_code,
                         "backslash_in_url")


class RedirectTests(unittest.TestCase):
    def test_redirect_to_blocked_host_is_refused(self):
        guard = world()
        verdict = guard.check_redirect(
            "https://example.com/", "http://169.254.169.254/latest/meta-data/")
        self.assertIs(verdict.decision, EgressDecision.BLOCKED)

    def test_redirect_to_unlisted_host_needs_approval(self):
        verdict = world().check_redirect("https://example.com/", "/ok")
        # Relative hop stays on the allowlisted host.
        self.assertTrue(verdict.allowed)
        verdict = world().check_redirect("https://example.com/", "https://other.test/")
        self.assertIs(verdict.decision, EgressDecision.APPROVAL_REQUIRED)

    def test_chain_stops_at_first_refusal(self):
        guard = world()
        verdicts = guard.check_chain([
            "https://example.com/a", "https://other.test/b", "https://example.com/c",
        ])
        self.assertEqual([v.allowed for v in verdicts], [True, False])
        self.assertEqual(verdicts[-1].host, "other.test")

    def test_chain_rejects_too_many_redirects(self):
        guard = EgressGuard(["example.com"], resolver=fake_resolver(
            {"example.com": (PUBLIC,)}), max_redirects=2)
        hops = [f"https://example.com/{n}" for n in range(4)]
        verdicts = guard.check_chain(hops)
        self.assertEqual(verdicts[-1].reason_code, "too_many_redirects")

    def test_enforce_chain_raises_typed_errors(self):
        guard = world()
        with self.assertRaises(EgressApprovalRequired) as ctx:
            guard.enforce_chain(["https://example.com/", "https://other.test/"])
        self.assertEqual(ctx.exception.host, "other.test")
        with self.assertRaises(EgressBlockedError):
            guard.enforce_chain(["https://meta.example.com/"])


class ErrorAndRedactionTests(unittest.TestCase):
    def test_blocked_error_redacts_to_registrable_domain(self):
        verdict = world().check_url("https://deep.eu.api.other.test/")
        self.assertEqual(verdict.decision, EgressDecision.APPROVAL_REQUIRED)
        error = verdict.error()
        self.assertIsInstance(error, EgressApprovalRequired)
        self.assertEqual(error.host, "deep.eu.api.other.test")
        self.assertEqual(error.redacted_host, "other.test")
        self.assertNotIn("deep.eu.api", str(error))
        self.assertIn("other.test", error.log_line())

    def test_resolution_error_type_is_blocked(self):
        guard = EgressGuard(["example.com"], resolver=lambda h, p: (_ for _ in ()).throw(
            OSError("boom")))
        with self.assertRaises(EgressResolutionError) as ctx:
            guard.enforce("https://example.com/")
        self.assertIn("example.com", str(ctx.exception))

    def test_redact_handles_multi_label_suffixes_and_ips(self):
        self.assertEqual(redact_host("api.example.co.uk"), "example.co.uk")
        self.assertEqual(redact_host("a.b.example.com"), "example.com")
        self.assertEqual(redact_host("169.254.169.254"), "169.254.169.254")
        self.assertEqual(redact_host(""), "")

    def test_address_classes(self):
        self.assertEqual(address_class(PUBLIC), "public")
        self.assertEqual(address_class("127.0.0.1"), "loopback")
        self.assertEqual(address_class("10.0.0.1"), "private")
        self.assertEqual(address_class("169.254.1.1"), "link_local")
        self.assertEqual(address_class("169.254.169.254"), "metadata")
        self.assertEqual(address_class("0.0.0.0"), "unspecified")
        self.assertEqual(address_class("not-an-ip"), "reserved")


class GateIntegrationTests(unittest.TestCase):
    def test_blocked_domain_is_a_hard_block_not_an_ask(self):
        guard = world()
        risk, decision, reason = classify(
            Action(kind="navigate", target="https://meta.example.com/"), egress=guard)
        self.assertIs(decision, GateDecision.BLOCK)
        self.assertIn("egress:", reason)
        self.assertNotIn("meta.example.com", reason)  # redacted to registrable form? see below
        self.assertIn("example.com", reason)

    def test_unlisted_domain_requires_confirmation_naming_the_host(self):
        guard = world()
        risk, decision, reason = classify(
            Action(kind="navigate", target="https://other.test/login"), egress=guard)
        self.assertIs(decision, GateDecision.CONFIRM)
        self.assertIs(risk, Risk.WRITE)
        self.assertIn("other.test", reason)

    def test_allowlisted_domain_passes_the_gate(self):
        risk, decision, reason = classify(
            Action(kind="open", target="https://example.com/"), egress=world())
        self.assertIs(decision, GateDecision.ALLOW)

    def test_gate_without_egress_is_unchanged(self):
        risk, decision, _ = classify(Action(kind="open", target="https://example.com/"))
        self.assertIs(decision, GateDecision.ALLOW)


if __name__ == "__main__":
    unittest.main()
