"""Fail-closed egress domain guard for browser and transport actions.

Why this is not :mod:`savvy.gate`'s ``DomainGuard``: that guard is a stateless
shape check on one URL string (scheme, userinfo, IP literal, internal hostname,
allow/deny patterns where an exact pattern also covers subdomains). This module
answers the *session* question instead - may this session reach this host, must
a human be asked, or is it refused - and it has to survive DNS rebinding and
redirects, so it resolves the target before deciding and re-validates every
redirect hop.

Invariants, all fail closed:

1. **Deny by default.** A session allowlist holds exact hosts and explicit
   ``*.example.com`` subdomain wildcards only. A bare ``*`` is rejected when the
   allowlist is built, never treated as "allow everything".
2. **Scheme.** ``https`` anywhere; ``http`` only to loopback/localhost.
3. **Addresses.** No IP literals except loopback. A hostname is resolved and
   every resolved address must be public: private, loopback, link-local,
   metadata (``169.254.169.254``), unspecified, multicast, reserved and any
   other non-global address are refused. That check is what stops DNS
   rebinding, because the guard resolves the name rather than trusting it.
4. **Resolution failure is a block.** An empty or failed lookup never allows.
5. **Redaction.** Log lines and exception messages carry the registrable
   domain only; the exact host is kept for the human approval prompt.

The resolver is injected (``AddressResolver``) so tests never touch DNS and
production wiring passes :func:`socket_resolver`.
"""
from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Iterable, Sequence
from urllib.parse import urljoin, urlsplit

#: ``(host, port) -> resolved IP strings``. Injected; tests pass a fake.
AddressResolver = Callable[[str, int], Sequence[str]]

_SAFE_PORTS = {"http": 80, "https": 443}
_ALLOWED_SCHEMES = ("http", "https")

#: Cloud metadata endpoints. Checked before the generic address classes so the
#: refusal names the real problem instead of "link-local".
_METADATA_ADDRESSES = frozenset({
    "169.254.169.254",  # AWS/GCP/Azure/Oracle instance metadata
    "169.254.170.2",    # AWS ECS task metadata
    "100.100.100.200",  # Alibaba Cloud metadata
    "fd00:ec2::254",    # AWS IPv6 metadata
    "::ffff:169.254.169.254",
})

_LOOPBACK_NAMES = frozenset({
    "localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback",
})

#: Second-level labels that make a registrable domain three labels wide. Not a
#: full public-suffix list on purpose: logs only need "close enough to the
#: registrable name", and a wrong guess may never widen what is allowed.
_MULTI_LABEL_SUFFIXES = frozenset({
    "co.uk", "org.uk", "ac.uk", "gov.uk", "co.in", "net.in", "org.in",
    "co.jp", "ne.jp", "com.au", "net.au", "org.au", "co.nz", "com.br",
    "com.cn", "com.mx", "co.za", "com.sg", "co.kr", "com.tr", "com.hk",
    "co.id", "com.ar", "com.co", "com.tw", "co.il", "com.my", "co.th",
    "com.ph", "com.ua", "com.pl", "com.es", "co.no", "com.pt",
})

_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_WILDCARD_PREFIX = "*."


class EgressDecision(Enum):
    """Outcome of one egress check."""

    ALLOW = "allow"
    APPROVAL_REQUIRED = "approval_required"
    BLOCKED = "blocked"


class InvalidAllowlistEntry(ValueError):
    """An allowlist entry is not a host or ``*.domain`` pattern.

    Raised at construction time: a typo must never quietly widen the allowlist
    to "everything".
    """


# --- host redaction --------------------------------------------------------


def registrable_domain(host: str) -> str:
    """Return the registrable domain of ``host`` for log lines.

    ``deep.eu.api.example.co.uk`` -> ``example.co.uk``; IP literals come back
    unchanged (they are already as specific as a log needs and are never
    secrets).
    """
    text = str(host or "").strip().strip("[]").rstrip(".").lower()
    if not text:
        return ""
    try:
        ipaddress.ip_address(text.split("%", 1)[0])
        return text
    except ValueError:
        pass
    labels = [label for label in text.split(".") if label]
    if len(labels) <= 2:
        return ".".join(labels)
    if ".".join(labels[-2:]) in _MULTI_LABEL_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


#: Alias kept for call sites that read better as a verb.
redact_host = registrable_domain


# --- typed errors ----------------------------------------------------------


