"""`savvy totp` CLI tests: code generation, verification and fail-closed store checks."""
import base64
import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy import cli, totp_cli  # noqa: E402

SECRET = base64.b32encode(bytes(range(10))).decode("ascii")


class TotpCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Path(self.tmp.name) / "totp.json"
        self.store.write_text(json.dumps({"work-sso": SECRET}), encoding="utf-8")
        os.chmod(self.store, 0o600)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["totp", *argv])
        return code, out.getvalue(), err.getvalue()

    def test_code_is_six_digits_and_json_shape(self):
        code, out, err = self.run_cli("code", "work-sso",
                                      "--secrets-file", str(self.store))
        self.assertEqual(code, 0, err)
        self.assertRegex(out.strip(), r"^\d{6}$")

        code, out, err = self.run_cli("code", "work-sso",
                                      "--secrets-file", str(self.store), "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["handle"], "work-sso")
        self.assertRegex(payload["code"], r"^\d{6}$")
        self.assertEqual(payload["digits"], 6)
        self.assertEqual(payload["period"], 30)
        self.assertNotIn(SECRET, out)

    def test_verify_accepts_current_code_and_refuses_wrong_code(self):
        _, out, _ = self.run_cli("code", "work-sso",
                                 "--secrets-file", str(self.store))
        current = out.strip()
        code, out, err = self.run_cli("verify", "work-sso", current,
                                      "--secrets-file", str(self.store), "--json")
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["valid"])

        code, out, err = self.run_cli("verify", "work-sso", "000000",
                                      "--secrets-file", str(self.store))
        if current != "000000":
            self.assertEqual(code, 1)
            self.assertEqual(out.strip(), "invalid")

    def test_unknown_handle_and_bad_secret_fail_closed(self):
        code, out, err = self.run_cli("code", "missing",
                                      "--secrets-file", str(self.store))
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(json.loads(err)["code"], "totp_handle_unknown")

        self.store.write_text(json.dumps({"bad": "not-base32!!"}), encoding="utf-8")
        os.chmod(self.store, 0o600)
        code, out, err = self.run_cli("code", "bad",
                                      "--secrets-file", str(self.store))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(err)["code"], "invalid_totp_secret")

    def test_windows_mode_ignores_the_posix_mode_bits(self):
        # os.stat() reports 0o666 for every file on Windows; the mode check is
        # POSIX-only so the store still loads there.
        if os.name == "posix":
            os.chmod(self.store, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP)
        with mock.patch("savvy.totp_cli._posix_modes_enforced", lambda: False):
            code, out, err = self.run_cli("code", "work-sso",
                                          "--secrets-file", str(self.store))
        self.assertEqual(code, 0, err)
        self.assertRegex(out.strip(), r"^\d{6}$")

    def test_store_missing_or_world_readable_is_refused(self):
        code, out, err = self.run_cli("code", "work-sso",
                                      "--secrets-file", str(self.store) + ".nope")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(err)["code"], "totp_secrets_file_missing")

        if os.name == "posix":
            # Windows reports 0o666 for every file; the mode check is POSIX-only.
            os.chmod(self.store, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP)
            code, out, err = self.run_cli("code", "work-sso",
                                          "--secrets-file", str(self.store))
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(err)["code"], "totp_secrets_file_insecure")


if __name__ == "__main__":
    unittest.main()
