"""MCP stdio server (dry-run core), stdlib only.

Serves the same Savvy MCP surface as the Rust core (``rust/src/main.rs`` +
``rust/src/mcp_tools.rs`` are the wire-format reference): newline-delimited
JSON-RPC 2.0 over stdio, one reply line per request, flush after each reply.
No tool executes an action here - every reply is a dry-run description, so
`savvy mcp` is safe to expose without a separately built Rust binary.

Mutating tool calls are approval-gated (``savvy.mcp_approval``): ``savvy_act``
returns a ticket bound to the canonical action hash and can only report an
execution once ``savvy_approval`` delivered a decision for that same hash.
The ticket store lives in an :class:`McpSession`, so one server process holds
one session and a caller-supplied ``approved: true`` grants nothing.

Requests are parsed with the stdlib :mod:`json` decoder (structural reads,
never substring matches), with two parity guards on top: numeric ids keep
their raw source token so they echo verbatim, and nesting deeper than 64
levels is rejected before decoding (Rust ``MAX_JSON_DEPTH``).
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

from . import __version__
from . import mcp_actuate
from . import mcp_approval
from . import mcp_live
from .approval import action_hash as canonical_action_hash
from .decider import RulesDecider
from .gate import Action, GateDecision, Risk, classify
from .mcp_approval import McpApprovalStore, mutating

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "savvy"

# Cap for one MCP stdio request line (1 MiB), matching rust/src/devices.rs.
# Longer lines are rejected and drained, never buffered whole.
MCP_MAX_LINE = 1_048_576

# JSON nesting cap (rust/src/mcp_tools.rs MAX_JSON_DEPTH). Checked before
# decoding so hostile deep input cannot drive the decoder's recursion.
MAX_JSON_DEPTH = 64

# Rust debug names for the Python gate enums (Risk::Read -> "Read", ...).
_RISK_NAMES = {
    Risk.READ: "Read",
    Risk.WRITE: "Write",
    Risk.SPEND: "Spend",
    Risk.DESTRUCTIVE: "Destructive",
}
_DECISION_NAMES = {
    GateDecision.ALLOW: "Allow",
    GateDecision.CONFIRM: "Confirm",
    GateDecision.BLOCK: "Block",
}

# Same six tools/schemas/descriptions as rust/src/mcp_tools.rs TOOLS_JSON.
TOOLS_JSON = (
    '[{"name":"savvy_observe","description":"Latest screen state summary (dry-run default; live observation with SAVVY_MODE=live)",'
    '"inputSchema":{"type":"object","properties":{"scope":{"type":"string",'
    '"enum":["screen","browser","phone","terminal"]}}}},'
    '{"name":"savvy_plan","description":"Plan commands for an intent (streamed lines)",'
    '"inputSchema":{"type":"object","required":["intent"],"properties":{"intent":{"type":"string"},'
    '"provider":{"type":"string"}}}},'
    '{"name":"savvy_act","description":"Execute one command after gate approval (dry-run default)",'
    '"inputSchema":{"type":"object","required":["action"],"properties":{"action":'
    '{"type":"object","required":["kind"],"properties":{"kind":{"type":"string","minLength":1},'
    '"text":{"type":"string"},"target":{"type":"string"}}},'
    '"approved":{"type":"boolean"}}}},'
    '{"name":"savvy_decide","description":"Bounded judgment via decider plug",'
    '"inputSchema":{"type":"object","required":["question"],"properties":{"question":{"type":"string"},'
    '"options":{"type":"array","items":{"type":"string"}}}}},'
    '{"name":"savvy_stop","description":"Stop current task","inputSchema":{"type":"object","properties":{}}},'
    '{"name":"savvy_replay","description":"Replay a compiled workflow deterministically",'
    '"inputSchema":{"type":"object","required":["workflow_id"],"properties":{"workflow_id":{"type":"string"}}}},'
    '{"name":"savvy_approval","description":"Approval-over-MCP: request, decide, inspect (action-hash bound)",'
    '"inputSchema":{"type":"object","required":["verb"],"properties":{"verb":{"type":"string",'
    '"enum":["request","decide","status","events"]},"action":'
    '{"type":"object","required":["kind"],"properties":{"kind":{"type":"string","minLength":1},'
    '"text":{"type":"string"},"target":{"type":"string"}}},'
    '"approval_id":{"type":"string"},"action_hash":{"type":"string"},'
    '"decision":{"type":"string","enum":["approve","deny"]}}}},'
    '{"name":"savvy_screenshot","description":"Capture the screen (dry-run descriptor by default; real PNG + signed receipt with SAVVY_MODE=live)",'
    '"inputSchema":{"type":"object","properties":{"scope":{"type":"string",'
    '"enum":["screen","browser","phone","terminal"]},"target":{"type":"string"}}}},'
    '{"name":"savvy_read_screen","description":"Read screen state via a11y/capture (dry-run default; live with SAVVY_MODE=live)",'
    '"inputSchema":{"type":"object","properties":{"scope":{"type":"string",'
    '"enum":["screen","browser","phone","terminal"]}}}},'
    '{"name":"savvy_click","description":"Click a target after gate approval (dry-run default)",'
    '"inputSchema":{"type":"object","required":["target"],"properties":{"target":{"type":"string"},'
    '"text":{"type":"string"},"approval_id":{"type":"string"},"action_hash":{"type":"string"},'
    '"approved":{"type":"boolean"},"wait_ms":{"type":"integer"}}}},'
    '{"name":"savvy_type","description":"Type text after gate approval (dry-run default)",'
    '"inputSchema":{"type":"object","required":["text"],"properties":{"text":{"type":"string"},'
    '"target":{"type":"string"},"approval_id":{"type":"string"},"action_hash":{"type":"string"},'
    '"approved":{"type":"boolean"},"wait_ms":{"type":"integer"}}}},'
    '{"name":"savvy_policy_check","description":"Classify one action against the policy gate without executing it",'
    '"inputSchema":{"type":"object","required":["action"],"properties":{"action":'
    '{"type":"object","required":["kind"],"properties":{"kind":{"type":"string","minLength":1},'
    '"text":{"type":"string"},"target":{"type":"string"}}}}}}]'
)

#: Ticket lifetime used both by the store and by the reply text, so a client
#: never sees an ``expires_in_s`` that disagrees with the store's deadline.
APPROVAL_TTL_S = 120.0


class McpSession:
    """Per-process server state: the approval store plus its ticket ttl.

    One stdio server serves one session. Tests construct several sessions to
    prove state is per-connection, not a hidden global.
    """

    def __init__(self, ttl_s: float = APPROVAL_TTL_S, now=None, *,
                 mode: str | None = None,
                 state_dir: str | Path | None = None) -> None:
        self.ttl_s = float(ttl_s)
        self.mode = mode
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self.approvals = McpApprovalStore(ttl_s=self.ttl_s, now=now)


_DEFAULT_SESSION: McpSession | None = None


def default_session() -> McpSession:
    """The session ``serve_stdio`` uses when the caller does not pass one."""
    global _DEFAULT_SESSION
    if _DEFAULT_SESSION is None:
        _DEFAULT_SESSION = McpSession()
    return _DEFAULT_SESSION


class _ParseError(ValueError):
    """Raised when a request line is not valid JSON (-> -32700)."""


class _RawNumber:
    """A JSON number kept as its raw source token so ids echo verbatim.

    Deliberately not an ``int``/``float``/``str`` subclass: tool arguments
    that are numbers must not masquerade as strings (``intent`` of ``5`` is
    still "intent required", matching the Rust ``str_member``).
    """

    __slots__ = ("raw",)

    def __init__(self, raw: str) -> None:
        self.raw = raw

    def __repr__(self) -> str:  # pragma: no cover - debugging aid only
        return f"_RawNumber({self.raw!r})"


def _reject_constant(name: str) -> None:
    # NaN/Infinity/-Infinity are not valid JSON; the Rust parser rejects them.
    raise _ParseError(f"invalid literal {name}")


def _check_depth(line: str) -> None:
    """Reject nesting deeper than MAX_JSON_DEPTH before decoding."""
    depth = 0
    in_string = False
    escaped = False
    for ch in line:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "[{":
            if depth > MAX_JSON_DEPTH:
                raise _ParseError("nesting too deep")
            depth += 1
        elif ch in "]}":
            depth = max(0, depth - 1)
    if in_string:
        raise _ParseError("unterminated string")


def _loads(line: str):
    """Decode one request line; raise _ParseError on any invalid JSON."""
    _check_depth(line)
    try:
        return json.loads(
            line,
            parse_int=_RawNumber,
            parse_float=_RawNumber,
            parse_constant=_reject_constant,
        )
    except _ParseError:
        raise
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise _ParseError(str(exc)) from None


def escape(text: str) -> str:
    """Minimal JSON string escape (same set as the Rust ``escape``)."""
    out: list[str] = []
    for ch in text:
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ch < " ":
            out.append("\\u%04x" % ord(ch))
        else:
            out.append(ch)
    return "".join(out)


def _encode_id(value) -> str:
    """Echo only a valid JSON-RPC id token (string/number/null); else null."""
    if isinstance(value, str):
        return '"' + escape(value) + '"'
    if isinstance(value, _RawNumber):
        return value.raw
    return "null"  # missing, null, bool, array, object


def _rpc_error(id_token: str, code: int, message: str) -> str:
    return (
        f'{{"jsonrpc":"2.0","id":{id_token},'
        f'"error":{{"code":{code},"message":"{escape(message)}"}}}}'
    )


def _err(id_token: str, message: str) -> str:
    return _rpc_error(id_token, -32602, message)


def _ok(id_token: str, text: str) -> str:
    return (
        f'{{"jsonrpc":"2.0","id":{id_token},"result":{{"content":'
        f'[{{"type":"text","text":"{escape(text)}"}}]}}}}'
    )


def _ok_content(id_token: str, content: list[dict], *, is_error: bool = False) -> str:
    result: dict[str, object] = {"content": content}
    if is_error:
        result["isError"] = True
    encoded = json.dumps(result, separators=(",", ":"))
    return f'{{"jsonrpc":"2.0","id":{id_token},"result":{encoded}}}'


def _read_tool_reply(tool_name: str, scope: str, dry_run_text: str,
                     id_token: str, session: McpSession) -> str:
    """Dispatch read/capture tools fail-closed across dry-run and live modes."""
    try:
        mode = mcp_live.resolve_mcp_mode(session.mode)
    except mcp_live.LiveCaptureError as exc:
        body = _json_text({
            "code": exc.code, "error": str(exc),
            "scope": scope, "tool_name": tool_name,
        })
        return _ok_content(id_token, [{"type": "text", "text": body}], is_error=True)
    if mode == "dry-run":
        return _ok(id_token, dry_run_text)
    if mode == "disabled":
        body = _json_text({
            "code": "capture_unavailable",
            "error": "SAVVY_MODE=disabled refuses capture and screen read",
            "mode": "disabled", "scope": scope, "tool_name": tool_name,
        })
        return _ok_content(id_token, [{"type": "text", "text": body}], is_error=True)
    if tool_name == "savvy_screenshot":
        reply = mcp_live.handle_live_screenshot(scope, state_dir=session.state_dir)
    else:
        reply = mcp_live.handle_live_read_screen(tool_name, scope, state_dir=session.state_dir)
    return _ok_content(id_token, reply.content, is_error=reply.is_error)


def initialize_response(id_token: str) -> str:
    return (
        f'{{"jsonrpc":"2.0","id":{id_token},"result":{{'
        f'"protocolVersion":"{PROTOCOL_VERSION}",'
        f'"capabilities":{{"tools":{{}}}},'
        f'"serverInfo":{{"name":"{SERVER_NAME}","version":"{__version__}"}}}}}}'
    )


def tools_list_response(id_token: str) -> str:
    return f'{{"jsonrpc":"2.0","id":{id_token},"result":{{"tools":{TOOLS_JSON}}}}}'


def _read_action(args: dict) -> Action:
    """Read a tool ``action`` argument, fail-closed on malformed input.

    ``action`` must be a JSON object with a non-empty string ``kind`` and
    string ``text``/``target`` members. A malformed action raises
    ``ValueError`` so the caller returns -32602 instead of coercing it to an
    empty ``click`` whose hash and gate verdict say nothing about the
    caller's command.
    """
    action = args.get("action")
    if not isinstance(action, dict):
        raise ValueError("action must be an object")
    kind = action.get("kind")
    if not isinstance(kind, str) or not kind.strip():
        raise ValueError("action kind must be a non-empty string")
    text = action.get("text", "")
    if not isinstance(text, str):
        raise ValueError("action text must be a string")
    target = action.get("target", "")
    if not isinstance(target, str):
        raise ValueError("action target must be a string")
    return Action(kind=kind.strip(), text=text, target=target)


def _int_arg(args: dict, key: str) -> int:
    """Read an integer tool argument.

    Request numbers arrive as :class:`_RawNumber` (the raw source token) so ids
    echo verbatim; a ``wait_ms`` must still be read as a number, or the
    approval wait would silently never happen.
    """
    value = args.get(key)
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    raw = getattr(value, "raw", None)
    if isinstance(raw, str) and raw.lstrip("-").isdigit():
        return int(raw)
    return 0


def _json_text(payload: dict) -> str:
    """Compact, key-sorted JSON for a structured tool reply."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _action_result(id_token: str, label: str, action: Action, args: dict,
                   session: McpSession) -> str:
    """Wrap an action reply: dry-run text or a live MCP result (fail-closed)."""
    reply = _action_reply(label, action, args, session)
    if isinstance(reply, mcp_live.LiveToolReply):
        return _ok_content(id_token, reply.content, is_error=reply.is_error)
    return _ok(id_token, reply)


