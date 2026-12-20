"""Code-mode runtime: bounded scripted computer actions as code.

Some multi-step tasks are clearer as a short script than as a long tool-call
chain. This module runs a tiny, deterministic Python-subset script over
injected tools without ever calling Python's ``eval``/``exec``:

* allowed statements: named-argument tool calls, simple assignments, and
  ``for i in range(...)`` loops;
* allowed expressions: literals, names bound in the script, list/tuple/dict
  literals, numeric unary/binary arithmetic, and calls to allowlisted tools;
* refused outright: imports, attribute access, subscripts, lambdas,
  comprehensions, functions/classes, ``while``/``try``/``with``, dunder or
  builtin names -- there is no path to a shell, filesystem or Python runtime;
* bounded: script bytes, AST step count, tool-call count and loop length are
  all capped, and an injected ``check`` hook (the gate) runs before every
  call. A refusal stops the run with a typed reason code; it never half-runs
  silently.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

DEFAULT_MAX_STEPS = 500
DEFAULT_MAX_CALLS = 50
DEFAULT_MAX_LOOP = 100
DEFAULT_MAX_SCRIPT_BYTES = 16 * 1024
FORBIDDEN_NAMES = frozenset({
    "__builtins__", "__import__", "open", "eval", "exec", "compile",
    "getattr", "setattr", "delattr", "globals", "locals", "vars", "input",
    "breakpoint", "memoryview", "type", "object",
})
_ALLOWED_BINOPS = (ast.Add, ast.Sub, ast.Mult, ast.FloorDiv, ast.Mod)
_ALLOWED_UNARY = (ast.USub, ast.UAdd, ast.Not)


class CodeModeError(RuntimeError):
    code = "code_mode_error"


class ScriptSyntaxError(CodeModeError):
    code = "syntax_error"


class ScriptBlocked(CodeModeError):
    code = "script_blocked"

    def __init__(self, message: str, reason_code: str = "blocked") -> None:
        self.reason_code = reason_code
        super().__init__(message)


class ScriptRuntimeError(CodeModeError):
    code = "runtime_error"


@dataclass
class CodeRunResult:
    status: str  # ok | blocked | error
    outputs: list[Any] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    steps: int = 0
    reason: str = ""
    reason_code: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"


class _Interpreter:
    def __init__(self, tools: set[str],
                 call_tool: Callable[[str, dict[str, Any]], Any],
                 check: Callable[[str, dict[str, Any]], tuple[bool, str]] | None,
                 max_steps: int, max_calls: int, max_loop: int) -> None:
        self.tools = tools
        self.call_tool = call_tool
        self.check = check
        self.max_steps = max_steps
        self.max_calls = max_calls
        self.max_loop = max_loop
        self.steps = 0
        self.calls: list[str] = []
        self.outputs: list[Any] = []
        self.env: dict[str, Any] = {}

    # -- budgets -----------------------------------------------------------
    def tick(self) -> None:
        self.steps += 1
        if self.steps > self.max_steps:
            raise ScriptBlocked("step budget exceeded", "step_budget")

    def _name(self, name: str) -> str:
        if not isinstance(name, str) or not name:
            raise ScriptBlocked("empty name", "unsafe_syntax")
        if name.startswith("_") or name in FORBIDDEN_NAMES:
            raise ScriptBlocked(f"name {name!r} is not allowed", "unsafe_syntax")
        return name

    # -- expressions -------------------------------------------------------
    def eval_expr(self, node: ast.AST) -> Any:
        self.tick()
        if isinstance(node, ast.Constant):
            value = node.value
            if value is None or isinstance(value, (bool, int, float, str)):
                return value
            raise ScriptBlocked("only scalar literals are allowed", "unsafe_syntax")
        if isinstance(node, ast.Name):
            name = self._name(node.id)
            if name not in self.env:
                raise ScriptRuntimeError(f"undefined name {name!r}")
            return self.env[name]
        if isinstance(node, ast.List):
            return [self.eval_expr(item) for item in node.elts]
        if isinstance(node, ast.Tuple):
            return tuple(self.eval_expr(item) for item in node.elts)
        if isinstance(node, ast.Dict):
            result: dict[str, Any] = {}
            for key, value in zip(node.keys, node.values):
                if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                    raise ScriptBlocked("dict keys must be string literals",
                                        "unsafe_syntax")
                result[key.value] = self.eval_expr(value)
            return result
        if isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, _ALLOWED_UNARY):
                raise ScriptBlocked("operator not allowed", "unsafe_syntax")
            operand = self.eval_expr(node.operand)
            if isinstance(node.op, ast.USub) and _is_number(operand):
                return -operand
            if isinstance(node.op, ast.UAdd) and _is_number(operand):
                return +operand
            if isinstance(node.op, ast.Not) and isinstance(operand, (bool, int, str, type(None))):
                return not operand
            raise ScriptRuntimeError("unsupported unary operand")
        if isinstance(node, ast.BinOp):
            if not isinstance(node.op, _ALLOWED_BINOPS):
                raise ScriptBlocked("operator not allowed", "unsafe_syntax")
            left = self.eval_expr(node.left)
            right = self.eval_expr(node.right)
            if not (_is_number(left) and _is_number(right)):
                raise ScriptRuntimeError("arithmetic needs numbers")
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if right == 0:
                raise ScriptRuntimeError("division by zero")
            return left // right if isinstance(node.op, ast.FloorDiv) else left % right
        if isinstance(node, ast.Call):
            return self.call(node)
        if isinstance(node, (ast.Attribute, ast.Subscript, ast.Lambda,
                             ast.ListComp, ast.DictComp, ast.SetComp,
                             ast.GeneratorExp, ast.JoinedStr, ast.Starred)):
            raise ScriptBlocked(
                f"{type(node).__name__} is not allowed in code mode", "unsafe_syntax")
        raise ScriptBlocked(f"expression {type(node).__name__} is not allowed",
                            "unsafe_syntax")

    def call(self, node: ast.Call) -> Any:
        if not isinstance(node.func, ast.Name):
            raise ScriptBlocked("only direct tool calls are allowed", "unsafe_syntax")
        name = node.func.id
        if name == "range":
            raise ScriptBlocked("range is only valid as a for-loop iterable",
                                "unsafe_syntax")
        if name not in self.tools:
            raise ScriptBlocked(f"tool {name!r} is not allowlisted",
                                "tool_not_allowed")
        if node.args:
            raise ScriptBlocked("use named arguments for tool calls", "invalid_call")
        args: dict[str, Any] = {}
        for keyword in node.keywords:
            if keyword.arg is None or keyword.arg.startswith("_"):
                raise ScriptBlocked("invalid keyword argument", "invalid_call")
            args[keyword.arg] = self.eval_expr(keyword.value)
        if len(self.calls) >= self.max_calls:
            raise ScriptBlocked("call budget exceeded", "call_budget")
        if self.check is not None:
            allowed, reason = self.check(name, dict(args))
            if not allowed:
                raise ScriptBlocked(reason or "gate refused the call", "gate_blocked")
        self.calls.append(name)
        try:
            return self.call_tool(name, args)
        except CodeModeError:
            raise
        except Exception as exc:  # tool failure stops the script cleanly
            raise ScriptRuntimeError(f"tool {name!r} failed: {type(exc).__name__}") from exc

    # -- statements --------------------------------------------------------
    def run_block(self, body: list[ast.stmt]) -> None:
        for statement in body:
            self.run_stmt(statement)

    def run_stmt(self, node: ast.stmt) -> None:
        self.tick()
        if isinstance(node, ast.Assign):
            if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
                raise ScriptBlocked("assignment target must be a plain name",
                                    "unsafe_syntax")
            name = self._name(node.targets[0].id)
            self.env[name] = self.eval_expr(node.value)
            return
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            self.outputs.append(self.call(node.value))
            return
        if isinstance(node, ast.For):
            self.run_for(node)
            return
        raise ScriptBlocked(
            f"statement {type(node).__name__} is not allowed in code mode",
            "unsafe_syntax")

    def run_for(self, node: ast.For) -> None:
        if node.orelse:
            raise ScriptBlocked("for-else is not allowed", "unsafe_syntax")
        if not isinstance(node.target, ast.Name):
            raise ScriptBlocked("loop target must be a plain name", "unsafe_syntax")
        target = self._name(node.target.id)
        iterator = node.iter
        if (not isinstance(iterator, ast.Call)
                or not isinstance(iterator.func, ast.Name)
                or iterator.func.id != "range"):
            raise ScriptBlocked("only 'for i in range(...)' loops are allowed",
                                "unsafe_syntax")
        if iterator.keywords or not 1 <= len(iterator.args) <= 3:
            raise ScriptBlocked("range takes 1 to 3 positional bounds", "invalid_call")
        bounds = [self.eval_expr(arg) for arg in iterator.args]
        if not all(isinstance(bound, int) and not isinstance(bound, bool)
                   for bound in bounds):
            raise ScriptBlocked("range bounds must be integer literals", "invalid_call")
        values = list(range(*bounds))
        if len(values) > self.max_loop:
            raise ScriptBlocked("loop budget exceeded", "loop_budget")
        for value in values:
            self.tick()
            self.env[target] = value
            self.run_block(node.body)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def run_script(script: str,
               call_tool: Callable[[str, dict[str, Any]], Any],
               allowed_tools: Iterable[str], *,
               check: Callable[[str, dict[str, Any]], tuple[bool, str]] | None = None,
               max_steps: int = DEFAULT_MAX_STEPS,
               max_calls: int = DEFAULT_MAX_CALLS,
               max_loop: int = DEFAULT_MAX_LOOP,
               max_script_bytes: int = DEFAULT_MAX_SCRIPT_BYTES) -> CodeRunResult:
    """Execute a bounded code-mode script over injected tools (no eval/exec)."""
    if not isinstance(script, str):
        raise TypeError("script must be a string")
    if not callable(call_tool):
        raise TypeError("call_tool must be callable")
    if len(script.encode("utf-8")) > max_script_bytes:
        return CodeRunResult(status="blocked", reason="script too large",
                             reason_code="script_size")
    if max_steps < 1 or max_calls < 1 or max_loop < 1:
        raise ValueError("budgets must be >= 1")
    tools = {str(name) for name in allowed_tools}
    try:
        tree = ast.parse(script, mode="exec")
    except SyntaxError as exc:
        return CodeRunResult(status="error", reason=f"syntax error: {exc.msg}",
                             reason_code="syntax_error")
    interpreter = _Interpreter(tools, call_tool, check, max_steps, max_calls, max_loop)
    try:
        interpreter.run_block(tree.body)
    except ScriptBlocked as exc:
        return CodeRunResult(status="blocked", outputs=interpreter.outputs,
                             calls=list(interpreter.calls), steps=interpreter.steps,
                             reason=str(exc), reason_code=exc.reason_code)
    except ScriptRuntimeError as exc:
        return CodeRunResult(status="error", outputs=interpreter.outputs,
                             calls=list(interpreter.calls), steps=interpreter.steps,
                             reason=str(exc), reason_code=exc.code)
    return CodeRunResult(status="ok", outputs=interpreter.outputs,
                         calls=list(interpreter.calls), steps=interpreter.steps,
                         reason="ok", reason_code="ok")
