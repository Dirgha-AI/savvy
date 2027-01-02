"""Approval-over-MCP tests: hash-bound decisions, no in-memory shortcuts.

Every test drives the real ``savvy_act``/``savvy_approval`` handlers through an
in-memory loopback pair (two clients sharing one ``McpSession``): the agent
side calls tools, the host side delivers decisions, and nothing touches a
socket. Time is injected wherever a deadline matters, so no test asserts on
wall-clock values.
"""
import json
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from savvy import mcp_approval, mcp_server  # noqa: E402
from savvy.mcp_approval import McpApprovalStore, summarize  # noqa: E402
from savvy.mcp_server import McpSession, handle_request, serve_stdio  # noqa: E402

HEX = set("0123456789abcdef")


def call(tool, arguments, id_token=1):
    return (
        f'{{"jsonrpc":"2.0","id":{id_token},"method":"tools/call",'
        f'"params":{{"name":"{tool}","arguments":{json.dumps(arguments)}}}}}'
    )


def text_of(line):
    """Reply text from one JSON-RPC line (raises on an error reply)."""
    payload = json.loads(line)
    if "error" in payload:
        raise AssertionError(f"unexpected RPC error: {payload['error']}")
    return payload["result"]["content"][0]["text"]


def error_of(line):
    return json.loads(line)["error"]


class Loopback:
    """One in-memory MCP endpoint over a shared session; no transport, no net."""

    def __init__(self, session):
        self.session = session
        self.request_id = 0

    def send(self, line):
        return handle_request(line, self.session)

    def act(self, **arguments):
        self.request_id += 1
        return text_of(self.send(call("savvy_act", arguments, self.request_id)))

    def approval(self, **arguments):
        self.request_id += 1
        return text_of(self.send(call("savvy_approval", arguments, self.request_id)))


def ticket_id(reply):
    """Pull ``id=ap-...`` out of an act reply without regexing the summary."""
    marker = "approval required: id="
    assert marker in reply, reply
    return reply.split(marker, 1)[1].split(" ", 1)[0]


def ticket_hash(reply):
    marker = "action_hash="
    assert marker in reply, reply
    tail = reply.split(marker, 1)[1]
    return tail.split(" ", 1)[0].rstrip(";")


class WriteNeedsApprovalTests(unittest.TestCase):
    def setUp(self):
        self.session = McpSession()
        self.agent = Loopback(self.session)
        self.host = Loopback(self.session)

    def test_write_surfaces_structured_request(self):
        reply = self.agent.act(action={"kind": "click", "text": "Save", "target": "Save"})
        self.assertIn("risk=Write", reply)
        self.assertIn("approval required:", reply)
        self.assertIn("not executed", reply)
        approval_id = ticket_id(reply)
        digest = ticket_hash(reply)
        self.assertTrue(approval_id.startswith("ap-"))
        self.assertEqual(len(digest), 64)
        self.assertTrue(set(digest) <= HEX)
        self.assertIn('summary="click on Save text="Save""', reply)

    def test_read_action_needs_no_approval(self):
        reply = self.agent.act(action={"kind": "observe"})
        self.assertIn("risk=Read", reply)
        self.assertNotIn("approval required", reply)
        self.assertEqual(self.session.approvals.pending(), [])

    def test_malformed_action_is_rpc_error_not_a_ticket(self):
        for payload in ("rm -rf /tmp/xyz", {}, {"kind": 5}, {"kind": "click", "target": 7}):
            with self.subTest(payload=payload):
                line = self.agent.send(call("savvy_act", {"action": payload}, 99))
                self.assertEqual(error_of(line)["code"], -32602)
                line = self.agent.send(
                    call("savvy_approval", {"verb": "request", "action": payload}, 98)
                )
                self.assertEqual(error_of(line)["code"], -32602)
                self.assertEqual(self.session.approvals.pending(), [])

    def test_blocked_action_never_gets_a_ticket(self):
        reply = self.agent.act(action={"kind": "script", "text": "sudo rm -rf /"})
        self.assertIn("decision=Block", reply)
        self.assertNotIn("approval required", reply)
        self.assertEqual(self.session.approvals.events(), [])

    def test_caller_supplied_flag_grants_nothing(self):
        reply = self.agent.act(action={"kind": "click"}, approved=True)
        self.assertIn("approval required", reply)
        self.assertIn("caller-supplied approved flag grants nothing", reply)
        self.assertNotIn("executed once", reply)

    def test_non_object_action_is_invalid_argument(self):
        line = self.agent.send(call("savvy_act", {"action": None}, 97))
        error = error_of(line)
        self.assertEqual(error["code"], -32602)
        self.assertIn("action must be an object", error["message"])
        self.assertEqual(self.session.approvals.pending(), [])

    def test_sessions_do_not_share_tickets(self):
        reply = self.agent.act(action={"kind": "click", "text": "Pay"})
        other = Loopback(McpSession())
        outcome = other.approval(
            verb="status", approval_id=ticket_id(reply)
        )
        self.assertEqual(json.loads(outcome)["status"], "unknown")