def _action_arg_error(args: dict) -> str | None:
    """Return the -32602 message for a missing/malformed ``action``, or None."""
    if "action" not in args:
        return "action required"
    try:
        _read_action(args)
    except ValueError as exc:
        return str(exc)
    return None


def _action_reply(label: str, action: Action, args: dict,
                  session: McpSession) -> str | mcp_live.LiveToolReply:
    """Reply for one mutating-capable action tool (``act``, ``click``, ``type``).

    Read-only and blocked actions keep the plain dry-run line. A mutating
    action gets a ticket and is never reported as executed until a decision
    bound to its hash arrives - a caller-supplied ``approved`` boolean grants
    nothing, it only draws a note.
    """
    risk, decision, reason = classify(action)
    msg = (
        f"dry-run {label}: kind={action.kind} risk={_RISK_NAMES[risk]} "
        f"decision={_DECISION_NAMES[decision]} ({reason})"
    )
    if not mutating(risk, decision):
        if args.get("approved") is True:
            msg += "; caller-supplied approved flag grants nothing"
        return msg
    store = session.approvals
    approval_id = args.get("approval_id")
    if isinstance(approval_id, str) and approval_id:
        expected = args.get("action_hash")
        expected = expected if isinstance(expected, str) else ""
        outcome = store.consume(approval_id, expected, action)
        if outcome.ok and not outcome.replay:
            return mcp_actuate.approved_action_reply(
                label, action, args, session=session, approval_id=approval_id,
                action_hash=outcome.ticket.action_hash, dry_run_msg=msg)
        if outcome.ok and outcome.replay:
            return msg + (
                f"; approval replay: id={approval_id} "
                f"action_hash={outcome.ticket.action_hash} "
                f"(already executed once; not executed again)"
            )
        return msg + (
            f"; approval refused: id={approval_id} reason={outcome.reason}; "
            f"not executed"
        )
    requested = store.request(action)
    ticket = requested.ticket
    if ticket is None:
        return msg + f"; approval refused: {requested.reason}; not executed"
    wait_ms = _int_arg(args, "wait_ms")
    if wait_ms > 0:
        waited = store.await_decision(ticket.approval_id, wait_ms)
        ticket = waited.ticket or ticket
        if ticket.status == mcp_approval.STATUS_APPROVED:
            executed = store.consume(ticket.approval_id, ticket.action_hash, action)
            if executed.ok:
                return mcp_actuate.approved_action_reply(
                    label, action, args, session=session,
                    approval_id=ticket.approval_id, action_hash=ticket.action_hash,
                    dry_run_msg=msg)
        if ticket.status == mcp_approval.STATUS_DENIED:
            return msg + f"; approval denied: id={ticket.approval_id}; not executed"
        if ticket.status == mcp_approval.STATUS_EXPIRED:
            return msg + f"; approval timed out: id={ticket.approval_id}; not executed"
    suffix = mcp_approval.approval_suffix(ticket, session.ttl_s)
    if args.get("approved") is True:
        suffix += "; caller-supplied approved flag grants nothing"
    return msg + suffix


