"""Privacy redaction tests: each pattern, ordering, idempotence, extras, counts."""
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.privacy import (  # noqa: E402
    Redaction,
    contains_sensitive,
    redact,
    redact_for_model,
    redact_for_receipt,
)


class RedactionShapeTests(unittest.TestCase):
    def test_dataclass_fields_and_total(self):
        result = Redaction(text="x", counts={"EMAIL": 2, "PAN": 1})
        self.assertEqual(result.text, "x")
        self.assertEqual(result.counts, {"EMAIL": 2, "PAN": 1})
        self.assertEqual(result.total, 3)

    def test_empty_defaults(self):
        result = Redaction(text="x")
        self.assertEqual(result.counts, {})
        self.assertEqual(result.total, 0)

    def test_empty_text(self):
        result = redact("")
        self.assertEqual(result.text, "")
        self.assertEqual(result.counts, {})
        self.assertEqual(result.total, 0)


class PatternTests(unittest.TestCase):
    def test_email(self):
        result = redact("mail salik@example.com now")
        self.assertEqual(result.text, "mail [EMAIL] now")
        self.assertEqual(result.counts, {"EMAIL": 1})
        self.assertEqual(result.total, 1)

    def test_aadhaar_spaced_and_bare(self):
        spaced = redact("Aadhaar: 1234 5678 9012.")
        self.assertEqual(spaced.text, "Aadhaar: [AADHAAR].")
        self.assertEqual(spaced.counts, {"AADHAAR": 1})
        bare = redact("id 123456789012")
        self.assertEqual(bare.text, "id [AADHAAR]")

    def test_pan(self):
        result = redact("PAN ABCDE1234F on file")
        self.assertEqual(result.text, "PAN [PAN] on file")
        self.assertEqual(result.counts, {"PAN": 1})

    def test_phone_with_country_code(self):
        result = redact("call +91 98765 43210")
        self.assertEqual(result.text, "call [PHONE]")
        self.assertEqual(result.counts, {"PHONE": 1})

    def test_phone_bare_ten_digits_and_separated(self):
        self.assertEqual(redact("9876543210").text, "[PHONE]")
        self.assertEqual(redact("98765-43210").text, "[PHONE]")

    def test_card_spaced_and_dashed(self):
        for source in ("4111 1111 1111 1111", "4111-1111-1111-1111"):
            with self.subTest(source=source):
                result = redact(source)
                self.assertEqual(result.text, "[CARD]")
                self.assertEqual(result.counts, {"CARD": 1})

    def test_otp_context(self):
        self.assertEqual(redact("Your OTP is 482913").text, "Your OTP is [OTP]")
        self.assertEqual(redact("verification code: 1234").text, "verification code: [OTP]")
        self.assertEqual(redact("2fa 98765432").text, "2fa [OTP]")

    def test_secret_assignment(self):
        self.assertEqual(redact("password: hunter2").text, "password=[SECRET]")
        self.assertEqual(redact("api_key=sk-live-123").text, "api_key=[SECRET]")
        self.assertEqual(redact("token = abc").text, "token=[SECRET]")


class BenignTextTests(unittest.TestCase):
    def test_years_versions_and_small_numbers_survive(self):
        source = "In 2026 the app version 2.1.7 has 42 items"
        result = redact(source)
        self.assertEqual(result.text, source)
        self.assertEqual(result.counts, {})
        self.assertEqual(result.total, 0)
        self.assertFalse(contains_sensitive(source))

    def test_year_after_code_word_is_not_an_otp(self):
        source = "the code 2026 is old"
        self.assertEqual(redact(source).text, source)

    def test_nine_digit_code_is_not_an_otp(self):
        source = "code 123456789"
        self.assertEqual(redact(source).text, source)

    def test_non_luhn_sixteen_digits_survive(self):
        source = "ref 1234 5678 9012 3456 end"
        self.assertEqual(redact(source).text, source)

    def test_ordinary_prose(self):
        source = "The quick brown fox jumps over the lazy dog."
        self.assertEqual(redact(source).text, source)


class OrderingTests(unittest.TestCase):
    def test_card_wins_over_phone(self):
        counts = redact("4111 1111 1111 1111").counts
        self.assertEqual(counts, {"CARD": 1})
        self.assertNotIn("PHONE", counts)

    def test_aadhaar_shape_wins_over_phone(self):
        counts = redact("1234 5678 9012").counts
        self.assertEqual(counts, {"AADHAAR": 1})
        self.assertNotIn("PHONE", counts)

    def test_email_runs_before_secret(self):
        result = redact("token: a@b.com")
        self.assertEqual(result.text, "token=[SECRET]")
        self.assertEqual(result.counts, {"EMAIL": 1, "SECRET": 1})


class CountTests(unittest.TestCase):
    def test_counts_aggregate(self):
        result = redact("a@b.co c@d.org 9876543210")
        self.assertEqual(result.text, "[EMAIL] [EMAIL] [PHONE]")
        self.assertEqual(result.counts, {"EMAIL": 2, "PHONE": 1})
        self.assertEqual(result.total, 3)


class IdempotenceTests(unittest.TestCase):
    SAMPLE = (
        "Email a@b.co; Aadhaar 1234 5678 9012; PAN ABCDE1234F; "
        "phone +91 98765 43210; card 4111 1111 1111 1111; "
        "OTP 482913; password: hunter2"
    )

    def test_redact_twice_is_stable(self):
        once = redact(self.SAMPLE)
        twice = redact(once.text)
        self.assertEqual(twice.text, once.text)

    def test_placeholders_are_stable(self):
        for text in ("[EMAIL]", "[AADHAAR]", "[PAN]", "[PHONE]", "[CARD]", "[OTP]"):
            with self.subTest(text=text):
                self.assertEqual(redact(text).text, text)
        self.assertEqual(redact("password=[SECRET]").text, "password=[SECRET]")


class ExtraPatternTests(unittest.TestCase):
    def test_extra_pattern_named_by_key(self):
        extra = {"employee id": re.compile(r"EMP-\d{6}")}
        result = redact("badge EMP-123456 for a@b.co", extra=extra)
        self.assertEqual(result.text, "badge [EMPLOYEE_ID] for [EMAIL]")
        self.assertEqual(result.counts, {"EMAIL": 1, "EMPLOYEE_ID": 1})

    def test_extra_is_idempotent(self):
        extra = {"acct": re.compile(r"ACCT-\d{4}")}
        once = redact("ACCT-1234", extra=extra)
        self.assertEqual(once.text, "[ACCT]")
        self.assertEqual(redact(once.text, extra=extra).text, once.text)


class HelperTests(unittest.TestCase):
    def test_redact_for_model_returns_text(self):
        result = redact_for_model("hi a@b.co")
        self.assertIsInstance(result, str)
        self.assertEqual(result, "hi [EMAIL]")

    def test_redact_for_receipt(self):
        self.assertEqual(redact_for_receipt("password=hunter2"), "password=[SECRET]")

    def test_contains_sensitive(self):
        self.assertTrue(contains_sensitive("a@b.co"))
        self.assertTrue(contains_sensitive("PAN ABCDE1234F"))
        self.assertFalse(contains_sensitive("plain text"))
        self.assertFalse(contains_sensitive(""))


if __name__ == "__main__":
    unittest.main()