class DecisionTests(unittest.TestCase):
    def setUp(self):
        self.session = McpSession()
        self.agent = Loopback(self.session)
        self.host = Loopback(self.session)

    def _request(self, **action):
        reply = self.agent.act(action=action)
        return ticket_id(reply), ticket_hash(reply)

    def test_approved_executes_once_and_replay_is_idempotent(self):
        approval_id, digest = self._request(kind="click", text="Save")
        decided = json.loads(self.host.approval(
            verb="decide", approval_id=approval_id,
            action_hash=digest, decision="approve",
        ))
        self.assertEqual(decided["status"], "approved")
        self.assertFalse(decided["replay"])

        first = self.agent.act(action={"kind": "click", "text": "Save"},
                               approval_id=approval_id, action_hash=digest)
        self.assertIn("approval accepted", first)
        self.assertIn("executed once", first)
        self.assertIn("no live actuation", first)

        again = self.agent.act(action={"kind": "click", "text": "Save"},
                               approval_id=approval_id, action_hash=digest)
        self.assertIn("approval replay", again)
        self.assertIn("already executed once; not executed again", again)
        ticket = self.session.approvals.status(approval_id).ticket
        self.assertEqual(ticket.executions, 1)

    def test_denied_never_executes(self):
        approval_id, digest = self._request(kind="click", text="Delete")
        denied = json.loads(self.host.approval(
            verb="decide", approval_id=approval_id,
            action_hash=digest, decision="deny",
        ))
        self.assertEqual(denied["status"], "denied")
        reply = self.agent.act(action={"kind": "click", "text": "Delete"},
                               approval_id=approval_id, action_hash=digest)
        self.assertIn("approval refused", reply)
        self.assertIn("reason=human denied", reply)
        self.assertIn("not executed", reply)
        self.assertEqual(self.session.approvals.status(approval_id).ticket.executions, 0)

    def test_repeated_decision_is_a_replay_with_one_recorded_answer(self):
        approval_id, digest = self._request(kind="click", text="Buy")
        first = json.loads(self.host.approval(
            verb="decide", approval_id=approval_id,
            action_hash=digest, decision="approve"))
        second = json.loads(self.host.approval(
            verb="decide", approval_id=approval_id,
            action_hash=digest, decision="approve"))
        self.assertFalse(first["replay"])
        self.assertTrue(second["replay"])
        self.assertEqual(second["status"], "approved")
        self.assertEqual(second["decisions"], 1)

    def test_conflicting_decision_is_refused(self):
        approval_id, digest = self._request(kind="click", text="Buy")
        self.host.approval(verb="decide", approval_id=approval_id,
                           action_hash=digest, decision="approve")
        flipped = json.loads(self.host.approval(
            verb="decide", approval_id=approval_id,
            action_hash=digest, decision="deny"))
        self.assertEqual(flipped["status"], "refused")
        self.assertIn("already approved", flipped["reason"])

    def test_mismatched_hash_is_refused_and_ticket_stays_pending(self):
        approval_id, digest = self._request(kind="click", text="Save")
        wrong = "0" * 64
        refused = json.loads(self.host.approval(
            verb="decide", approval_id=approval_id,
            action_hash=wrong, decision="approve"))
        self.assertEqual(refused["status"], "refused")
        self.assertIn("action_hash does not match", refused["reason"])
        self.assertEqual(self.session.approvals.status(approval_id).ticket.status,
                         mcp_approval.STATUS_PENDING)
        # The real hash still works, so a typo does not burn the prompt.
        ok = json.loads(self.host.approval(
            verb="decide", approval_id=approval_id,
            action_hash=digest, decision="approve"))
        self.assertEqual(ok["status"], "approved")

    def test_changed_action_invalidates_the_decision(self):
        approval_id, digest = self._request(kind="click", text="Save")
        self.host.approval(verb="decide", approval_id=approval_id,
                           action_hash=digest, decision="approve")
        reply = self.agent.act(action={"kind": "click", "text": "Delete"},
                               approval_id=approval_id, action_hash=digest)
        self.assertIn("approval refused", reply)
        self.assertIn("action does not match this approval", reply)
        self.assertEqual(self.session.approvals.status(approval_id).ticket.executions, 0)

    def test_unknown_approval_id_is_refused(self):
        reply = self.agent.act(action={"kind": "click"}, approval_id="ap-nope",
                               action_hash="1" * 64)
        self.assertIn("approval refused", reply)
        self.assertIn("unknown approval id", reply)

    def test_unknown_verb_and_missing_fields_are_invalid_params(self):
        unknown = error_of(self.agent.send(call("savvy_approval", {"verb": "levitate"})))
        self.assertIn("unknown approval verb levitate", unknown["message"])
        for args, message in (
            ({}, "verb required"),
            ({"verb": "request"}, "action required"),
            ({"verb": "decide", "approval_id": "ap-1"},
             "action_hash required"),
            ({"verb": "decide", "action_hash": "x" * 8},
             "approval_id required"),
            ({"verb": "status"}, "approval_id required"),
        ):
            with self.subTest(message=message):
                problem = error_of(self.agent.send(call("savvy_approval", args)))
                self.assertIn(message, problem["message"])