def _approval_reply(args: dict, session: McpSession, id_token: str) -> str:
    """Reply for ``savvy_approval``: request / decide / status / events."""
    verb = args.get("verb")
    if not isinstance(verb, str):
        return _err(id_token, "verb required")
    store = session.approvals

    def need(key: str) -> str | None:
        value = args.get(key)
        return value if isinstance(value, str) and value else None

    if verb == "request":
        if "action" not in args:
            return _err(id_token, "action required")
        try:
            action = _read_action(args)
        except ValueError as exc:
            return _err(id_token, str(exc))
        outcome = store.request(action)
        return _ok(id_token, _json_text(mcp_approval.ticket_payload(outcome, session.ttl_s)))
    if verb == "decide":
        approval_id = need("approval_id")
        action_hash = need("action_hash")
        choice = args.get("decision")
        if approval_id is None:
            return _err(id_token, "approval_id required")
        if action_hash is None:
            return _err(id_token, "action_hash required")
        if choice not in mcp_approval.DECISION_CHOICES:
            return _err(id_token, "decision must be approve or deny")
        outcome = store.decide(approval_id, action_hash, choice)
        payload = mcp_approval.ticket_payload(outcome, session.ttl_s)
        payload["replay"] = outcome.replay
        return _ok(id_token, _json_text(payload))
    if verb == "status":
        approval_id = need("approval_id")
        if approval_id is None:
            return _err(id_token, "approval_id required")
        outcome = store.status(approval_id)
        return _ok(id_token, _json_text(mcp_approval.ticket_payload(outcome, session.ttl_s)))
    if verb == "events":
        return _ok(id_token, _json_text({"events": store.events()}))
    return _err(id_token, f"unknown approval verb {verb}")


