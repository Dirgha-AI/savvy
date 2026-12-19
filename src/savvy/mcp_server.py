"""MCP stdio server (dry-run core), stdlib only.

Serves the same Savvy MCP surface as the Rust core (``rust/src/main.rs`` +
``rust/src/mcp_tools.rs`` are the wire-format reference): newline-delimited
JSON-RPC 2.0 over stdio, one reply line per request, flush after each reply.
No tool executes an action here - every reply is a dry-run description, so
`savvy mcp` is safe to expose without a separately built Rust binary.

Requests are parsed with the stdlib :mod:`json` decoder (structural reads,
never substring matches), with two parity guards on top: numeric ids keep
their raw source token so they echo verbatim, and nesting deeper than 64
levels is rejected before decoding (Rust ``MAX_JSON_DEPTH``).
"""
from __future__ import annotations

import io
import json
import sys

from . import __version__
from .decider import RulesDecider
from .gate import Action, GateDecision, Risk, classify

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
    '[{"name":"savvy_observe","description":"Latest screen state summary (dry-run core)",'
    '"inputSchema":{"type":"object","properties":{"scope":{"type":"string",'
    '"enum":["screen","browser","phone","terminal"]}}}},'
    '{"name":"savvy_plan","description":"Plan commands for an intent (streamed lines)",'
    '"inputSchema":{"type":"object","required":["intent"],"properties":{"intent":{"type":"string"},'
    '"provider":{"type":"string"}}}},'
    '{"name":"savvy_act","description":"Execute one command after gate approval (dry-run default)",'
    '"inputSchema":{"type":"object","required":["action"],"properties":{"action":{"type":"object"},'
    '"approved":{"type":"boolean"}}}},'
    '{"name":"savvy_decide","description":"Bounded judgment via decider plug",'
    '"inputSchema":{"type":"object","required":["question"],"properties":{"question":{"type":"string"},'
    '"options":{"type":"array","items":{"type":"string"}}}}},'
    '{"name":"savvy_stop","description":"Stop current task","inputSchema":{"type":"object","properties":{}}},'
    '{"name":"savvy_replay","description":"Replay a compiled workflow deterministically",'
    '"inputSchema":{"type":"object","required":["workflow_id"],"properties":{"workflow_id":{"type":"string"}}}}]'
)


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


def initialize_response(id_token: str) -> str:
    return (
        f'{{"jsonrpc":"2.0","id":{id_token},"result":{{'
        f'"protocolVersion":"{PROTOCOL_VERSION}",'
        f'"capabilities":{{"tools":{{}}}},'
        f'"serverInfo":{{"name":"{SERVER_NAME}","version":"{__version__}"}}}}}}'
    )


def tools_list_response(id_token: str) -> str:
    return f'{{"jsonrpc":"2.0","id":{id_token},"result":{{"tools":{TOOLS_JSON}}}}}'


def _dispatch_call(request: dict, id_token: str) -> str:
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
        return _ok(id_token, f"dry-run observe: scope={scope}; no capture in core")
    if name == "savvy_plan":
        intent = args.get("intent")
        if not isinstance(intent, str):
            return _err(id_token, "intent required")
        return _ok(id_token, f"dry-run plan for: {intent}")
    if name == "savvy_act":
        if "action" not in args:
            return _err(id_token, "action required")
        action = args.get("action")
        members = action if isinstance(action, dict) else {}
        kind = members.get("kind")
        kind = kind if isinstance(kind, str) else "click"
        text = members.get("text")
        text = text if isinstance(text, str) else ""
        risk, decision, reason = classify(Action(kind=kind, text=text))
        msg = (
            f"dry-run act: kind={kind} risk={_RISK_NAMES[risk]} "
            f"decision={_DECISION_NAMES[decision]} ({reason})"
        )
        if args.get("approved") is True:
            msg += "; approval flag present (dry-run; not executed)"
        return _ok(id_token, msg)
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
    return _err(id_token, f"unknown tool {name}")


def handle_request(line: str) -> str | None:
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
    if method == "initialize":
        return initialize_response(id_token)
    if method == "tools/list":
        return tools_list_response(id_token)
    if method == "tools/call":
        return _dispatch_call(request, id_token)
    return _rpc_error(id_token, -32601, "Method not found")


def dispatch(line: str, id_token: str) -> str:
    """Dispatch one ``tools/call`` request line (Rust ``dispatch`` parity)."""
    try:
        request = _loads(line)
    except _ParseError as exc:
        return _rpc_error(id_token, -32700, f"Parse error: {exc}")
    if not isinstance(request, dict):
        return _rpc_error(id_token, -32600, "Invalid Request: expected a JSON object")
    if request.get("method") == "tools/call":
        return _dispatch_call(request, id_token)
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


def serve_stdio(stdin=None, stdout=None) -> None:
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
        response = handle_request(line)
        if response is not None:
            _write_line(out, response)
        else:
            out.flush()


if __name__ == "__main__":
    serve_stdio()