class EgressError(Exception):
    """Base egress failure; ``str()`` is safe to log (redacted host)."""

    reason_code = "egress_error"

    def __init__(self, host: str, detail: str = "") -> None:
        self.host = str(host or "")
        self.redacted_host = redact_host(self.host)
        self.detail = str(detail or "")
        super().__init__(self.log_line())

    def log_line(self) -> str:
        suffix = f" ({self.detail})" if self.detail else ""
        return f"{self.reason_code} host={self.redacted_host}{suffix}"


class EgressBlockedError(EgressError):
    """The host or hop is refused outright; never becomes an approval."""

    reason_code = "egress_blocked"


class EgressResolutionError(EgressBlockedError):
    """DNS lookup failed or returned nothing: refused, not retried as allow."""

    reason_code = "egress_resolution_failed"


class EgressApprovalRequired(EgressError):
    """The host is not allowlisted and needs one approval naming the exact host."""

    reason_code = "egress_approval_required"


# --- address classification ------------------------------------------------


def address_class(address: str) -> str:
    """Classify one resolved address as public or one of the refused classes."""
    try:
        ip = ipaddress.ip_address(str(address).strip().strip("[]").split("%", 1)[0])
    except ValueError:
        return "reserved"  # unparseable address: refuse it
    if str(ip) in _METADATA_ADDRESSES:
        return "metadata"
    if ip.is_loopback:
        return "loopback"
    if ip.is_link_local:
        return "link_local"
    if ip.is_unspecified:
        return "unspecified"
    if ip.is_private:
        return "private"
    if ip.is_multicast:
        return "multicast"
    if ip.is_reserved or not ip.is_global:
        return "reserved"
    return "public"


def _parse_ip_literal(host: str) -> ipaddress._BaseAddress | None:
    try:
        return ipaddress.ip_address(str(host).strip("[]"))
    except ValueError:
        return None


# --- allowlist -------------------------------------------------------------


def _normalise_entry(entry: str) -> str:
    if not isinstance(entry, str):
        raise InvalidAllowlistEntry(
            f"allowlist entry must be a string, got {type(entry).__name__}")
    text = entry.strip().lower().rstrip(".")
    if not text:
        raise InvalidAllowlistEntry("allowlist entry is empty")
    if text == "*":
        raise InvalidAllowlistEntry(
            "bare wildcard '*' is not a host pattern; list exact hosts "
            "or '*.domain.tld'")
    if "://" in text or any(ch in text for ch in "/@?#:"):
        raise InvalidAllowlistEntry(
            f"allowlist entry must be a bare host or '*.domain.tld', got {entry!r}")
    if any(ord(ch) > 127 for ch in text):
        raise InvalidAllowlistEntry(
            f"allowlist entry must be ASCII/punycode, got {entry!r}")
    wildcard = text.startswith(_WILDCARD_PREFIX)
    body = text[len(_WILDCARD_PREFIX):] if wildcard else text
    if "*" in body:
        raise InvalidAllowlistEntry(
            f"wildcard is only allowed as a leading '*.', got {entry!r}")
    labels = body.split(".")
    if len(labels) < 2:
        raise InvalidAllowlistEntry(
            f"allowlist entry must be fully qualified (contain a dot), got {entry!r}")
    for label in labels:
        if not _LABEL_RE.fullmatch(label):
            raise InvalidAllowlistEntry(
                f"allowlist entry has an invalid label {label!r} in {entry!r}")
    return text


class SessionAllowlist:
    """Exact hosts plus explicit ``*.example.com`` subdomain wildcards.

    An exact entry permits that host only - a subdomain needs its own entry or a
    wildcard that covers it. A wildcard permits strict subdomains and not the
    apex, so ``*.example.com`` never silently approves ``example.com``.
    """

    def __init__(self, hosts: Iterable[str] = ()) -> None:
        if isinstance(hosts, (str, bytes)):
            raise InvalidAllowlistEntry(
                "pass a sequence of hosts, not a single string")
        self.entries: tuple[str, ...] = tuple(
            dict.fromkeys(_normalise_entry(host) for host in hosts))
        self._exact = frozenset(
            entry for entry in self.entries if not entry.startswith(_WILDCARD_PREFIX))
        self._wildcards = tuple(
            entry[len(_WILDCARD_PREFIX):]
            for entry in self.entries if entry.startswith(_WILDCARD_PREFIX))

    def __len__(self) -> int:
        return len(self.entries)

    def __iter__(self):
        return iter(self.entries)

    def permits(self, host: str) -> bool:
        text = str(host or "").strip().lower().rstrip(".")
        if not text:
            return False
        if text in self._exact:
            return True
        return any(
            text != suffix and text.endswith("." + suffix)
            for suffix in self._wildcards)


# --- verdict ---------------------------------------------------------------