def _dispatch_call(request: dict, id_token: str,
                   session: McpSession | None = None) -> str:
    session = session if session is not None else default_session()
    params = request.get("params")
    if not isinstance(params, dict):
        return _err(id_token, "params must be an object")
    name = params.get("name")
    if not isinstance(name, str):
        return _err(id_token, "tool name required")
    args = params.get("arguments")
    if args is None:  # missing or JSON null -> empty arguments
        args = {}
    if not isinstance(args, dict):
        return _err(id_token, "arguments must be an object")

    def str_arg(key: str, default: str = "") -> str:
        value = args.get(key)
        return value if isinstance(value, str) else default

    if name == "savvy_observe":
        scope = str_arg("scope", "screen")
        return _read_tool_reply(
            "savvy_observe", scope, f"dry-run observe: scope={scope}; no capture in core",
            id_token, session,
        )
    if name == "savvy_plan":
        intent = args.get("intent")
        if not isinstance(intent, str):
            return _err(id_token, "intent required")
        return _ok(id_token, f"dry-run plan for: {intent}")
    if name == "savvy_act":
        error = _action_arg_error(args)
        if error is not None:
            return _err(id_token, error)
        return _action_result(id_token, "act", _read_action(args), args, session)
    if name == "savvy_approval":
        return _approval_reply(args, session, id_token)
    if name == "savvy_decide":
        question = args.get("question")
        if not isinstance(question, str):
            return _err(id_token, "question required")
        decider = RulesDecider()
        speech = decider.speech_for_me(question, False).value
        risky = decider.is_risky(Action(kind="script", text=question)).value
        return _ok(
            id_token,
            f"dry-run decide: {question}; "
            f"speech_for_me={str(speech).lower()} is_risky={str(risky).lower()}",
        )
    if name == "savvy_stop":
        return _ok(id_token, "dry-run stop: no active task")
    if name == "savvy_replay":
        workflow_id = args.get("workflow_id")
        if not isinstance(workflow_id, str):
            return _err(id_token, "workflow_id required")
        return _ok(id_token, f"dry-run replay: {workflow_id} (0 steps executed)")
    if name == "savvy_screenshot":
        scope = str_arg("scope", "screen")
        return _read_tool_reply(
            "savvy_screenshot", scope, f"dry-run screenshot: scope={scope}; no capture in core",
            id_token, session,
        )
    if name == "savvy_read_screen":
        scope = str_arg("scope", "screen")
        return _read_tool_reply(
            "savvy_read_screen", scope, f"dry-run read_screen: scope={scope}; no capture in core",
            id_token, session,
        )
    if name == "savvy_click":
        target = args.get("target")
        if not isinstance(target, str) or not target.strip():
            return _err(id_token, "target required")
        action = Action(kind="click", text=str_arg("text"), target=target)
        return _action_result(id_token, "click", action, args, session)
    if name == "savvy_type":
        text = args.get("text")
        if not isinstance(text, str):
            return _err(id_token, "text required")
        action = Action(kind="type", text=text, target=str_arg("target"))
        return _action_result(id_token, "type", action, args, session)
    if name == "savvy_policy_check":
        error = _action_arg_error(args)
        if error is not None:
            return _err(id_token, error)
        action = _read_action(args)
        risk, decision, reason = classify(action)
        return _ok(id_token, _json_text({
            "action_hash": canonical_action_hash(action),
            "decision": _DECISION_NAMES[decision],
            "mutating": mcp_approval.mutating(risk, decision),
            "reason": reason,
            "risk": _RISK_NAMES[risk],
        }))
    return _err(id_token, f"unknown tool {name}")


