"""InstaBox transport tests: URL policy, key handling, redirects. No network."""
import io
import sys
import unittest
import urllib.error
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from savvy.instabox import (  # noqa: E402
    InstaboxAuthError,
    InstaboxProtocolError,
    InstaboxResponse,
    InstaboxValidationError,
    UrllibInstaboxTransport,
    _RefuseRedirects,
)


class TransportTests(unittest.TestCase):
    def test_base_url_must_be_https_or_loopback(self):
        with self.assertRaises(ValueError):
            UrllibInstaboxTransport("http://api.instabox.sh")
        UrllibInstaboxTransport("http://127.0.0.1:9999")
        UrllibInstaboxTransport("https://api.instabox.sh")

    def test_repr_masks_the_api_key(self):
        transport = UrllibInstaboxTransport("https://api.instabox.sh", api_key="ibk_supersecret")
        self.assertNotIn("ibk_supersecret", repr(transport))
        self.assertIn("auth=set", repr(transport))

    def test_missing_key_fails_closed_before_any_request(self):
        transport = UrllibInstaboxTransport("https://api.instabox.sh")
        with self.assertRaises(InstaboxAuthError):
            transport.request("GET", "/v1/machines")

    def test_path_validation_rejects_traversal_and_queries(self):
        transport = UrllibInstaboxTransport("https://api.instabox.sh", api_key="ibk_x")
        for bad in ("v1/machines", "/v1/../admin", "/v1/machines?x=1", "/v1/machines#f"):
            with self.assertRaises(InstaboxValidationError):
                transport.request("GET", bad)

    def test_response_sanitizes_headers_and_rejects_bad_json(self):
        response = InstaboxResponse(200, {"X-API-Key": "ibk_secret", "Content-Type": "application/json"}, b"{}")
        self.assertNotIn("X-API-Key", response.headers)
        self.assertEqual(response.json(), {})
        with self.assertRaises(InstaboxProtocolError):
            InstaboxResponse(200, {}, b"not json").json()

    def test_redirects_are_refused_so_the_key_never_leaves_the_origin(self):
        self.assertIsNone(_RefuseRedirects().redirect_request(None, None, 302, "Found", {}, "https://evil.invalid/"))

        class RedirectingOpener:
            def open(self, request, timeout=None):
                raise urllib.error.HTTPError(request.full_url, 302, "Found", {}, io.BytesIO(b""))

        transport = UrllibInstaboxTransport("https://api.instabox.sh", api_key="ibk_probe")
        transport._opener = RedirectingOpener()
        with self.assertRaises(InstaboxProtocolError) as caught:
            transport.request("GET", "/v1/machines")
        self.assertEqual(caught.exception.code, "bad_response")
        self.assertEqual(caught.exception.status, 302)


if __name__ == "__main__":
    unittest.main()
