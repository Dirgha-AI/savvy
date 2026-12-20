"""Ed25519 tests: RFC 8032 section 7.1 vectors and fail-closed verification."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy import ed25519  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ed25519_vectors.json"


class Rfc8032Tests(unittest.TestCase):
    def setUp(self):
        self.vectors = json.loads(FIXTURE.read_text(encoding="utf-8"))["rfc8032_section_7_1"]

    def test_public_key_and_signature_match_vectors(self):
        for case in self.vectors:
            with self.subTest(case=case["name"]):
                seed = bytes.fromhex(case["seed_hex"])
                message = bytes.fromhex(case["message_hex"])
                expected_pub = bytes.fromhex(case["public_key_hex"])
                expected_sig = bytes.fromhex(case["signature_hex"])
                self.assertEqual(ed25519.public_key(seed), expected_pub)
                self.assertEqual(ed25519.sign(seed, message), expected_sig)
                self.assertTrue(ed25519.verify(expected_pub, message, expected_sig))

    def test_bad_message_signature_or_key_rejected(self):
        case = self.vectors[1]
        seed = bytes.fromhex(case["seed_hex"])
        pub = bytes.fromhex(case["public_key_hex"])
        message = bytes.fromhex(case["message_hex"])
        sig = bytes.fromhex(case["signature_hex"])
        other_pub = ed25519.public_key(bytes([1]) * 32)
        self.assertFalse(ed25519.verify(pub, message + b"!", sig))
        flipped = bytearray(sig)
        flipped[0] ^= 1
        self.assertFalse(ed25519.verify(pub, message, bytes(flipped)))
        self.assertFalse(ed25519.verify(other_pub, message, sig))
        self.assertTrue(ed25519.verify(ed25519.public_key(seed), message, sig))


class Ed25519ValidationTests(unittest.TestCase):
    def test_bad_seed_length_raises(self):
        for bad in (b"", b"x" * 31, b"x" * 33):
            with self.subTest(length=len(bad)):
                with self.assertRaises(ValueError):
                    ed25519.public_key(bad)
                with self.assertRaises(ValueError):
                    ed25519.sign(bad, b"m")

    def test_malformed_verify_inputs_return_false(self):
        seed = bytes([2]) * 32
        pub = ed25519.public_key(seed)
        sig = ed25519.sign(seed, b"msg")
        self.assertFalse(ed25519.verify(pub[:-1], b"msg", sig))
        self.assertFalse(ed25519.verify(pub, b"msg", sig[:-1]))
        self.assertFalse(ed25519.verify("not-bytes", b"msg", sig))
        self.assertFalse(ed25519.verify(pub, "not-bytes", sig))
        self.assertFalse(ed25519.verify(pub, b"msg", None))

    def test_s_out_of_range_rejected(self):
        seed = bytes([3]) * 32
        pub = ed25519.public_key(seed)
        sig = bytearray(ed25519.sign(seed, b"msg"))
        sig[32:] = ed25519.L.to_bytes(32, "little")
        self.assertFalse(ed25519.verify(pub, b"msg", bytes(sig)))

    def test_non_canonical_y_rejected(self):
        pub = bytearray(ed25519.public_key(bytes([4]) * 32))
        pub = bytes([0xFF]) * 32  # y >= p
        sig = ed25519.sign(bytes([4]) * 32, b"msg")
        self.assertFalse(ed25519.verify(pub, b"msg", sig))

    def test_sign_is_deterministic(self):
        seed = bytes(range(32))
        self.assertEqual(ed25519.sign(seed, b"abc"), ed25519.sign(seed, b"abc"))


if __name__ == "__main__":
    unittest.main()