def handle_request(line: str, session: McpSession | None = None) -> str | None:
    """Handle one newline-delimited JSON-RPC request line.

    Returns the response line (no trailing newline), or ``None`` for
    empty/whitespace-only lines so the stdio loop stays quiet.
    Invalid JSON -> -32700 with id null; non-object or invalid requests ->
    -32600; unknown methods -> -32601; tool parameter problems -> -32602.
    """
    if not line.strip():
        return None
    try:
        request = _loads(line)
    except _ParseError as exc:
        return _rpc_error("null", -32700, f"Parse error: {exc}")
    if not isinstance(request, dict):
        return _rpc_error("null", -32600, "Invalid Request: expected a JSON object")
    id_token = _encode_id(request.get("id"))
    jsonrpc = request.get("jsonrpc")
    if not isinstance(jsonrpc, str):
        if "jsonrpc" not in request:
            return _rpc_error(id_token, -32600, "Invalid Request: missing jsonrpc")
        return _rpc_error(id_token, -32600, 'Invalid Request: jsonrpc must be "2.0"')
    if jsonrpc != "2.0":
        return _rpc_error(id_token, -32600, 'Invalid Request: jsonrpc must be "2.0"')
    method = request.get("method")
    if not isinstance(method, str):
        if "method" not in request:
            return _rpc_error(id_token, -32600, "Invalid Request: missing method")
        return _rpc_error(id_token, -32600, "Invalid Request: method must be a string")
    if method.startswith("notifications/"):
        # JSON-RPC 2.0 notifications never get a response line.
        return None
    if method == "initialize":
        return initialize_response(id_token)
    if method == "tools/list":
        return tools_list_response(id_token)
    if method == "tools/call":
        return _dispatch_call(request, id_token, session)
    return _rpc_error(id_token, -32601, "Method not found")