@dataclass(frozen=True)
class EgressVerdict:
    """One checked URL: allowed, needs one approval, or blocked."""

    decision: EgressDecision
    reason_code: str
    host: str = ""

    @property
    def allowed(self) -> bool:
        return self.decision is EgressDecision.ALLOW

    @property
    def redacted_host(self) -> str:
        return redact_host(self.host)

    def approval_reason(self) -> str:
        """Approval text shown to the human: the exact host, never redacted."""
        return (f"egress: unlisted host {self.host!r} needs one-time approval")

    def block_reason(self) -> str:
        """Block text safe for receipts and logs (registrable domain only)."""
        return f"egress: {self.reason_code} ({self.redacted_host})"

    def error(self) -> EgressError | None:
        """Raise-ready error for a non-allow verdict, else ``None``."""
        if self.decision is EgressDecision.BLOCKED:
            if self.reason_code.startswith("dns_"):
                return EgressResolutionError(self.host, self.reason_code)
            return EgressBlockedError(self.host, self.reason_code)
        if self.decision is EgressDecision.APPROVAL_REQUIRED:
            return EgressApprovalRequired(self.host, self.reason_code)
        return None


def _blocked(host: str, reason_code: str) -> EgressVerdict:
    return EgressVerdict(EgressDecision.BLOCKED, reason_code, host)


# --- resolver --------------------------------------------------------------


def socket_resolver(host: str, port: int) -> tuple[str, ...]:
    """Production :data:`AddressResolver` over ``getaddrinfo``.

    ``socket`` is imported here, not at module scope: importing this module must
    not add a network module to ``sys.modules`` (see
    ``tests/test_voice_offline.py``).
    """
    import socket

    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses: list[str] = []
    for info in infos:
        address = ""
        if isinstance(info, tuple) and len(info) > 4 and isinstance(info[4], tuple):
            address = str(info[4][0] or "").strip()
        if address and address not in addresses:
            addresses.append(address)
    return tuple(addresses)


# --- guard -----------------------------------------------------------------


