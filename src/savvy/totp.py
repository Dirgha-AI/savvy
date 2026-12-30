"""TOTP one-time codes (RFC 6238 / RFC 4226) for 2FA-gated logins.

Savvy's vault resolves static secret handles (``{{secret:name}}``) at the
actuator boundary. Many enterprise logins need a time-based one-time code
instead. This module turns a handle into a short-lived code at the moment of
dispatch, and never stores, logs or receipts the shared secret or the code:

- RFC 4648 base32 secrets, SHA-1 / SHA-256 / SHA-512, 6-8 digits, period 30s.
- ``verify`` accepts a +/- ``skew`` step window with a constant-time compare.
- ``resolve_placeholders`` replaces ``{{totp:handle}}`` in a plan or prompt
  right before dispatch, mirroring the static vault syntax; an unknown handle
  or malformed placeholder fails closed.
- ``OneTimeCode`` redacts its value in ``repr``/``str``; callers read ``.value``
  explicitly at the dispatch point.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import struct
import time
from dataclasses import dataclass, field
from typing import Callable

DEFAULT_DIGITS = 6
DEFAULT_PERIOD = 30
ALLOWED_DIGITS = (6, 7, 8)
ALGORITHMS = {"sha1": hashlib.sha1, "sha256": hashlib.sha256, "sha512": hashlib.sha512}
_PLACEHOLDER_RE = re.compile(r"\{\{totp:([A-Za-z0-9._-]{1,64})\}\}")


class TotpError(ValueError):
    """Base class for every typed TOTP failure; the message never carries a secret."""

    code = "totp_error"


class InvalidSecret(TotpError):
    code = "invalid_totp_secret"


class UnknownHandle(TotpError):
    code = "totp_handle_unknown"


class InvalidPlaceholder(TotpError):
    code = "totp_placeholder_invalid"


@dataclass(frozen=True)
class OneTimeCode:
    handle: str
    value: str = field(repr=False)
    step: int
    digits: int
    period: int

    @property
    def valid_until_ms(self) -> int:
        return (self.step + 1) * self.period * 1000

    def __str__(self) -> str:
        return f"OneTimeCode(handle={self.handle!r}, step={self.step}, value=REDACTED)"


def decode_secret(secret: str) -> bytes:
    """Decode a base32 TOTP secret; spaces and dashes are ignored, padding optional."""
    if not isinstance(secret, str):
        raise InvalidSecret("TOTP secret must be a string")
    cleaned = re.sub(r"[\s-]", "", secret).upper()
    if not cleaned:
        raise InvalidSecret("TOTP secret is empty")
    padding = "=" * (-len(cleaned) % 8)
    try:
        return base64.b32decode(cleaned + padding, casefold=True)
    except Exception as exc:
        raise InvalidSecret("TOTP secret is not valid base32") from exc


def hotp(secret: bytes, counter: int, *, digits: int = DEFAULT_DIGITS,
         algorithm: str = "sha1") -> str:
    """RFC 4226 HMAC one-time code for an integer counter."""
    if counter < 0:
        raise TotpError("counter must be non-negative")
    if digits not in ALLOWED_DIGITS:
        raise TotpError(f"digits must be one of {ALLOWED_DIGITS}")
    digest_name = algorithm.lower()
    if digest_name not in ALGORITHMS:
        raise TotpError(f"unsupported TOTP algorithm: {algorithm!r}")
    mac = hmac.new(secret, struct.pack(">Q", counter), ALGORITHMS[digest_name]).digest()
    offset = mac[-1] & 0x0F
    binary = struct.unpack(">I", mac[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(binary % (10 ** digits)).zfill(digits)


def totp(secret: str, at_ms: int, *, digits: int = DEFAULT_DIGITS, period: int = DEFAULT_PERIOD,
         algorithm: str = "sha1") -> str:
    """RFC 6238 time-based code for a base32 secret at an epoch-millisecond time."""
    if period <= 0:
        raise TotpError("period must be positive")
    if at_ms < 0:
        raise TotpError("time must be non-negative")
    return hotp(decode_secret(secret), int(at_ms // (period * 1000)),
                digits=digits, algorithm=algorithm)


class TotpProvider:
    """Resolve TOTP handles through an injected secret resolver.

    The resolver returns the base32 secret for a handle, or ``None`` when the
    handle is unknown. The provider keeps no secret state: each call resolves,
    computes and releases.
    """

    def __init__(self, resolver: Callable[[str], str | None], *, digits: int = DEFAULT_DIGITS,
                 period: int = DEFAULT_PERIOD, algorithm: str = "sha1",
                 clock_ms: Callable[[], int] | None = None) -> None:
        if digits not in ALLOWED_DIGITS:
            raise TotpError(f"digits must be one of {ALLOWED_DIGITS}")
        if period <= 0:
            raise TotpError("period must be positive")
        if algorithm.lower() not in ALGORITHMS:
            raise TotpError(f"unsupported TOTP algorithm: {algorithm!r}")
        self._resolver = resolver
        self.digits = digits
        self.period = period
        self.algorithm = algorithm.lower()
        self._clock_ms = clock_ms or (lambda: time.time_ns() // 1_000_000)

    def _secret(self, handle: str) -> str:
        secret = self._resolver(handle)
        if not secret:
            raise UnknownHandle(f"no TOTP secret for handle: {handle!r}")
        return secret

    def code(self, handle: str, at_ms: int | None = None) -> OneTimeCode:
        moment = self._clock_ms() if at_ms is None else int(at_ms)
        step = moment // (self.period * 1000)
        value = totp(self._secret(handle), moment, digits=self.digits,
                     period=self.period, algorithm=self.algorithm)
        return OneTimeCode(handle=handle, value=value, step=step,
                           digits=self.digits, period=self.period)

    def verify(self, handle: str, submitted: str, at_ms: int | None = None,
               skew: int = 1) -> bool:
        """Constant-time check of a submitted code within +/- ``skew`` steps."""
        if not isinstance(submitted, str) or not submitted.isascii() or not submitted.isdigit():
            return False
        moment = self._clock_ms() if at_ms is None else int(at_ms)
        secret = self._secret(handle)
        step = moment // (self.period * 1000)
        matched = False
        for delta in range(-skew, skew + 1):
            if step + delta < 0:
                continue
            candidate = hotp(decode_secret(secret), step + delta,
                             digits=self.digits, algorithm=self.algorithm)
            matched |= hmac.compare_digest(candidate, submitted)
        return matched


def resolve_placeholders(text: str, provider: TotpProvider, *, at_ms: int | None = None) -> str:
    """Replace ``{{totp:handle}}`` placeholders at the dispatch boundary.

    Mirrors the static vault's ``{{secret:handle}}`` syntax. Any placeholder
    that does not match the handle pattern fails closed instead of being left
    in the text for the model or the target page to see.
    """
    if not isinstance(text, str):
        raise InvalidPlaceholder("text must be a string")
    if re.search(r"\{\{totp:", text, re.IGNORECASE):
        for match in re.finditer(r"\{\{totp:[^}]*\}\}", text, re.IGNORECASE):
            if not _PLACEHOLDER_RE.fullmatch(match.group(0)):
                raise InvalidPlaceholder("malformed TOTP placeholder")

    def substitute(match: re.Match[str]) -> str:
        return provider.code(match.group(1), at_ms).value

    resolved = _PLACEHOLDER_RE.sub(substitute, text)
    if re.search(r"\{\{totp:", resolved, re.IGNORECASE):
        raise InvalidPlaceholder("unresolved TOTP placeholder")
    return resolved
