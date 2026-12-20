"""Code-dictation UX: spoken-code formatting, edit commands, push-to-talk budget.

Three stdlib-only pieces that compose with :mod:`savvy.dictation`'s guarded sinks:

- :class:`CodeFormatter` turns a spoken code phrase into exact symbols and case
  (``camelCase``, ``snake_case``, ``PascalCase``, ``SCREAMING_SNAKE_CASE``,
  dotted paths, operators, brackets, quotes, newlines). Unclosed quotes and
  empty case markers fail closed with :class:`FormatError`.
- :class:`TextBuffer` applies spoken edit commands (delete line, undo/redo,
  select word, replace, go to line, comment/uncomment, rename) with snapshot
  undo/redo. Failed commands leave the buffer untouched.
- :class:`CodeDictationSession` is a push-to-talk state machine with an
  injected clock, streaming partial events and a first-partial latency budget
  (500 ms default, simulated in-process for deterministic tests). Delivery goes
  through the existing guarded sinks, so the Savvy gate still refuses
  credentials and destructive text before anything is typed.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Protocol

from .dictation import (
    CHUNK_BYTES,
    RECEIPT_TEXT_LIMIT,
    REFUSAL_PREFIX,
    DictationMode,
    DictationSink,
    refusal_reason,
)
from .voice_loop import Capture, STT


class FormatError(ValueError):
    """Raised when a spoken code phrase cannot be formatted deterministically."""


# -- spoken-code formatter ---------------------------------------------------

_KEYWORDS = frozenset({
    "if", "else", "elif", "for", "while", "def", "class", "return", "import",
    "from", "as", "try", "except", "finally", "with", "yield", "lambda", "pass",
    "break", "continue", "raise", "assert", "del", "global", "nonlocal", "async",
    "await", "and", "or", "not", "in", "is", "true", "false", "none", "null",
    "undefined", "function", "const", "let", "var", "new", "switch", "case",
    "default", "throw", "typeof", "instanceof", "export", "extends", "implements",
    "interface", "public", "private", "protected", "static", "void", "this",
    "super", "self",
})

# (kind, value) where kind is case|quote|open|close|newline|tab|indent|space|
# binary|attach|colon|comma|semicolon|prefix.
_PHRASES: dict[tuple[str, ...], tuple[str, str]] = {
    # case markers (suffix on pending words, or prefix for following words)
    ("screaming", "snake", "case"): ("case", "screaming"),
    ("screaming", "case"): ("case", "screaming"),
    ("constant", "case"): ("case", "screaming"),
    ("camel", "case"): ("case", "camel"),
    ("snake", "case"): ("case", "snake"),
    ("pascal", "case"): ("case", "pascal"),
    ("kebab", "case"): ("case", "kebab"),
    # quotes
    ("double", "quote"): ("quote", '"'),
    ("single", "quote"): ("quote", "'"),
    ("back", "tick"): ("quote", "`"),
    ("quote",): ("quote", '"'),
    ("backtick",): ("quote", "`"),
    # brackets
    ("open", "paren"): ("open", "("),
    ("left", "paren"): ("open", "("),
    ("open", "parenthesis"): ("open", "("),
    ("close", "paren"): ("close", ")"),
    ("right", "paren"): ("close", ")"),
    ("close", "parenthesis"): ("close", ")"),
    ("open", "square", "bracket"): ("open", "["),
    ("open", "bracket"): ("open", "["),
    ("left", "bracket"): ("open", "["),
    ("close", "square", "bracket"): ("close", "]"),
    ("close", "bracket"): ("close", "]"),
    ("right", "bracket"): ("close", "]"),
    ("open", "curly", "brace"): ("open", "{"),
    ("open", "brace"): ("open", "{"),
    ("left", "brace"): ("open", "{"),
    ("close", "curly", "brace"): ("close", "}"),
    ("close", "brace"): ("close", "}"),
    ("right", "brace"): ("close", "}"),
    ("open", "angle"): ("open", "<"),
    ("left", "angle"): ("open", "<"),
    ("close", "angle"): ("close", ">"),
    ("right", "angle"): ("close", ">"),
    # layout
    ("new", "line"): ("newline", ""),
    ("newline",): ("newline", ""),
    ("tab",): ("tab", ""),
    ("indent",): ("indent", ""),
    ("space",): ("space", ""),
    # punctuation
    ("colon",): ("colon", ""),
    ("comma",): ("comma", ""),
    ("semicolon",): ("semicolon", ""),
    ("dot",): ("attach", "."),
    ("underscore",): ("attach", "_"),
    ("dash",): ("attach", "-"),
    ("hyphen",): ("attach", "-"),
    ("backslash",): ("attach", "\\"),
    ("hash",): ("attach", "#"),
    ("pound",): ("attach", "#"),
    ("dollar",): ("attach", "$"),
    ("tilde",): ("attach", "~"),
    ("at", "sign"): ("attach", "@"),
    ("question", "mark"): ("attach", "?"),
    ("double", "colon"): ("attach", "::"),
    # operators
    ("greater", "than", "or", "equal"): ("binary", ">="),
    ("less", "than", "or", "equal"): ("binary", "<="),
    ("greater", "than"): ("binary", ">"),
    ("less", "than"): ("binary", "<"),
    ("equals", "equals"): ("binary", "=="),
    ("double", "equals"): ("binary", "=="),
    ("not", "equals"): ("binary", "!="),
    ("bang", "equals"): ("binary", "!="),
    ("plus", "equals"): ("binary", "+="),
    ("minus", "equals"): ("binary", "-="),
    ("fat", "arrow"): ("binary", "=>"),
    ("arrow",): ("binary", "->"),
    ("equals",): ("binary", "="),
    ("plus",): ("binary", "+"),
    ("minus",): ("binary", "-"),
    ("star",): ("binary", "*"),
    ("times",): ("binary", "*"),
    ("slash",): ("binary", "/"),
    ("percent",): ("binary", "%"),
    ("ampersand",): ("binary", "&"),
    ("pipe",): ("binary", "|"),
    ("caret",): ("binary", "^"),
    ("bang",): ("prefix", "!"),
    ("exclamation", "mark"): ("prefix", "!"),
    ("exclamation", "point"): ("prefix", "!"),
}

# Longest phrase first so "screaming snake case" wins over "snake case".
_PHRASE_KEYS = sorted(_PHRASES, key=len, reverse=True)

#: Keywords that read better with a space before an opening bracket
#: (``if (x)``); call-like names stay glued (``print(x)``).
_SPACE_BEFORE_BRACKET = frozenset({
    "if", "elif", "while", "for", "return", "assert", "with", "except", "in",
    "and", "or", "not", "switch", "catch", "typeof", "await", "yield", "case",
})

#: Each opener closes only with its own phrase, so "single quote" spoken
#: inside a double-quoted literal is content, not a closer.
_QUOTE_CLOSERS: dict[tuple[str, ...], tuple[tuple[str, ...], ...]] = {
    ("double", "quote"): (("double", "quote"),),
    ("quote",): (("quote",),),
    ("single", "quote"): (("single", "quote"),),
    ("back", "tick"): (("back", "tick"),),
    ("backtick",): (("backtick",),),
}
_QUOTE_NAMES = {'"': "double", "'": "single", "`": "backtick"}


def _split_identifier_words(words: list[str]) -> list[str]:
    parts: list[str] = []
    for word in words:
        parts.extend(re.findall(r"[A-Za-z0-9]+", word))
    return parts


def apply_identifier_case(words: list[str], case: str) -> str:
    """Join spoken identifier words in the requested case."""
    parts = _split_identifier_words(words)
    if not parts:
        raise FormatError("identifier has no alphanumeric words")
    lowered = [part.lower() for part in parts]
    if case == "camel":
        return lowered[0] + "".join(part[:1].upper() + part[1:] for part in lowered[1:])
    if case == "snake":
        return "_".join(lowered)
    if case == "pascal":
        return "".join(part[:1].upper() + part[1:] for part in lowered)
    if case == "screaming":
        return "_".join(lowered).upper()
    if case == "kebab":
        return "-".join(lowered)
    raise FormatError(f"unknown identifier case: {case}")


def _escape_literal(content: str, qchar: str) -> str:
    escaped = []
    for ch in content:
        if ch == "\\":
            escaped.append("\\\\")
        elif ch == qchar:
            escaped.append("\\" + ch)
        else:
            escaped.append(ch)
    return "".join(escaped)


class CodeFormatter:
    """Deterministic spoken-code formatter with fail-closed validation."""

    def format(self, spoken: str) -> str:
        tokens = (spoken or "").split()
        if not tokens:
            return ""
        lower = [token.lower() for token in tokens]
        out: list[str] = []
        pending_words: list[str] = []
        pending_case: str | None = None
        quote_char: str | None = None
        quote_closers: tuple[tuple[str, ...], ...] = ()
        literal_words: list[str] = []
        glue_next = False

        def emit_word(text: str) -> None:
            nonlocal glue_next
            if not text:
                return
            if out and not out[-1][-1].isspace() and not glue_next:
                out.append(" ")
            out.append(text)
            glue_next = False

        def emit_open(ch: str) -> None:
            nonlocal glue_next
            if out and out[-1] in _SPACE_BEFORE_BRACKET:
                out.append(" ")
            out.append(ch)
            glue_next = True

        def emit_close(ch: str) -> None:
            nonlocal glue_next
            while out and out[-1] == " ":
                out.pop()
            out.append(ch)
            glue_next = False

        def emit_attach(ch: str) -> None:
            nonlocal glue_next
            while out and out[-1] == " ":
                out.pop()
            out.append(ch)
            glue_next = True

        def emit_comma() -> None:
            while out and out[-1] == " ":
                out.pop()
            out.append(",")
            out.append(" ")

        def emit_colon() -> None:
            while out and out[-1] == " ":
                out.pop()
            out.append(":")
            out.append(" ")

        def emit_semicolon() -> None:
            while out and out[-1] == " ":
                out.pop()
            out.append(";")
            out.append(" ")

        def emit_binary(op: str) -> None:
            nonlocal glue_next
            while out and out[-1] == " ":
                out.pop()
            if out and not out[-1][-1].isspace() and out[-1][-1] not in "([{":
                out.append(" ")
            out.append(op)
            out.append(" ")
            glue_next = False

        def emit_newline() -> None:
            while out and out[-1] == " ":
                out.pop()
            out.append("\n")

        def flush_pending() -> None:
            nonlocal pending_words, pending_case
            if pending_case is not None:
                if not pending_words:
                    raise FormatError(f"case marker '{pending_case}' has no identifier words")
                emit_word(apply_identifier_case(pending_words, pending_case))
                pending_words = []
                pending_case = None
            elif pending_words:
                emit_word(" ".join(pending_words))
                pending_words = []

        i = 0
        while i < len(lower):
            if quote_char is not None:
                closer = None
                for phrase in quote_closers:
                    if tuple(lower[i:i + len(phrase)]) == phrase:
                        closer = phrase
                        break
                if closer is not None:
                    content = " ".join(literal_words)
                    emit_word(quote_char + _escape_literal(content, quote_char) + quote_char)
                    literal_words = []
                    quote_char = None
                    quote_closers = ()
                    i += len(closer)
                    continue
                literal_words.append(tokens[i])
                i += 1
                continue

            match: tuple[tuple[str, ...], tuple[str, str]] | None = None
            for key in _PHRASE_KEYS:
                if tuple(lower[i:i + len(key)]) == key:
                    match = (key, _PHRASES[key])
                    break
            if match is None:
                token_lower = lower[i]
                if token_lower in _KEYWORDS:
                    flush_pending()
                    emit_word(tokens[i])
                else:
                    pending_words.append(tokens[i])
                i += 1
                continue

            key, (kind, value) = match
            i += len(key)
            if kind == "case":
                if pending_case is not None:
                    raise FormatError("conflicting case markers")
                if pending_words:
                    emit_word(apply_identifier_case(pending_words, value))
                    pending_words = []
                else:
                    pending_case = value
            elif kind == "quote":
                flush_pending()
                quote_char = value
                quote_closers = _QUOTE_CLOSERS[key]
                literal_words = []
            elif kind == "open":
                flush_pending()
                emit_open(value)
            elif kind == "close":
                flush_pending()
                emit_close(value)
            elif kind == "newline":
                flush_pending()
                emit_newline()
            elif kind == "tab":
                flush_pending()
                out.append("\t")
            elif kind == "indent":
                flush_pending()
                out.append("    ")
            elif kind == "space":
                flush_pending()
                out.append(" ")
            elif kind == "colon":
                flush_pending()
                emit_colon()
            elif kind == "comma":
                flush_pending()
                emit_comma()
            elif kind == "semicolon":
                flush_pending()
                emit_semicolon()
            elif kind == "binary":
                flush_pending()
                emit_binary(value)
            elif kind == "attach":
                flush_pending()
                emit_attach(value)
            elif kind == "prefix":
                flush_pending()
                out.append(value)
            else:  # pragma: no cover - table is closed
                raise FormatError(f"unknown command kind: {kind}")

        if quote_char is not None:
            raise FormatError(f"unclosed {_QUOTE_NAMES[quote_char]} quote")
        flush_pending()
        return "".join(out).rstrip(" ")


def format_code_dictation(spoken: str) -> str:
    """Format one spoken code phrase with the default :class:`CodeFormatter`."""
    return CodeFormatter().format(spoken)


# -- edit commands and text buffer ------------------------------------------


@dataclass(frozen=True)
class EditCommand:
    kind: str
    old: str = ""
    new: str = ""
    line: int = 0


@dataclass
class EditResult:
    kind: str
    applied: bool
    changed: bool
    message: str = ""
    count: int = 0
    selected: str = ""
    line: int = 0


_RE_REPLACE = re.compile(r"^replace\s+(.+?)\s+with\s+(.+)$", re.IGNORECASE | re.DOTALL)
_RE_RENAME = re.compile(r"^rename\s+(.+?)\s+(?:to|as)\s+(.+)$", re.IGNORECASE | re.DOTALL)
_RE_GOTO = re.compile(r"^(?:go\s*to|goto)\s+line\s+(\d+)$", re.IGNORECASE)
_RE_DELETE = re.compile(r"^delete\s+(?:the\s+)?(?:current\s+)?line$", re.IGNORECASE)
_RE_SELECT = re.compile(r"^select\s+(?:the\s+)?word$", re.IGNORECASE)
_RE_COMMENT = re.compile(r"^comment\s+(?:the\s+)?line$", re.IGNORECASE)
_RE_UNCOMMENT = re.compile(r"^uncomment\s+(?:the\s+)?line$", re.IGNORECASE)


def _unquote(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def parse_edit_command(spoken: str) -> EditCommand | None:
    """Parse a spoken edit command, or return ``None`` for ordinary dictation."""
    text = " ".join((spoken or "").split())
    if not text:
        return None
    low = text.lower()
    if low == "undo":
        return EditCommand("undo")
    if low == "redo":
        return EditCommand("redo")
    if _RE_DELETE.match(text):
        return EditCommand("delete_line")
    if _RE_SELECT.match(text):
        return EditCommand("select_word")
    if _RE_COMMENT.match(text):
        return EditCommand("comment_line")
    if _RE_UNCOMMENT.match(text):
        return EditCommand("uncomment_line")
    match = _RE_GOTO.match(text)
    if match:
        return EditCommand("go_to_line", line=int(match.group(1)))
    match = _RE_REPLACE.match(text)
    if match:
        return EditCommand("replace", old=_unquote(match.group(1)), new=_unquote(match.group(2)))
    match = _RE_RENAME.match(text)
    if match:
        return EditCommand("rename", old=_unquote(match.group(1)), new=_unquote(match.group(2)))
    return None


_COMMENT_MARKERS = {
    "python": "# ",
    "py": "# ",
    "ruby": "# ",
    "shell": "# ",
    "bash": "# ",
    "sh": "# ",
    "javascript": "// ",
    "js": "// ",
    "typescript": "// ",
    "ts": "// ",
    "rust": "// ",
    "c": "// ",
    "cpp": "// ",
    "java": "// ",
    "go": "// ",
    "sql": "-- ",
    "html": "<!-- ",
    "css": "/* ",
}


class TextBuffer:
    """Editable text buffer with spoken edit commands and snapshot undo/redo."""

    def __init__(self, text: str = "", language: str = "python") -> None:
        self._text = text
        self.language = language
        self._cursor = len(text)
        self._selection: tuple[int, int] | None = None
        self._undo: list[tuple[str, int, tuple[int, int] | None]] = []
        self._redo: list[tuple[str, int, tuple[int, int] | None]] = []

    @property
    def text(self) -> str:
        return self._text

    @property
    def cursor(self) -> int:
        return self._cursor

    @property
    def selection(self) -> tuple[int, int] | None:
        return self._selection

    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo)

    @property
    def line_count(self) -> int:
        return self._text.count("\n") + 1

    @property
    def line_col(self) -> tuple[int, int]:
        before = self._text[:self._cursor]
        line = before.count("\n") + 1
        last_newline = before.rfind("\n")
        col = self._cursor - last_newline if last_newline >= 0 else self._cursor + 1
        return line, col

    @property
    def current_line(self) -> str:
        lines = self._text.splitlines(keepends=True)
        index = min(self.line_col[0] - 1, max(0, len(lines) - 1))
        if not lines:
            return ""
        return lines[index].rstrip("\r\n")

    def _snapshot(self) -> tuple[str, int, tuple[int, int] | None]:
        return (self._text, self._cursor, self._selection)

    def _push_undo(self) -> None:
        self._undo.append(self._snapshot())
        self._redo.clear()

    def _line_bounds(self, line_number: int) -> tuple[int, int] | None:
        if line_number < 1 or line_number > self.line_count:
            return None
        lines = self._text.splitlines(keepends=True)
        if not lines:
            return (0, 0)
        if line_number > len(lines):
            # Empty final line after a trailing newline.
            end = len(self._text)
            return (end, end)
        start = sum(len(line) for line in lines[:line_number - 1])
        end = start + len(lines[line_number - 1])
        return (start, end)

    def _marker(self) -> str:
        return _COMMENT_MARKERS.get(self.language.lower(), "# ")

    def insert(self, text: str) -> EditResult:
        if not text:
            return EditResult("insert", False, False, "nothing to insert")
        self._push_undo()
        if self._selection is not None:
            start, end = self._selection
            self._text = self._text[:start] + text + self._text[end:]
            self._cursor = start + len(text)
            self._selection = None
        else:
            pos = self._cursor
            self._text = self._text[:pos] + text + self._text[pos:]
            self._cursor = pos + len(text)
        return EditResult("insert", True, True, f"inserted {len(text)} chars")

    def go_to_line(self, line: int) -> EditResult:
        bounds = self._line_bounds(line)
        if bounds is None:
            return EditResult(
                "go_to_line", False, False,
                f"line {line} out of range (1..{self.line_count})", line=self.line_col[0],
            )
        self._cursor = bounds[0]
        self._selection = None
        return EditResult("go_to_line", True, False, f"line {line}", line=line)

    def select_word(self) -> EditResult:
        if not self._text:
            return EditResult("select_word", False, False, "buffer is empty")
        pos = min(self._cursor, len(self._text) - 1)

        def is_word(ch: str) -> bool:
            return ch.isalnum() or ch == "_"

        if not is_word(self._text[pos]):
            if pos > 0 and is_word(self._text[pos - 1]):
                pos -= 1
            else:
                return EditResult("select_word", False, False, "no word at cursor")
        start = pos
        while start > 0 and is_word(self._text[start - 1]):
            start -= 1
        end = pos + 1
        while end < len(self._text) and is_word(self._text[end]):
            end += 1
        self._selection = (start, end)
        self._cursor = end
        selected = self._text[start:end]
        return EditResult(
            "select_word", True, False, f"selected {selected}", selected=selected,
            line=self.line_col[0],
        )

    def delete_line(self) -> EditResult:
        if not self._text:
            return EditResult("delete_line", False, False, "buffer is empty")
        lines = self._text.splitlines(keepends=True)
        index = min(self._text[:self._cursor].count("\n"), len(lines) - 1)
        start = sum(len(line) for line in lines[:index])
        new_text = "".join(lines[:index] + lines[index + 1:])
        self._push_undo()
        self._text = new_text
        self._cursor = min(start, len(new_text))
        self._selection = None
        return EditResult(
            "delete_line", True, True, f"deleted line {index + 1}", line=index + 1,
        )

    def comment_line(self) -> EditResult:
        marker = self._marker()
        line_number = self.line_col[0]
        bounds = self._line_bounds(line_number)
        if bounds is None:
            return EditResult("comment_line", False, False, "no current line")
        start, end = bounds
        line = self._text[start:end]
        if line.lstrip().startswith(marker.strip()):
            return EditResult(
                "comment_line", False, False, f"line {line_number} is already commented",
                line=line_number,
            )
        self._push_undo()
        indent = len(line) - len(line.lstrip(" "))
        insert_at = start + indent
        self._text = self._text[:insert_at] + marker + self._text[insert_at:]
        if self._cursor >= insert_at:
            self._cursor = min(self._cursor + len(marker), len(self._text))
        return EditResult(
            "comment_line", True, True, f"commented line {line_number}", line=line_number,
        )

    def uncomment_line(self) -> EditResult:
        marker = self._marker()
        line_number = self.line_col[0]
        bounds = self._line_bounds(line_number)
        if bounds is None:
            return EditResult("uncomment_line", False, False, "no current line")
        start, end = bounds
        line = self._text[start:end]
        indent = len(line) - len(line.lstrip(" "))
        if not line[indent:].startswith(marker.strip()):
            return EditResult(
                "uncomment_line", False, False, f"line {line_number} is not commented",
                line=line_number,
            )
        remove_at = start + indent
        remove = marker if line[indent:].startswith(marker) else marker.strip()
        self._push_undo()
        self._text = self._text[:remove_at] + self._text[remove_at + len(remove):]
        if self._cursor >= remove_at:
            self._cursor = max(remove_at, self._cursor - len(remove))
        return EditResult(
            "uncomment_line", True, True, f"uncommented line {line_number}", line=line_number,
        )

    def replace(self, old: str, new: str) -> EditResult:
        if not old:
            return EditResult("replace", False, False, "nothing to replace")
        count = self._text.count(old)
        if count == 0:
            return EditResult("replace", False, False, f"{old!r} not found")
        self._push_undo()
        self._text = self._text.replace(old, new)
        self._cursor = min(self._cursor, len(self._text))
        self._selection = None
        return EditResult(
            "replace", True, True, f"replaced {count} occurrence(s)", count=count,
            line=self.line_col[0],
        )

    def rename(self, old: str, new: str) -> EditResult:
        if not old or not new:
            return EditResult("rename", False, False, "rename needs old and new names")
        pattern = re.compile(
            r"(?<![A-Za-z0-9_])" + re.escape(old) + r"(?![A-Za-z0-9_])"
        )
        new_text, count = pattern.subn(new, self._text)
        if count == 0:
            return EditResult("rename", False, False, f"{old!r} not found")
        self._push_undo()
        self._text = new_text
        self._cursor = min(self._cursor, len(self._text))
        self._selection = None
        return EditResult(
            "rename", True, True, f"renamed {count} occurrence(s)", count=count,
            line=self.line_col[0],
        )

    def undo(self) -> EditResult:
        if not self._undo:
            return EditResult("undo", False, False, "nothing to undo")
        self._redo.append(self._snapshot())
        self._text, self._cursor, self._selection = self._undo.pop()
        return EditResult("undo", True, True, "undo", line=self.line_col[0])

    def redo(self) -> EditResult:
        if not self._redo:
            return EditResult("redo", False, False, "nothing to redo")
        self._undo.append(self._snapshot())
        self._text, self._cursor, self._selection = self._redo.pop()
        return EditResult("redo", True, True, "redo", line=self.line_col[0])

    def apply(self, command: EditCommand | str) -> EditResult:
        parsed = parse_edit_command(command) if isinstance(command, str) else command
        if parsed is None:
            return EditResult("unknown", False, False, "unrecognized edit command")
        if parsed.kind == "undo":
            return self.undo()
        if parsed.kind == "redo":
            return self.redo()
        if parsed.kind == "delete_line":
            return self.delete_line()
        if parsed.kind == "select_word":
            return self.select_word()
        if parsed.kind == "comment_line":
            return self.comment_line()
        if parsed.kind == "uncomment_line":
            return self.uncomment_line()
        if parsed.kind == "go_to_line":
            return self.go_to_line(parsed.line)
        if parsed.kind == "replace":
            return self.replace(parsed.old, parsed.new)
        if parsed.kind == "rename":
            return self.rename(parsed.old, parsed.new)
        return EditResult(parsed.kind, False, False, f"unknown edit command: {parsed.kind}")


# -- push-to-talk session with latency budget -------------------------------


class CodeDictationState(Enum):
    IDLE = "idle"
    LISTENING = "listening"
    PROCESSING = "processing"


@dataclass
class CodeDictationConfig:
    mode: DictationMode = DictationMode.HOLD
    max_seconds: float = 60.0
    first_partial_budget_ms: float = 500.0
    paste_delay_ms: int = 0
    language: str = "python"


@dataclass
class PartialEvent:
    text: str
    latency_ms: float


@dataclass
class CodeDictationResult:
    text: str = ""
    raw_text: str = ""
    seconds: float = 0.0
    sink_result: str = ""
    refused_reason: str = ""
    first_partial_ms: float | None = None
    latency_budget_ms: float = 500.0
    budget_met: bool = False
    partials: list[PartialEvent] = field(default_factory=list)
    edit_kind: str = ""
    buffer_changed: bool = False

    @property
    def refused(self) -> bool:
        return bool(self.refused_reason)

    def to_receipt(self) -> dict:
        return {
            "chars": len(self.text),
            "truncated": len(self.text) > RECEIPT_TEXT_LIMIT,
            "text_preview": self.text[:RECEIPT_TEXT_LIMIT],
            "seconds": round(float(self.seconds), 3),
            "sink_result": self.sink_result,
            "refused_reason": self.refused_reason,
            "first_partial_ms": (
                None if self.first_partial_ms is None
                else round(float(self.first_partial_ms), 3)
            ),
            "latency_budget_ms": round(float(self.latency_budget_ms), 3),
            "budget_met": bool(self.budget_met),
            "partial_count": len(self.partials),
            "edit_kind": self.edit_kind,
            "buffer_changed": bool(self.buffer_changed),
        }


class PartialListener(Protocol):
    def __call__(self, event: PartialEvent) -> None: ...


class CodeDictationSession:
    """Push-to-talk state machine: capture -> partials -> format/edit -> sink.

    ``clock`` and ``sleep`` are injectable. Each captured chunk produces a
    partial transcript; the first non-empty partial's latency from key-press is
    compared against ``first_partial_budget_ms`` (strictly less than the
    budget). A text buffer can be supplied so ordinary dictation inserts the
    formatted code and spoken edit commands mutate it with undo/redo.
    """

    def __init__(
        self,
        capture: Capture,
        stt: STT,
        sink: DictationSink,
        config: CodeDictationConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        buffer: TextBuffer | None = None,
        formatter: CodeFormatter | None = None,
        on_partial: PartialListener | None = None,
    ) -> None:
        self.capture = capture
        self.stt = stt
        self.sink = sink
        self.config = config if config is not None else CodeDictationConfig()
        self._clock = clock
        self._sleep = sleep
        self.buffer = buffer
        self.formatter = formatter if formatter is not None else CodeFormatter()
        self._on_partial = on_partial
        self._state = CodeDictationState.IDLE
        self._stop_requested = False
        self._started_at = 0.0
        self._audio = bytearray()
        self._partials: list[PartialEvent] = []
        self._first_partial_ms: float | None = None
        self._capped = False
        self.last_result: CodeDictationResult | None = None

    @property
    def state(self) -> CodeDictationState:
        return self._state

    @property
    def active(self) -> bool:
        return self._state is CodeDictationState.LISTENING

    @property
    def partials(self) -> list[PartialEvent]:
        return list(self._partials)

    def _elapsed(self) -> float:
        return max(0.0, self._clock() - self._started_at)

    def start(self) -> None:
        """IDLE -> LISTENING; a press while active is a no-op."""
        if self._state is not CodeDictationState.IDLE:
            return
        self._state = CodeDictationState.LISTENING
        self._stop_requested = False
        self._started_at = self._clock()
        self._audio = bytearray()
        self._partials = []
        self._first_partial_ms = None
        self._capped = False

    def _emit_partial(self) -> None:
        try:
            text = (self.stt.transcribe_partial(bytes(self._audio)) or "").strip()
        except Exception:
            return  # a failed partial does not kill capture; final fails closed
        if not text:
            return
        now = self._clock()
        latency_ms = round(max(0.0, (now - self._started_at) * 1000.0), 3)
        if self._first_partial_ms is None:
            self._first_partial_ms = latency_ms
        event = PartialEvent(text=text, latency_ms=latency_ms)
        self._partials.append(event)
        if self._on_partial is not None:
            try:
                self._on_partial(event)
            except Exception:
                pass

    def _capture_until_stop(self) -> None:
        while not self._stop_requested:
            if self._elapsed() >= self.config.max_seconds:
                self._capped = True
                break
            chunk = self.capture.read(CHUNK_BYTES)
            if not chunk:
                break
            self._audio += chunk
            self._emit_partial()

    def _result(self, **kwargs) -> CodeDictationResult:
        budget = self.config.first_partial_budget_ms
        first = kwargs.pop("first_partial_ms", self._first_partial_ms)
        result = CodeDictationResult(
            latency_budget_ms=budget,
            first_partial_ms=first,
            budget_met=(first is not None and first < budget),
            partials=list(self._partials),
            **kwargs,
        )
        self.last_result = result
        return result

    def stop(self) -> CodeDictationResult:
        """Release: transcribe, format or edit, then deliver to the guarded sink."""
        if self._state is not CodeDictationState.LISTENING:
            self._state = CodeDictationState.IDLE
            return self._result(refused_reason="not recording")
        try:
            self._capture_until_stop()
        except Exception as exc:
            self._state = CodeDictationState.IDLE
            self._stop_requested = True
            return self._result(
                refused_reason=f"capture failed: {type(exc).__name__}: {exc}",
            )
        self._stop_requested = True
        seconds = round(min(self._elapsed(), self.config.max_seconds), 3)
        self._state = CodeDictationState.PROCESSING
        try:
            raw = (self.stt.transcribe_partial(bytes(self._audio)) or "").strip()
        except Exception as exc:
            self._state = CodeDictationState.IDLE
            return self._result(
                seconds=seconds,
                refused_reason=f"stt failed: {type(exc).__name__}: {exc}",
            )
        if not raw:
            self._state = CodeDictationState.IDLE
            return self._result(seconds=seconds)

        if self.buffer is not None:
            command = parse_edit_command(raw)
            if command is not None:
                edit = self.buffer.apply(command)
                self._state = CodeDictationState.IDLE
                message = edit.message
                return self._result(
                    raw_text=raw,
                    seconds=seconds,
                    sink_result=f"edit: {message}" if edit.applied else REFUSAL_PREFIX + message,
                    refused_reason="" if edit.applied else message,
                    edit_kind=command.kind,
                    buffer_changed=edit.changed,
                )

        try:
            formatted = self.formatter.format(raw)
        except FormatError as exc:
            self._state = CodeDictationState.IDLE
            return self._result(
                raw_text=raw,
                seconds=seconds,
                refused_reason=f"format failed: {exc}",
            )
        if not formatted:
            self._state = CodeDictationState.IDLE
            return self._result(raw_text=raw, seconds=seconds)
        if self.config.paste_delay_ms > 0:
            self._sleep(self.config.paste_delay_ms / 1000.0)
        sink_result = self.sink.write(formatted)
        refused = refusal_reason(sink_result)
        buffer_changed = False
        if not refused and self.buffer is not None:
            insert = self.buffer.insert(formatted)
            buffer_changed = insert.changed
        self._state = CodeDictationState.IDLE
        return self._result(
            text=formatted,
            raw_text=raw,
            seconds=seconds,
            sink_result=sink_result,
            refused_reason=refused,
            buffer_changed=buffer_changed,
        )

    def push_to_talk(self, pressed: bool) -> CodeDictationResult | None:
        """HOLD mode: press starts, release stops and returns the result."""
        if self.config.mode is not DictationMode.HOLD:
            return None
        if pressed:
            self.start()
            return None
        return self.stop()

    def toggle(self) -> CodeDictationResult | None:
        """TOGGLE mode: first press starts, second returns the result."""
        if self.config.mode is not DictationMode.TOGGLE:
            return None
        if self._state is CodeDictationState.IDLE:
            self.start()
            return None
        return self.stop()