class EgressGuard:
    """Per-session egress policy: allowlist, scheme, address and redirect rules.

    ``allowlist`` may be a :class:`SessionAllowlist`, a sequence of patterns, or
    ``None`` (an empty allowlist: every host outside loopback needs approval).
    """

    def __init__(
        self,
        allowlist: SessionAllowlist | Iterable[str] | None = None,
        *,
        resolver: AddressResolver | None = None,
        allow_loopback_http: bool = True,
        max_redirects: int = 5,
    ) -> None:
        if allowlist is None:
            allowlist = SessionAllowlist(())
        elif not isinstance(allowlist, SessionAllowlist):
            allowlist = SessionAllowlist(allowlist)
        self.allowlist = allowlist
        self.resolver: AddressResolver = resolver or socket_resolver
        self.allow_loopback_http = bool(allow_loopback_http)
        self.max_redirects = max(0, int(max_redirects))

    # -- public API -------------------------------------------------------
    def check_url(self, url: str, *, base: str = "") -> EgressVerdict:
        """Decide one URL. Relative URLs resolve against ``base`` first."""
        raw = "" if url is None else str(url).strip()
        if base:
            raw = urljoin(str(base).strip(), raw)
        verdict = self._shape_check(raw)
        if verdict is not None:
            return verdict
        parts = urlsplit(raw if "://" in raw else f"https://{raw}")
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").strip().rstrip(".").lower()
        try:
            port = parts.port
        except ValueError:
            return _blocked(host, "invalid_port")
        if port is None:
            port = _SAFE_PORTS[scheme]
        return self._check_target(scheme, host, port, raw)

    def check_redirect(self, current_url: str, location: str) -> EgressVerdict:
        """Re-validate a redirect ``Location`` against the URL that sent it."""
        target = str(location or "").strip()
        if not target:
            return _blocked(_host_of(current_url), "redirect_missing_location")
        return self.check_url(target, base=current_url)

    def check_chain(
        self,
        urls: Sequence[str],
        *,
        start: str = "",
    ) -> tuple[EgressVerdict, ...]:
        """Validate a redirect chain hop by hop; stop at the first refusal.

        Returns the verdicts checked so far, ending with the refusing one. Use
        :meth:`enforce_chain` when the caller wants an exception instead.
        """
        hops = [str(url or "").strip() for url in urls if str(url or "").strip()]
        verdicts: list[EgressVerdict] = []
        if len(hops) > self.max_redirects + 1:
            verdicts.append(_blocked(_host_of(hops[-1] if hops else start),
                                     "too_many_redirects"))
            return tuple(verdicts)
        current = str(start or "").strip()
        for hop in hops:
            verdict = self.check_url(hop, base=current) if current else self.check_url(hop)
            verdicts.append(verdict)
            if not verdict.allowed:
                return tuple(verdicts)
            current = hop
        return tuple(verdicts)

    def enforce(self, url: str, *, base: str = "") -> EgressVerdict:
        """Check one URL and raise the typed error for any non-allow verdict."""
        verdict = self.check_url(url, base=base)
        error = verdict.error()
        if error is not None:
            raise error
        return verdict

    def enforce_chain(self, urls: Sequence[str], *, start: str = "") -> tuple[EgressVerdict, ...]:
        """Validate a chain and raise on the first non-allow hop."""
        verdicts = self.check_chain(urls, start=start)
        if verdicts and not verdicts[-1].allowed:
            error = verdicts[-1].error()
            if error is not None:
                raise error
        return verdicts

    # -- internals --------------------------------------------------------
    def _shape_check(self, raw: str) -> EgressVerdict | None:
        """Reject malformed URLs before anything is parsed or resolved."""
        if not raw:
            return _blocked("", "empty_url")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
            return _blocked("", "control_character")
        if "\\" in raw:
            return _blocked("", "backslash_in_url")
        try:
            parts = urlsplit(raw if "://" in raw else f"https://{raw}")
        except ValueError:
            return _blocked("", "malformed_url")
        host = (parts.hostname or "").strip().rstrip(".").lower()
        if parts.username is not None or parts.password is not None:
            return _blocked(host, "userinfo_in_url")
        if not host:
            return _blocked("", "missing_host")
        if any(ord(ch) > 127 for ch in host):
            return _blocked(host, "non_ascii_host")
        if any(ch.isspace() for ch in host):
            return _blocked(host, "malformed_host")
        if not host or ".." in host or host.startswith(".") or len(host) > 253:
            return _blocked(host, "malformed_host")
        scheme = parts.scheme.lower()
        if scheme not in _ALLOWED_SCHEMES:
            return _blocked(host, f"scheme_{scheme or 'missing'}")
        return None

    def _check_target(self, scheme: str, host: str, port: int, raw: str) -> EgressVerdict:
        literal = _parse_ip_literal(host)
        loopback_name = host in _LOOPBACK_NAMES or host.endswith(".localhost")
        if loopback_name or (literal is not None and literal.is_loopback):
            if scheme == "http" and not self.allow_loopback_http:
                return _blocked(host, "http_loopback_disabled")
            return EgressVerdict(EgressDecision.ALLOW, "loopback", host)
        if literal is not None:
            # Every non-loopback literal is refused; there is no public-IP
            # escape hatch because a literal bypasses the name policy.
            return _blocked(host, f"ip_literal_{address_class(host)}")
        if scheme == "http":
            # Plaintext http is loopback-only; anything else must be https.
            return _blocked(host, "scheme_http")

        try:
            addresses = self._resolve(host, port)
        except EgressResolutionError as exc:
            return _blocked(host, f"dns_{exc.detail or 'failed'}")
        for address in addresses:
            kind = address_class(address)
            if kind != "public":
                # The name pointed at an internal target: DNS rebinding.
                return _blocked(host, f"resolved_{kind}")
        if self.allowlist.permits(host):
            return EgressVerdict(EgressDecision.ALLOW, "allowlisted", host)
        return EgressVerdict(
            EgressDecision.APPROVAL_REQUIRED, "unlisted_host", host)

    def _resolve(self, host: str, port: int) -> tuple[str, ...]:
        """Resolve ``host``; a failure or empty answer is a refusal, not a retry."""
        try:
            resolved = self.resolver(host, port)
        except (OSError, ValueError, UnicodeError) as exc:
            raise EgressResolutionError(host, type(exc).__name__) from exc
        addresses = tuple(
            str(address).strip() for address in (resolved or ()) if str(address).strip())
        if not addresses:
            raise EgressResolutionError(host, "no_addresses")
        return addresses


def _host_of(url: str) -> str:
    try:
        return (urlsplit(str(url or "")).hostname or "").strip().rstrip(".").lower()
    except ValueError:
        return ""


def check_url_candidates(
    candidates: Iterable[str],
    guard: EgressGuard,
) -> EgressVerdict | None:
    """First non-allow verdict across ``candidates``; ``None`` when all allow."""
    seen: set[str] = set()
    for candidate in candidates:
        text = str(candidate or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        verdict = guard.check_url(text)
        if not verdict.allowed:
            return verdict
    return None