class TimeoutTests(unittest.TestCase):
    def test_pending_ticket_expires_into_a_deny(self):
        clock = [1000.0]
        session = McpSession(ttl_s=10, now=lambda: clock[0])
        agent = Loopback(session)
        host = Loopback(session)
        reply = agent.act(action={"kind": "click", "text": "Save"})
        approval_id, digest = ticket_id(reply), ticket_hash(reply)

        clock[0] += 11  # past the ttl: the human never answered
        late = json.loads(host.approval(verb="decide", approval_id=approval_id,
                                        action_hash=digest, decision="approve"))
        self.assertEqual(late["status"], "expired")
        self.assertIn("timed out", late["reason"])
        executed = agent.act(action={"kind": "click", "text": "Save"},
                             approval_id=approval_id, action_hash=digest)
        self.assertIn("approval refused", executed)
        self.assertEqual(session.approvals.status(approval_id).ticket.executions, 0)

    def test_wait_without_a_decision_fails_closed(self):
        session = McpSession()
        agent = Loopback(session)
        reply = agent.act(action={"kind": "click", "text": "Save"}, wait_ms=1)
        self.assertIn("approval required", reply)
        self.assertIn("not executed", reply)
        self.assertNotIn("executed once", reply)

    def test_wait_returns_as_soon_as_the_decision_arrives(self):
        session = McpSession()
        agent = Loopback(session)
        host = Loopback(session)
        replies = {}

        def blocking_call():
            replies["act"] = agent.act(
                action={"kind": "click", "text": "Save"}, wait_ms=5000)

        thread = threading.Thread(target=blocking_call)
        thread.start()
        # The host answers out of band, exactly as a UI thread would.
        for _ in range(200):
            pending = session.approvals.pending()
            if pending:
                break
            threading.Event().wait(0.01)
        self.assertTrue(pending, "no ticket was opened")
        ticket = pending[0]
        host.approval(verb="decide", approval_id=ticket.approval_id,
                      action_hash=ticket.action_hash, decision="approve")
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertIn("approval accepted", replies["act"])
        self.assertIn("executed once", replies["act"])


