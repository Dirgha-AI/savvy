"""Egress checks for browser navigation and live transport redirect hops.

Why this is its own module: :mod:`savvy.egress` decides one URL. A browser
session also has to answer a question the guard cannot - *which* URLs became
the page after the transport followed redirects the caller never chose - and
that answer is needed by three call sites (the executor, the CDP transport and
the extension bridge). Keeping the hop logic here means one policy, not three.

Invariants, all fail closed:

1. **No guard, no change.** Every helper accepts ``None`` and then does
   nothing, so an executor constructed without a guard behaves exactly as
   before.
2. **A refusal is terminal.** The first refused hop raises; callers must not
   dispatch the request or continue the chain after it.
3. **Only real hops are re-validated.** Hop URLs are read from a transport
   result defensively: explicit hop keys and a reported final ``url`` that
   differs from the requested one. Anything that claims to be a redirect but
   cannot be read as a URL is refused, never skipped.
"""
from __future__ import annotations

from typing import Any

from .egress import (
    EgressBlockedError,
    EgressGuard,
    EgressVerdict,
    _host_of,
)

__all__ = [
    "NavigationEgress",
    "hop_urls",
    "REDIRECT_KEYS",
]

#: Result keys a transport may use to report the hops it followed.
REDIRECT_KEYS = ("redirects", "redirect_chain", "hops")

#: Per-hop dict keys that may hold the hop URL.
_HOP_URL_KEYS = ("url", "location", "target")


def _hop_text(entry: Any) -> str | None:
    """One hop's URL text, or ``None`` when the entry holds no usable URL."""
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict):
        for key in _HOP_URL_KEYS:
            value = entry.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def hop_urls(result: Any, requested: str = "") -> tuple[str, ...]:
    """Redirect hops a transport result reports, in order.

    ``requested`` is the URL the caller asked for: a final ``url`` equal to it
    is not a hop and is skipped, so a transport that echoes the request does
    not create a phantom redirect.
    """
    if not isinstance(result, dict):
        return ()
    hops: list[str] = []
    for key in REDIRECT_KEYS:
        raw = result.get(key)
        if not isinstance(raw, (list, tuple)):
            continue
        for entry in raw:
            text = _hop_text(entry)
            if text:
                hops.append(text)
        if hops:
            break
    final = result.get("url")
    if isinstance(final, str) and final.strip() and final.strip() != requested.strip():
        hops.append(final.strip())
    return tuple(hops)


class NavigationEgress:
    """Per-session navigation policy layered over an :class:`EgressGuard`.

    The object is thin on purpose: the guard owns the rules, this class owns
    the *sequence* (request, then every followed hop) and the refusal type.
    """

    def __init__(self, guard: EgressGuard) -> None:
        if guard is None:
            raise ValueError("NavigationEgress needs an EgressGuard")
        self.guard = guard

    def check(self, url: str, *, base: str = "") -> EgressVerdict:
        """Decide one URL without raising."""
        return self.guard.check_url(url, base=base)

    def require(self, url: str, *, base: str = "") -> EgressVerdict:
        """Decide one URL, raising the typed egress error on any non-allow."""
        return self.guard.enforce(url, base=base)

    def require_hops(self, current: str, hops: tuple[str, ...] | list[str]) -> tuple[EgressVerdict, ...]:
        """Re-validate a redirect chain hop by hop, stopping at the first refusal.

        Relative ``Location`` values resolve against the URL that sent them, so
        a chain cannot escape validation by using a relative hop.
        """
        verdicts: list[EgressVerdict] = []
        if len(hops) > self.guard.max_redirects:
            raise EgressBlockedError(_host_of(current), "too_many_redirects")
        for hop in hops:
            verdict = self.guard.check_redirect(current, hop)
            verdicts.append(verdict)
            error = verdict.error()
            if error is not None:
                raise error
            current = hop
        return tuple(verdicts)

    def require_result(self, requested: str, result: Any) -> tuple[EgressVerdict, ...]:
        """Re-validate every hop a transport reported for ``requested``."""
        return self.require_hops(requested, hop_urls(result, requested))

    def check_result(self, requested: str, result: Any) -> EgressVerdict | None:
        """First non-allow hop verdict for ``requested``, else ``None``."""
        for hop in hop_urls(result, requested):
            verdict = self.guard.check_redirect(requested, hop)
            if not verdict.allowed:
                return verdict
            requested = hop
        return None
