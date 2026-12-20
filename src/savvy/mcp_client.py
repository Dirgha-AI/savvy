"""MCP client: consume other MCP servers over newline-delimited JSON-RPC 2.0.

Savvy serves MCP (``rust/src/main.rs`` is the wire-format reference) and also
speaks it as a client so it can call other servers, such as a governed API
gateway. Transports are plugs with one method, ``send(line) -> line``:
:class:`StdioTransport` runs a child process, tests script a fake. Responses
are parsed fail-closed - malformed JSON, mismatched ids, JSON-RPC error
objects and tool errors all raise :class:`McpError`, never a silent ``None``.
"""
from __future__ import annotations

import json
import queue
import subprocess
import threading
from typing import Any, Protocol

PROTOCOL_VERSION = "2024-11-05"
CLIENT_INFO = {"name": "savvy", "version": "0.2.0"}
MAX_ERROR_CHARS = 200
DEFAULT_TIMEOUT_S = 30.0


class McpError(RuntimeError):
    """MCP failure; ``code`` carries the JSON-RPC error code when there is one."""

    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.message = message
        self.code = code


class Transport(Protocol):
    """One request line in, one response line out."""

    def send(self, line: str) -> str:
        ...


def _excerpt(raw: Any) -> str:
    """Raw response text, truncated for error messages."""
    return (raw if isinstance(raw, str) else repr(raw))[:MAX_ERROR_CHARS]


class McpClient:
    """JSON-RPC client over a pluggable transport; request ids increment per client."""

    def __init__(self, transport: Transport, server_name: str = ""):
        self.transport = transport
        self.server_name = server_name
        self.history: list[tuple[str, int]] = []
        self._next_id = 1

    @property
    def _label(self) -> str:
        return self.server_name or "MCP server"

    # -- wire ---------------------------------------------------------
    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        request_id = self._next_id
        self._next_id += 1
        self.history.append((method, request_id))
        line = json.dumps(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
            separators=(",", ":"),
        )
        return self._parse(self.transport.send(line), request_id)

    def _parse(self, raw: Any, request_id: int) -> dict[str, Any]:
        try:
            response = json.loads(raw) if isinstance(raw, str) else None
        except json.JSONDecodeError:
            response = None
        if not isinstance(response, dict):
            raise McpError(f"malformed JSON response from {self._label}: {_excerpt(raw)}")
        error = response.get("error")
        if error is not None:
            if isinstance(error, dict):
                raise McpError(
                    str(error.get("message") or "unknown MCP error"), error.get("code")
                )
            raise McpError(f"MCP error from {self._label}: {error}")
        if response.get("id") != request_id:
            raise McpError(
                f"response id {response.get('id')!r} does not match request "
                f"{request_id} from {self._label}: {_excerpt(raw)}"
            )
        result = response.get("result")
        if not isinstance(result, dict):
            raise McpError(f"response missing result object from {self._label}: {_excerpt(raw)}")
        return result

    # -- MCP methods --------------------------------------------------
    def initialize(self) -> dict[str, Any]:
        """Handshake; returns the result after validating serverInfo and protocolVersion."""
        result = self._request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": dict(CLIENT_INFO),
            },
        )
        if not isinstance(result.get("serverInfo"), dict):
            raise McpError(f"initialize response from {self._label} is missing serverInfo")
        version = result.get("protocolVersion")
        if not isinstance(version, str) or not version:
            raise McpError(f"initialize response from {self._label} has no protocolVersion")
        return result

    def list_tools(self) -> list[dict[str, Any]]:
        """Return ``result.tools`` validated, with ``inputSchema`` defaulted and dupes dropped."""
        result = self._request("tools/list", {})
        tools = result.get("tools")
        if not isinstance(tools, list):
            raise McpError(f"tools/list from {self._label} returned no tools list")
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        for index, tool in enumerate(tools):
            if not isinstance(tool, dict):
                raise McpError(f"tools/list from {self._label} item {index} is not an object")
            name = tool.get("name")
            if not isinstance(name, str) or not name:
                raise McpError(f"tools/list from {self._label} item {index} has no name")
            schema = tool.get("inputSchema", {})
            if not isinstance(schema, dict):
                raise McpError(
                    f"tools/list from {self._label} tool {name!r} has a non-object inputSchema"
                )
            if name in seen:
                continue
            seen.add(name)
            out.append({**tool, "inputSchema": schema})
        return out

    def call_tool(self, name: str, arguments: dict[str, Any], timeout_notes: str = "") -> str:
        """Call a tool; return concatenated text content, raise on tool or RPC error.

        ``timeout_notes`` is client-side context appended to raised error messages.
        """
        result = self._request("tools/call", {"name": name, "arguments": arguments})
        content = result.get("content")
        if not isinstance(content, list):
            raise McpError(f"tools/call {name!r} on {self._label} returned no content list")
        texts: list[str] = []
        for index, item in enumerate(content):
            if not isinstance(item, dict):
                raise McpError(
                    f"tools/call {name!r} on {self._label} item {index} is not an object"
                )
            if item.get("type") != "text":
                continue
            text = item.get("text")
            if not isinstance(text, str):
                raise McpError(
                    f"tools/call {name!r} on {self._label} item {index} has no text"
                )
            texts.append(text)
        joined = "".join(texts)
        if result.get("isError"):
            raise McpError(self._annotate(joined or f"tool {name!r} returned an error",
                                          timeout_notes))
        return joined

    @staticmethod
    def _annotate(message: str, timeout_notes: str) -> str:
        return f"{message} [{timeout_notes}]" if timeout_notes else message


class StdioTransport:
    """Spawn an MCP server (argv list, never a shell) and talk one line at a time.

    A reader thread drains stdout into a queue so ``send`` can bound each read
    with a timeout on every platform; a timeout kills the child. Tests never
    construct this - they use a scripted fake transport.
    """

    def __init__(self, argv: list[str], stderr: int | None = subprocess.DEVNULL,
                 timeout: float = DEFAULT_TIMEOUT_S,
                 env: dict[str, str] | None = None):
        if not argv or not all(isinstance(arg, str) for arg in argv):
            raise ValueError("StdioTransport needs a non-empty argv list of strings")
        self.argv = list(argv)
        self.timeout = timeout
        self._proc = subprocess.Popen(
            self.argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            shell=False,
            env=env,
        )
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._reader = threading.Thread(target=self._pump_stdout, daemon=True)
        self._reader.start()

    def _pump_stdout(self) -> None:
        stdout = self._proc.stdout
        if stdout is None:
            self._lines.put(None)
            return
        while True:
            line = stdout.readline()
            if line == "":
                self._lines.put(None)
                return
            self._lines.put(line.rstrip("\r\n"))

    def send(self, line: str) -> str:
        proc = self._proc
        if proc.poll() is not None:
            raise McpError(f"stdio MCP server is not running: {self.argv}")
        stdin = proc.stdin
        if stdin is None:
            raise McpError(f"stdio MCP server has no stdin: {self.argv}")
        try:
            stdin.write(line + "\n")
            stdin.flush()
        except (OSError, ValueError) as exc:
            raise McpError(f"stdio write to {self.argv} failed: {exc}") from exc
        try:
            response = self._lines.get(timeout=self.timeout)
        except queue.Empty:
            self.close()
            raise McpError(
                f"stdio MCP server timed out after {self.timeout}s: {self.argv}"
            ) from None
        if response is None:
            raise McpError(f"stdio MCP server closed stdout: {self.argv}")
        return response

    def close(self) -> None:
        """Kill the child and drain the reader; safe to call more than once."""
        proc = self._proc
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        self._reader.join(timeout=1.0)