def dispatch(line: str, id_token: str, session: McpSession | None = None) -> str:
    """Dispatch one ``tools/call`` request line (Rust ``dispatch`` parity)."""
    try:
        request = _loads(line)
    except _ParseError as exc:
        return _rpc_error(id_token, -32700, f"Parse error: {exc}")
    if not isinstance(request, dict):
        return _rpc_error(id_token, -32600, "Invalid Request: expected a JSON object")
    if request.get("method") == "tools/call":
        return _dispatch_call(request, id_token, session)
    return _rpc_error(id_token, -32601, "Method not found")


class CappedLineReader:
    """Read newline-terminated lines from a binary reader, capped at ``max`` bytes.

    Mirrors ``rust::devices::read_capped_line``: at most ``max`` bytes of a
    line are ever buffered, an over-long line is drained to its newline and
    reported as ``("", True)``, and a trailing ``\\r`` is stripped. Returns
    ``None`` only at EOF with nothing buffered.
    """

    _CHUNK = 8192

    def __init__(self, reader) -> None:
        self._reader = reader
        # read1() returns as soon as some bytes are available (pipe-friendly,
        # like Rust's fill_buf); plain read(n) on a pipe would block for n.
        self._read = getattr(reader, "read1", reader.read)
        self._pending = b""

    def read_line(self, max_bytes: int) -> tuple[str, bool] | None:
        buf = bytearray()
        too_long = False
        while True:
            if not self._pending:
                self._pending = self._read(self._CHUNK)
                if not self._pending:
                    if not buf and not too_long:
                        return None
                    return self._finish(buf, too_long)
            newline = self._pending.find(b"\n")
            if newline != -1:
                if not too_long:
                    room = max_bytes - len(buf)
                    buf += self._pending[: min(newline, room)]
                    too_long = newline > room
                self._pending = self._pending[newline + 1:]
                return self._finish(buf, too_long)
            if not too_long:
                room = max_bytes - len(buf)
                buf += self._pending[: min(len(self._pending), room)]
                too_long = len(self._pending) > room
            self._pending = b""

    @staticmethod
    def _finish(buf: bytearray, too_long: bool) -> tuple[str, bool]:
        if too_long:
            return ("", True)
        line = bytes(buf).decode("utf-8", errors="replace")
        if line.endswith("\r"):
            line = line[:-1]
        return (line, False)


