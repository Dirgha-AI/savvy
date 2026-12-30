"""TOTP tests: RFC 6238 vectors, skew, redaction, placeholder resolution, refusals."""
from __future__ import annotations

import base64
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.totp import (  # noqa: E402
    InvalidPlaceholder, InvalidSecret, TotpError, TotpProvider, UnknownHandle,
    decode_secret, hotp, resolve_placeholders, totp,
)

SHA1_SECRET = b"12345678901234567890"
SHA256_SECRET = b"12345678901234567890123456789012"
SHA512_SECRET = b"1234567890123456789012345678901234567890123456789012345678901234"


def b32(raw: bytes) -> str:
    return base64.b32encode(raw).decode()


class RfcVectorTests(unittest.TestCase):
    # RFC 6238 Appendix B, 8-digit codes.
    def test_sha1_vectors(self):
        secret = b32(SHA1_SECRET)
        for at, expected in ((59, "94287082"), (1111111109, "07081804"),
                             (1111111111, "14050471"), (1234567890, "89005924"),
                             (2000000000, "69279037"), (20000000000, "65353130")):
            with self.subTest(at=at):
                self.assertEqual(totp(secret, at * 1000, digits=8), expected)

    def test_sha256_vectors(self):
        secret = b32(SHA256_SECRET)
        for at, expected in ((59, "46119246"), (1111111109, "68084774"),
                             (1111111111, "67062674"), (1234567890, "91819424"),
                             (2000000000, "90698825"), (20000000000, "77737706")):
            with self.subTest(at=at):
                self.assertEqual(totp(secret, at * 1000, digits=8, algorithm="sha256"), expected)

    def test_sha512_vectors(self):
        secret = b32(SHA512_SECRET)
        for at, expected in ((59, "90693936"), (1111111109, "25091201"),
                             (1111111111, "99943326"), (1234567890, "93441116"),
                             (2000000000, "38618901"), (20000000000, "47863826")):
            with self.subTest(at=at):
                self.assertEqual(totp(secret, at * 1000, digits=8, algorithm="sha512"), expected)

    def test_default_six_digit_code_is_suffix(self):
        secret = b32(SHA1_SECRET)
        self.assertEqual(totp(secret, 59_000), "287082")
        self.assertEqual(hotp(SHA1_SECRET, 1), "287082")


class SecretAndInputTests(unittest.TestCase):
    def test_decode_tolerates_case_spaces_dashes(self):
        raw = b32(SHA1_SECRET)
        spaced = " ".join(raw.lower()[i:i + 4] for i in range(0, len(raw), 4))
        self.assertEqual(decode_secret(spaced), SHA1_SECRET)
        self.assertEqual(decode_secret(raw.rstrip("=")), SHA1_SECRET)

    def test_invalid_secret_refused(self):
        for bad in ("", "   ", "not-base32!!", None):
            with self.subTest(bad=bad), self.assertRaises(InvalidSecret):
                decode_secret(bad)

    def test_parameter_validation(self):
        secret = b32(SHA1_SECRET)
        with self.assertRaises(TotpError):
            totp(secret, 0, digits=5)
        with self.assertRaises(TotpError):
            totp(secret, 0, period=0)
        with self.assertRaises(TotpError):
            totp(secret, 0, algorithm="md5")
        with self.assertRaises(TotpError):
            totp(secret, -1)
        with self.assertRaises(TotpError):
            hotp(SHA1_SECRET, -1)


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.secret = b32(SHA1_SECRET)
        self.store = {"work-sso": self.secret}
        self.provider = TotpProvider(lambda h: self.store.get(h), clock_ms=lambda: 59_000)

    def test_code_validity_window_and_redaction(self):
        code = self.provider.code("work-sso")
        self.assertEqual((code.value, code.step, code.valid_until_ms), ("287082", 1, 60_000))
        self.assertNotIn("287082", repr(code))
        self.assertNotIn("287082", str(code))
        self.assertIn("work-sso", str(code))

    def test_unknown_handle_refused(self):
        with self.assertRaises(UnknownHandle):
            self.provider.code("missing")

    def test_verify_with_skew_window(self):
        code = self.provider.code("work-sso", at_ms=59_000).value
        self.assertTrue(self.provider.verify("work-sso", code, at_ms=59_000))
        self.assertTrue(self.provider.verify("work-sso", code, at_ms=59_000 + 30_000))
        self.assertTrue(self.provider.verify("work-sso", code, at_ms=59_000 - 30_000))
        self.assertFalse(self.provider.verify("work-sso", code, at_ms=59_000 + 60_000))
        self.assertFalse(self.provider.verify("work-sso", code, at_ms=59_000 + 30_000, skew=0))
        self.assertFalse(self.provider.verify("work-sso", "abcdef", at_ms=59_000))
        self.assertFalse(self.provider.verify("work-sso", "", at_ms=59_000))
        self.assertFalse(self.provider.verify("work-sso", "\u0662\u0668\u0667\u0660\u0668\u0662", at_ms=59_000))

    def test_verify_at_step_zero_skips_negative_steps(self):
        self.assertTrue(self.provider.verify("work-sso", "287082", at_ms=0, skew=1))
        self.assertFalse(self.provider.verify("work-sso", "287082", at_ms=0, skew=0))

    def test_provider_constructor_validation(self):
        with self.assertRaises(TotpError):
            TotpProvider(lambda h: None, digits=4)
        with self.assertRaises(TotpError):
            TotpProvider(lambda h: None, period=0)
        with self.assertRaises(TotpError):
            TotpProvider(lambda h: None, algorithm="md5")


class PlaceholderTests(unittest.TestCase):
    def setUp(self):
        self.secret = b32(SHA1_SECRET)
        self.provider = TotpProvider(lambda h: self.secret if h == "work-sso" else None)

    def test_placeholders_are_resolved_at_dispatch(self):
        text = "type {{totp:work-sso}} then press Enter"
        self.assertEqual(resolve_placeholders(text, self.provider, at_ms=59_000),
                         "type 287082 then press Enter")
        self.assertEqual(resolve_placeholders("no placeholder", self.provider, at_ms=59_000),
                         "no placeholder")

    def test_malformed_and_unknown_placeholders_fail_closed(self):
        with self.assertRaises(InvalidPlaceholder):
            resolve_placeholders("type {{totp:}}", self.provider, at_ms=59_000)
        with self.assertRaises(InvalidPlaceholder):
            resolve_placeholders("type {{totp:bad handle}}", self.provider, at_ms=59_000)
        with self.assertRaises(UnknownHandle):
            resolve_placeholders("type {{totp:missing}}", self.provider, at_ms=59_000)
        with self.assertRaises(InvalidPlaceholder):
            resolve_placeholders("type {{TOTP:work-sso}}", self.provider, at_ms=59_000)
        with self.assertRaises(InvalidPlaceholder):
            resolve_placeholders("type {{totp:work-sso", self.provider, at_ms=59_000)


if __name__ == "__main__":
    unittest.main()
