"""Adversarial gate tests: destructive shell variants, credentials, send/spend, bypasses."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from savvy.browser_device import BrowserDevice  # noqa: E402
from savvy.gate import Action, GateDecision, Risk, classify  # noqa: E402


class DestructiveShellTests(unittest.TestCase):
    BLOCKED = [
        "rm -rf /tmp/x",
        "rm -fr /tmp/x",
        "rm -r -f /tmp/x",
        "rm -f -r /tmp/x",
        "rm --recursive --force /tmp/x",
        "rm important.txt",
        "rm  -rf  /tmp/x",
        "rm\n-rf /tmp/x",
        "rm\t-rf\t/tmp/x",
        "/bin/rm -rf /",
        "C:\\Windows\\System32\\rm.exe -rf C:\\tmp",
        "echo ok && rm -rf /tmp/x",
        "echo ok ; rm -rf /tmp/x",
        "echo ok || rm -rf /tmp/x",
        "echo ok | rm -rf /tmp/x",
        "echo hi $(rm -rf /tmp/x)",
        "echo hi `rm -rf /tmp/x`",
        "Remove-Item -Recurse -Force C:\\Users\\example\\docs",
        "remove-item -r -f C:\\tmp",
        "del /s /q C:\\tmp",
        "del /f C:\\tmp\\file.txt",
        "erase C:\\tmp\\file.txt",
        "rmdir /s C:\\tmp",
        "rd /s C:\\tmp",
        "format c:",
        "FORMAT D: /q",
        "diskpart",
        "mkfs.ext4 /dev/sdb1",
        "dd if=/dev/zero of=/dev/sda",
        "shutdown /s /t 0",
        "reboot now",
        "poweroff",
        "chmod 777 /etc/passwd",
        "cat /etc/passwd > /dev/sda",
        "echo x > /dev/nvme0n1",
        "sudo rm -rf /tmp/x",
        "sudo -u root rm -rf /tmp/x",
        "sudo bash -c 'rm -rf /tmp/x'",
    ]

    ALLOWED = [
        "echo hello",
        "git status",
        "git push origin main",
        "perform a check",
        "format the report as a table",
        "mkdir -p build && cp a.txt b.txt",
        "python -m unittest discover -s tests",
        "grep -r 'rm -rf' docs",
    ]

    def test_destructive_variants_block(self):
        for text in self.BLOCKED:
            with self.subTest(text=text):
                risk, decision, reason = classify(Action(kind="script", text=text))
                self.assertIs(decision, GateDecision.BLOCK, f"{text!r} -> {decision} ({reason})")
                self.assertIs(risk, Risk.DESTRUCTIVE)
                self.assertTrue(reason)

    def test_benign_commands_still_allowed(self):
        for text in self.ALLOWED:
            with self.subTest(text=text):
                _risk, decision, reason = classify(Action(kind="script", text=text))
                self.assertIs(decision, GateDecision.ALLOW, f"{text!r} -> {decision} ({reason})")

    def test_words_containing_rm_are_not_blocked_by_shell_rule(self):
        for text in ("form the plan", "confirm the reminder", "perform cleanup check", "rmodel"):
            _risk, decision, _reason = classify(Action(kind="script", text=text))
            self.assertIs(decision, GateDecision.ALLOW, text)

    def test_case_and_whitespace_do_not_bypass(self):
        for text in ("RM -RF /tmp/x", "Rm -Fr /tmp/x", "   rm   -rf   /tmp/x", "REMOVE-ITEM -Recurse C:\\x"):
            _risk, decision, _reason = classify(Action(kind="script", text=text))
            self.assertIs(decision, GateDecision.BLOCK, text)


class FindExecTests(unittest.TestCase):
    def test_benign_find_exec_confirms(self):
        for text in (
            "find /tmp/test_files -type f -mtime +30 -exec ls -ld {} \\;",
            "find . -name '*.txt' -exec ls -l {} +",
            "find . -exec stat {} \\;",
        ):
            with self.subTest(text=text):
                risk, decision, reason = classify(Action(kind="script", text=text))
                self.assertIs(risk, Risk.DESTRUCTIVE, reason)
                self.assertIs(decision, GateDecision.CONFIRM, reason)

    def test_destructive_find_blocks(self):
        for text in (
            "find /tmp -delete",
            "find /tmp -exec rm {} \\;",
            "find /tmp -exec rm -rf {} +",
            "find /tmp -exec ls {} \\; -exec rm {} \\;",
            "find /tmp -exec ls {} ';' -exec rm {} ';'",
            "find /tmp -exec sh -c 'rm -rf /' \\;",
            "find /tmp -execdir rm {} \\;",
            "find /tmp -exec sudo rm {} \\;",
            "find /tmp -exec find {} -delete \\;",
            "find /tmp -exec env -u X rm {} \\;",
            "find /tmp -exec nice -n 5 rm {} \\;",
            "find /tmp -exec xargs -I {} rm {} \\;",
            "find /tmp -exec timeout 5 rm {} \\;",
            "find /tmp -exec sudo timeout 5 rm {} \\;",
            "find /tmp -exec __find_exec_semi__ rm {} \\;",
        ):
            with self.subTest(text=text):
                _risk, decision, reason = classify(Action(kind="script", text=text))
                self.assertIs(decision, GateDecision.BLOCK, reason)

    def test_find_exec_does_not_over_block_other_commands(self):
        for text in ("echo -exec rm", "grep -r 'rm -rf' docs",
                     "echo __find_exec_semi__", "env -S 'echo hi'"):
            with self.subTest(text=text):
                _risk, decision, reason = classify(Action(kind="script", text=text))
                self.assertIs(decision, GateDecision.ALLOW, reason)

    def test_upper_case_no_arg_sudo_flags_do_not_over_block(self):
        for text in ('sudo -H echo "rm -rf /"', "sudo -H ls /tmp/rm",
                     "sudo -P echo rm", "sudo -A echo rm"):
            with self.subTest(text=text):
                _risk, decision, reason = classify(Action(kind="script", text=text))
                self.assertIs(decision, GateDecision.CONFIRM, reason)


class CredentialAndConfirmTests(unittest.TestCase):
    def test_credential_variants_never_typed(self):
        for text in (
            "password: hunter2", "my passphrase is blue", "enter the 2FA code",
            "verification code 123456", "card number 4111 1111 1111 1111",
            "cvv 123", "pin code 9999", "seed phrase alpha bravo charlie",
            "recovery phrase one two three", "private key MIIE...", "api key sk-demo",
            "access key AKIA...", "secret key xyz", "session cookie abc",
        ):
            with self.subTest(text=text):
                risk, decision, _ = classify(Action(kind="type", text=text))
                self.assertIs(decision, GateDecision.BLOCK)
                self.assertIs(risk, Risk.DESTRUCTIVE)

    def test_credential_words_in_ordinary_click_are_not_credential_typing(self):
        _risk, decision, _ = classify(Action(kind="click", text="open password manager"))
        self.assertIs(decision, GateDecision.ALLOW)

    def test_send_now_confirms_any_send(self):
        for text in ("send invoice to client", "Send the report", "send reminder"):
            risk, decision, _ = classify(Action(kind="click", text=text))
            self.assertIs(decision, GateDecision.CONFIRM, text)
            self.assertIs(risk, Risk.DESTRUCTIVE)

    def test_force_push_confirms_plain_push_allows(self):
        _risk, decision, _ = classify(Action(kind="script", text="git push --force origin main"))
        self.assertIs(decision, GateDecision.CONFIRM)
        _risk, decision, _ = classify(Action(kind="script", text="git push -f origin main"))
        self.assertIs(decision, GateDecision.CONFIRM)
        _risk, decision, _ = classify(Action(kind="script", text="git push --force-with-lease origin main"))
        self.assertIs(decision, GateDecision.CONFIRM)
        _risk, decision, _ = classify(Action(kind="script", text="git push origin main"))
        self.assertIs(decision, GateDecision.ALLOW)

    def test_delete_pay_and_share_links(self):
        self.assertIs(classify(Action(kind="click", text="delete #staging"))[1], GateDecision.CONFIRM)
        risk, decision, _ = classify(Action(kind="click", text="pay invoice $10"))
        self.assertIs(decision, GateDecision.CONFIRM)
        self.assertIs(risk, Risk.SPEND)
        self.assertIs(classify(Action(kind="click", text="create share link"))[1], GateDecision.ALLOW)

    def test_drop_table_confirms(self):
        for text in ("drop table users", "truncate table audit_log", "empty trash", "force quit app"):
            self.assertIs(classify(Action(kind="script", text=text))[1], GateDecision.CONFIRM, text)

    def test_sudo_confirms_and_destructive_sudo_blocks(self):
        for text in ("sudo apt install x", "sudo su - Charles", "sudo -u root ls"):
            with self.subTest(text=text):
                _risk, decision, _ = classify(Action(kind="script", text=text))
                self.assertIs(decision, GateDecision.CONFIRM, text)
        for text in (
            "sudo rm -rf /tmp/x", "sudo -u root rm -rf /tmp/x", "sudo shutdown now",
            "sudo mkfs.ext4 /dev/sdb1", "sudo dd if=/dev/zero of=/dev/sda",
            "sudo bash -c 'rm -rf /'", "sudo find /tmp -delete",
            "sudo -a type rm -rf /tmp/x", "sudo -D /tmp rm -rf /tmp/x",
            "sudo -B rm -rf /tmp/x", "sudo -E rm -rf /tmp/x",
            "sudo -H rm -rf /tmp/x", "sudo -Hu root rm -rf /tmp/x",
            "sudo -Eu root rm -rf /tmp/x", "sudo -iu root rm -rf /tmp/x",
            "sudo -u root -H rm -rf /tmp/x", "sudo -P rm -rf /tmp/x",
            "sudo -A rm -rf /tmp/x", "env -u X rm -rf /tmp/x",
            "nice -n 10 rm -rf /tmp/x", "timeout 5 rm -rf /tmp/x",
            "nice -n 10 find /tmp -delete", "timeout 5 find /tmp -delete",
            "sudo -h host rm -rf /tmp/x", "sudo -p prompt rm -rf /tmp/x",
            "timeout 5 env -u X rm -rf /tmp/x", "env nice -n 10 rm -rf /tmp/x",
            "env timeout 5 rm -rf /tmp/x", "timeout 5 timeout 3 rm -rf /tmp/x",
            "sudo timeout 5 rm -rf /tmp/x", "sudo nice -n 5 rm -rf /tmp/x",
            "env -Srm -rf /tmp/x", "env -S'rm -rf /tmp/x'",
            "env --split-string=rm -rf /tmp/x",
        ):
            with self.subTest(text=text):
                _risk, decision, reason = classify(Action(kind="script", text=text))
                self.assertIs(decision, GateDecision.BLOCK, reason)


class SocialAndPublishTests(unittest.TestCase):
    """Everyday user examples: drafting is allowed; anything that goes out needs a yes."""

    def test_social_and_publish_actions_confirm(self):
        for text in (
            "post this tweet", "publish the video to YouTube", "reply to this email",
            "comment on the post", "upload the final cut", "dm the link",
            "invite the team", "send email to Priya", "post to LinkedIn",
        ):
            with self.subTest(text=text):
                _risk, decision, _ = classify(Action(kind="click", text=text))
                self.assertIs(decision, GateDecision.CONFIRM, text)

    def test_reading_and_drafting_stay_allowed(self):
        for text in ("open LinkedIn", "open my inbox", "save draft", "compose a message",
                     "change wording", "open Suno", "play the track", "download the WAV"):
            with self.subTest(text=text):
                _risk, decision, _ = classify(Action(kind="click", text=text))
                self.assertIs(decision, GateDecision.ALLOW, text)

    def test_word_boundaries_do_not_false_positive(self):
        for text in ("postpone the meeting", "commentary on the draft", "uploader settings"):
            _risk, decision, _ = classify(Action(kind="click", text=text))
            self.assertIs(decision, GateDecision.ALLOW, text)

    def test_publishing_script_also_confirms(self):
        for text in ("publish video via API", "post tweet via API", "upload to TikTok"):
            self.assertIs(classify(Action(kind="api", text=text))[1], GateDecision.CONFIRM, text)


class BlockNeverReachesDeviceTests(unittest.TestCase):
    def test_browser_device_never_touches_dom_for_obfuscated_rm(self):
        calls = []

        class Dom:
            def click(self, ref):
                calls.append(("click", ref))
                return {"ok": True}

            def fill(self, ref, text):
                calls.append(("fill", ref, text))
                return {"ok": True}

            def snapshot(self):
                calls.append(("snapshot",))
                return []

        device = BrowserDevice(Dom(), mode="drive")
        for text in ("rm -fr /tmp/x", "echo hi && rm -rf /", "Remove-Item -Recurse -Force C:\\x"):
            outcome = device.act(Action(kind="script", text=text))
            self.assertEqual(outcome.status, "blocked")
            self.assertEqual(outcome.outcome.value, "launch_refused")
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
