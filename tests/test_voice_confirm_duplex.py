"""Regression tests: a CONFIRM action never runs without explicit approval.

Wiring ``SpokenApprover`` into ``DuplexShell(approval=...)`` must speak the
prompt and honour the spoken answer; a denied/unavailable approver or an
unapproved ``needs_approval`` remainder must never dispatch the action, and a
later "yes" confirms the pending action instead of becoming a new command.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.approval_gate import approval_granted  # noqa: E402
from savvy.gate import Action, GateDecision, classify  # noqa: E402
from savvy.voice_confirm import SpokenApprover  # noqa: E402
from savvy.voice_duplex import DuplexShell  # noqa: E402
from savvy.voice_realtime import FakeDuplexTransport  # noqa: E402

CONFIRM_ACTION = Action(kind="click", text="Delete Item Alpha")


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, value=None):
        self.calls.append(value)
        return {"ok": True}


class RaisingApprover:
    def confirm(self, _action):
        raise RuntimeError("approver offline")


class SpokenApproverGateTests(unittest.TestCase):
    def setUp(self):
        self.assertEqual(classify(CONFIRM_ACTION)[1], GateDecision.CONFIRM)

    def spoken_shell(self, reply, events=None):
        act = Recorder()
        spoken = []
        heard = []

        def speak(text):
            spoken.append(text)
            return b"pcm"

        def listen():
            heard.append(True)
            if isinstance(reply, Exception):
                raise reply
            return reply

        shell = DuplexShell(
            FakeDuplexTransport(events or [{"type": "final", "text": "delete it"}]),
            interpret=lambda _text: CONFIRM_ACTION,
            act=act,
            approval=SpokenApprover(speak=speak, listen=listen),
        )
        return shell, act, spoken, heard

    def test_spoken_no_blocks_confirm_and_asks_aloud_once(self):
        shell, act, spoken, heard = self.spoken_shell("no")
        result = shell.pump()
        self.assertEqual(result["status"], "denied")
        self.assertEqual(act.calls, [])
        self.assertEqual(result["actions"], [{"kind": "click", "status": "denied"}])
        self.assertEqual(len(spoken), 1)
        self.assertEqual(len(heard), 1)

    def test_spoken_yes_executes_only_after_prompt_and_reply(self):
        shell, act, spoken, heard = self.spoken_shell("yes, go ahead")
        result = shell.pump()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(act.calls, [CONFIRM_ACTION])
        self.assertEqual(result["actions"], [{"kind": "click", "status": "executed"}])
        self.assertEqual((len(spoken), len(heard)), (1, 1))

    def test_hesitation_never_executes(self):
        for reply in ("okay wait a second", "yes wait", "allow me to think about it",
                      "okay tell me what this does", "go ahead and hold on"):
            shell, act, _spoken, _heard = self.spoken_shell(reply)
            result = shell.pump()
            self.assertEqual(act.calls, [], reply)
            self.assertNotEqual(result["status"], "ok", reply)

    def test_spoken_timeout_and_listen_error_fail_closed(self):
        shell, act, _spoken, _heard = self.spoken_shell(TimeoutError())
        self.assertEqual(shell.pump()["status"], "timeout")
        self.assertEqual(act.calls, [])
        shell, act, _spoken, _heard = self.spoken_shell(RuntimeError("mic gone"))
        self.assertEqual(shell.pump()["status"], "stt_error")
        self.assertEqual(act.calls, [])

    def test_denied_or_unknown_approval_handles_fail_closed(self):
        for handle in ({"granted": False, "status": "denied"}, object(), RaisingApprover()):
            act = Recorder()
            shell = DuplexShell(
                FakeDuplexTransport([{"type": "final", "text": "delete it"}]),
                interpret=lambda _text: CONFIRM_ACTION, act=act, approval=handle)
            result = shell.pump()
            self.assertEqual(act.calls, [], repr(handle))
            self.assertNotEqual(result["status"], "ok", repr(handle))

    def test_granted_mapping_still_allows(self):
        act = Recorder()
        shell = DuplexShell(
            FakeDuplexTransport([{"type": "final", "text": "delete it"}]),
            interpret=lambda _text: CONFIRM_ACTION, act=act,
            approval={"granted": True, "status": "granted"})
        self.assertEqual(shell.pump()["status"], "ok")
        self.assertEqual(act.calls, [CONFIRM_ACTION])

    def test_pending_action_needs_typed_yes_and_is_not_reinterpreted(self):
        act = Recorder()
        interpreted = []

        def interpret(text):
            interpreted.append(text)
            if text == "delete it":
                return CONFIRM_ACTION
            return Action(kind="click", text=text)

        shell = DuplexShell(
            FakeDuplexTransport([{"type": "final", "text": "delete it"},
                                 {"type": "final", "text": "yes"}]),
            interpret=interpret, act=act)
        first = shell.pump()
        self.assertEqual(first["status"], "needs_approval")
        self.assertEqual(act.calls, [])
        self.assertEqual(shell.pending_action, CONFIRM_ACTION)
        second = shell.pump()
        self.assertEqual(second["status"], "ok")
        self.assertEqual(act.calls, [CONFIRM_ACTION])
        self.assertEqual(interpreted, ["delete it"])
        self.assertIsNone(shell.pending_action)

    def test_pending_action_explicit_no_or_hesitation_never_executes(self):
        for reply in ("no", "yes wait", "open the pod bay doors"):
            act = Recorder()
            shell = DuplexShell(
                FakeDuplexTransport([{"type": "final", "text": "delete it"},
                                     {"type": "final", "text": reply}]),
                interpret=lambda _text: CONFIRM_ACTION, act=act)
            self.assertEqual(shell.pump()["status"], "needs_approval")
            result = shell.pump()
            self.assertEqual(act.calls, [], reply)
            self.assertEqual(result["status"], "denied", reply)
            self.assertIsNone(shell.pending_action)

    def test_explicit_approve_and_deny_methods(self):
        act = Recorder()
        shell = DuplexShell(
            FakeDuplexTransport([{"type": "final", "text": "delete it"}]),
            interpret=lambda _text: CONFIRM_ACTION, act=act)
        shell.pump()
        self.assertEqual(shell.approve()["status"], "ok")
        self.assertEqual(act.calls, [CONFIRM_ACTION])
        self.assertEqual(shell.approve()["status"], "no_pending_action")

        act2 = Recorder()
        shell2 = DuplexShell(
            FakeDuplexTransport([{"type": "final", "text": "delete it"}]),
            interpret=lambda _text: CONFIRM_ACTION, act=act2)
        shell2.pump()
        self.assertEqual(shell2.deny()["status"], "denied")
        self.assertEqual(act2.calls, [])

    def test_approval_granted_helper_is_strict(self):
        self.assertFalse(approval_granted(None, CONFIRM_ACTION))
        self.assertFalse(approval_granted({"granted": False}, CONFIRM_ACTION))
        self.assertFalse(approval_granted({"granted": "yes"}, CONFIRM_ACTION))
        self.assertFalse(approval_granted(object(), CONFIRM_ACTION))
        self.assertFalse(approval_granted(RaisingApprover(), CONFIRM_ACTION))
        self.assertTrue(approval_granted({"granted": True}, CONFIRM_ACTION))


if __name__ == "__main__":
    unittest.main()