def _write_line(out, text: str) -> None:
    if isinstance(out, (io.RawIOBase, io.BufferedIOBase)):
        out.write((text + "\n").encode("utf-8"))
    else:
        out.write(text + "\n")
    out.flush()


def serve_stdio(stdin=None, stdout=None, session: McpSession | None = None) -> None:
    """Serve newline-delimited JSON-RPC 2.0 over stdio until stdin hits EOF.

    Defaults read raw bytes from ``sys.stdin.buffer`` (UTF-8, lossy like the
    Rust ``from_utf8_lossy``) and write UTF-8 to ``sys.stdout``, flushing
    after every reply. An over-long line (> ``MCP_MAX_LINE`` bytes) gets a
    -32600 reply and is drained; the loop keeps going. Dry-run only: no
    action is ever executed.
    """
    reader = stdin if stdin is not None else sys.stdin.buffer
    out = stdout if stdout is not None else sys.stdout
    if out is sys.stdout:
        try:  # keep replies UTF-8 even on a legacy Windows console/pipe
            sys.stdout.reconfigure(encoding="utf-8")
        except (AttributeError, OSError, ValueError):
            pass
    session = session if session is not None else default_session()
    capped = CappedLineReader(reader)
    while True:
        item = capped.read_line(MCP_MAX_LINE)
        if item is None:
            break
        line, too_long = item
        if too_long:
            _write_line(
                out,
                _rpc_error(
                    "null", -32600, f"Invalid Request: line exceeds {MCP_MAX_LINE} bytes"
                ),
            )
            continue
        response = handle_request(line, session)
        if response is not None:
            _write_line(out, response)
        else:
            out.flush()


def main() -> None:
    """Entry point for the ``savvy-mcp`` console script: MCP over stdio."""
    serve_stdio()


if __name__ == "__main__":
    main()