class EventOrderingTests(unittest.TestCase):
    def test_events_are_ordered_and_names_bounded(self):
        session = McpSession()
        agent = Loopback(session)
        host = Loopback(session)
        reply = agent.act(action={"kind": "click", "text": "Save"})
        approval_id, digest = ticket_id(reply), ticket_hash(reply)
        host.approval(verb="decide", approval_id=approval_id,
                      action_hash=digest, decision="approve")
        agent.act(action={"kind": "click", "text": "Save"},
                  approval_id=approval_id, action_hash=digest)
        events = session.approvals.events()
        self.assertEqual([e["kind"] for e in events],
                         ["request", "decide", "execute"])
        self.assertEqual([e["seq"] for e in events], [1, 2, 3])
        for event in events:
            self.assertEqual(event["approval_id"], approval_id)
            self.assertEqual(event["action_hash"], digest)
        self.assertEqual(mcp_approval.summarize_events(events),
                         "1:request(pending) 2:decide(approved) 3:execute")
        payload = json.loads(host.approval(verb="events"))
        self.assertEqual([e["kind"] for e in payload["events"]],
                         ["request", "decide", "execute"])

    def test_refusals_are_events_too(self):
        session = McpSession()
        host = Loopback(session)
        host.approval(verb="decide", approval_id="ap-missing",
                      action_hash="2" * 64, decision="approve")
        kinds = [e["kind"] for e in session.approvals.events()]
        self.assertEqual(kinds, ["refuse_unknown_id"])


class SummaryTests(unittest.TestCase):
    """The human summary must be useful and must never carry a secret."""

    def test_typed_text_is_omitted(self):
        self.assertEqual(summarize("type", "hunter2", "password field"),
                         "type on password field (text omitted)")
        self.assertEqual(summarize("key", "Enter", ""),
                         "key on the current screen (text omitted)")

    def test_secret_looking_text_is_redacted(self):
        summary = summarize("api", "Bearer abcdefghijklmnopqrstuvwxyz", "gateway")
        self.assertIn("[redacted]", summary)
        self.assertNotIn("abcdefghijklmnop", summary)

    def test_excerpt_is_flattened_and_bounded(self):
        summary = summarize("script", "line one\nline two", "terminal")
        self.assertNotIn("\n", summary)
        long_summary = summarize("script", "x" * 500, "terminal")
        self.assertIn("x" * 80 + "...", long_summary)
        self.assertNotIn("x" * 81, long_summary)


class StoreTests(unittest.TestCase):
    """Direct store behaviour that the wire tests would hide."""

    def test_ttl_must_be_positive(self):
        with self.assertRaises(ValueError):
            McpApprovalStore(ttl_s=0)

    def test_unknown_choice_is_refused_loudly(self):
        store = McpApprovalStore()
        with self.assertRaises(ValueError):
            store.decide("ap-1", "x", "maybe")

    def test_wait_budget_is_capped(self):
        store = McpApprovalStore()
        self.assertEqual(mcp_approval.MAX_WAIT_MS, 60_000)

    def test_request_of_an_immutable_action_is_refused(self):
        from savvy.gate import Action

        store = McpApprovalStore()
        outcome = store.request(Action(kind="observe"))
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.status, "not_mutating")

    def test_repeat_request_reuses_the_ticket(self):
        from savvy.gate import Action

        store = McpApprovalStore()
        action = Action(kind="click", text="Save")
        first = store.request(action)
        second = store.request(action)
        self.assertEqual(first.ticket.approval_id, second.ticket.approval_id)
        self.assertEqual(len(store.events()), 1)


class StdioSessionTests(unittest.TestCase):
    """The whole flow over the real stdio loop with a shared session."""

    def test_streamed_request_decision_execute(self):
        import io

        lines = [
            call("savvy_act", {"action": {"kind": "click", "text": "Save"}}, 1),
            call("savvy_approval", {"verb": "events"}, 2),
            call("savvy_stop", {}, 3),
        ]
        stdout = io.StringIO()
        session = McpSession()
        serve_stdio(io.BytesIO(("\n".join(lines) + "\n").encode()), stdout, session)
        replies = stdout.getvalue().splitlines()
        self.assertEqual(len(replies), 3)
        first = text_of(replies[0])
        approval_id = ticket_id(first)
        # Same session, second write pass with the ticket from the stream.
        digest = ticket_hash(first)
        session.approvals.decide(approval_id, digest, "approve")
        executed = text_of(handle_request(
            call("savvy_act", {"action": {"kind": "click", "text": "Save"},
                               "approval_id": approval_id,
                               "action_hash": digest}, 4), session))
        self.assertIn("approval accepted", executed)
        self.assertIn("dry-run stop", text_of(replies[2]))


if __name__ == "__main__":
    unittest.main()
