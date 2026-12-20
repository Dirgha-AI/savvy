"""RFC 8785 JCS tests: frozen vectors, number formatting, key order, rejection."""
import json
import math
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.jcs import canonical_jcs  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "jcs_vectors.json"


class JcsVectorTests(unittest.TestCase):
    def setUp(self):
        self.vectors = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def test_rfc8785_number_vectors(self):
        for case in self.vectors["rfc8785"]:
            with self.subTest(description=case["description"], value=case["value"]):
                self.assertEqual(
                    canonical_jcs(case["value"]).decode("utf-8"), case["canonical"]
                )

    def test_numbers_array_vector(self):
        case = self.vectors["numbers_array"]
        self.assertEqual(canonical_jcs(case["value"]).decode("utf-8"), case["canonical"])

    def test_key_order_and_escaping_vectors(self):
        for case in self.vectors["key_order"]:
            with self.subTest(description=case["description"]):
                self.assertEqual(
                    canonical_jcs(case["value"]).decode("utf-8"), case["canonical"]
                )

    def test_utf16_key_sort_puts_supplementary_before_e000(self):
        encoded = canonical_jcs({"\ue000": 2, "\U0001f600": 1})
        self.assertEqual(encoded.decode("utf-8"), '{"\U0001f600":1,"\ue000":2}')


class JcsRejectionTests(unittest.TestCase):
    def test_nan_and_infinity_rejected(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    canonical_jcs({"x": value})

    def test_non_string_key_rejected(self):
        with self.assertRaises(TypeError):
            canonical_jcs({1: "x"})

    def test_unpaired_surrogate_rejected(self):
        with self.assertRaises(ValueError):
            canonical_jcs({"x": "\ud800"})
        with self.assertRaises(ValueError):
            canonical_jcs({"\udc00": 1})

    def test_unsupported_type_rejected(self):
        with self.assertRaises(TypeError):
            canonical_jcs({"x": object()})

    def test_minimal_escaping(self):
        self.assertEqual(canonical_jcs("a/b"), b'"a/b"')
        self.assertEqual(canonical_jcs("\u0000\u0008\u000c\u000a\u000d\u0009"),
                         b'"\\u0000\\b\\f\\n\\r\\t"')
        self.assertEqual(canonical_jcs("caf\u00e9"), '"caf\u00e9"'.encode("utf-8"))


class JcsPropertyTests(unittest.TestCase):
    @staticmethod
    def _payload(rng):
        keys = ["a", "b", "z", "\u00e9", "\U0001f600", "\ue000", "k1", "k2"]
        out = {}
        for _ in range(rng.randint(0, 6)):
            key = rng.choice(keys)
            choice = rng.randint(0, 5)
            if choice == 0:
                out[key] = rng.randint(-1000, 1000)
            elif choice == 1:
                out[key] = rng.choice([0.0, -0.0, 1.0, 1e-7, 1e21, 3.5])
            elif choice == 2:
                out[key] = rng.choice([True, False, None])
            elif choice == 3:
                out[key] = "".join(rng.choice("ab\u00e9\n\t\"\\") for _ in range(rng.randint(0, 5)))
            elif choice == 4:
                out[key] = [rng.randint(0, 9) for _ in range(rng.randint(0, 3))]
            else:
                out[key] = {"nested": rng.randint(0, 9)}
        return out

    def test_random_key_orders_give_identical_bytes(self):
        rng = random.Random(7)
        for _ in range(50):
            payload = self._payload(rng)
            items = list(payload.items())
            rng.shuffle(items)
            shuffled = dict(items)
            self.assertEqual(canonical_jcs(payload), canonical_jcs(shuffled))

    def test_jcs_is_idempotent_and_roundtrips(self):
        rng = random.Random(11)
        for _ in range(50):
            payload = self._payload(rng)
            encoded = canonical_jcs(payload)
            decoded = json.loads(encoded.decode("utf-8"))
            self.assertEqual(canonical_jcs(decoded), encoded)


if __name__ == "__main__":
    unittest.main()
