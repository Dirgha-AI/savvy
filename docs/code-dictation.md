# Code dictation

`src/savvy/code_dictation.py` turns spoken code into exact symbols and applies
spoken edit commands to a text buffer. It builds on the guarded dictation sinks
in `src/savvy/dictation.py`, so nothing is typed until the gate has accepted the
text. Everything here is stdlib-only and dependency-injected: no audio device,
desktop, network or real clock is needed to test it.

```python
from savvy.code_dictation import CodeFormatter, TextBuffer

formatter = CodeFormatter()
formatter.format("user name camel case")      # "userName"
formatter.format("if open paren x greater than 0 close paren colon")  # "if (x > 0):"

buffer = TextBuffer("a\nb\nc")
buffer.go_to_line(2)
buffer.apply("delete line")                    # buffer.text == "a\nc"
buffer.undo()                                 # buffer.text == "a\nb\nc"
```

## Spoken-code formatter

`CodeFormatter.format(spoken)` is deterministic and token-based. English words
accumulate into an identifier; phrase commands flush or transform what has been
accumulated so far.

| Category | Phrases | Result |
|---|---|---|
| Case | `camel case`, `snake case`, `pascal case`, `screaming snake case`, `constant case`, `kebab case` | `userName`, `user_name`, `UserName`, `USER_NAME`, `USER_NAME`, `user-name` |
| Quotes | `double quote`, `single quote`, `back tick` (also `quote`, `backtick`) | `"text"`, `'text'`, `` `text` `` |
| Brackets | `open/close paren`, `open/close bracket`, `open/close brace`, `open/close angle` | `( )`, `[ ]`, `{ }`, `< >` |
| Layout | `new line`, `tab`, `indent`, `space` | `\n`, `\t`, four spaces, one space |
| Punctuation | `colon`, `comma`, `semicolon`, `dot`, `underscore`, `dash`/`hyphen`, `backslash`, `hash`/`pound`, `dollar`, `tilde`, `at sign`, `question mark`, `double colon` | `:`, `,`, `;`, `.`, `_`, `-`, `\`, `#`, `$`, `~`, `@`, `?`, `::` |
| Operators | `equals`, `equals equals`/`double equals`, `not equals`, `greater than`, `less than`, `greater than or equal`, `less than or equal`, `plus`, `minus`, `star`/`times`, `slash`, `percent`, `ampersand`, `pipe`, `caret`, `plus equals`, `minus equals`, `arrow`, `fat arrow` | `=`, `==`, `!=`, `>`, `<`, `>=`, `<=`, `+`, `-`, `*`, `/`, `%`, `&`, `\|`, `^`, `+=`, `-=`, `->`, `=>` |
| Prefix | `bang`, `exclamation mark`, `exclamation point` | `!` glued to the next word |

Rules that hold for every phrase:

- A case marker applies to the identifier words just spoken (`user name camel
  case`) or, when no words are pending, to the words that follow (`camel case
  user name`).
- `dot`, `underscore` and the other attach phrases glue to both sides, so
  `config dot server dot host` is `config.server.host`.
- Opening brackets glue to the following word and closing brackets glue to the
  preceding one. Control-flow keywords keep a space before a bracket
  (`if (x)`); call-like names do not (`print(x)`).
- Binary operators are surrounded by spaces. A newline trims the trailing
  spaces before it, and the final result has no trailing spaces.
- A quoted literal closes only with the same phrase that opened it, so
  `single quote` spoken inside a double-quoted literal is content. The quote
  character and backslash are escaped in the literal.

Fail-closed errors (`FormatError`): an unclosed quote, a case marker with no
identifier words, conflicting case markers, and an unknown case name.

The 30-case corpus in `tests/fixtures/code_dictation_corpus.jsonl` pins exact
input and output strings for every category above.

## Edit commands

`parse_edit_command(spoken)` returns an `EditCommand` for a command phrase and
`None` for ordinary dictation. `TextBuffer.apply(...)` accepts either the spoken
string or a parsed command.

| Command | Phrases | Effect |
|---|---|---|
| Delete line | `delete line`, `delete the line`, `delete current line` | Removes the line at the cursor |
| Undo / redo | `undo`, `redo` | Snapshot-based history |
| Select word | `select word`, `select the word` | Selects the word at or before the cursor |
| Replace | `replace X with Y` | Replaces every occurrence; matching outer quotes are stripped |
| Go to line | `go to line N`, `goto line N` | Moves the cursor to the start of line N |
| Comment line | `comment line`, `comment the line` | Inserts the language's marker after the indentation |
| Uncomment line | `uncomment line` | Removes the marker after the indentation |
| Rename | `rename X to Y`, `rename X as Y` | Replaces whole-word matches only |

`TextBuffer` keeps one snapshot stack for undo and one for redo. A text edit
pushes a snapshot and clears redo; a failed command (nothing found, line out of
range, already commented, nothing to undo) returns `applied=False` and leaves
the buffer, cursor and history untouched. Comment markers follow the buffer's
language (`#` for Python, `//` for JavaScript/TypeScript/Rust/Go, `--` for SQL,
and so on), defaulting to `#`.

## Push-to-talk session

`CodeDictationSession` is a small state machine: `IDLE -> LISTENING ->
PROCESSING -> IDLE`. Capture, STT, sink, clock and sleep are injected.

- `HOLD` mode: `push_to_talk(True)` starts, `push_to_talk(False)` stops.
- `TOGGLE` mode: `toggle()` starts on the first press and stops on the second.
- A press while listening is a no-op; a release while idle is refused with
  `not recording`.
- Every captured chunk produces a partial transcript event. A failing partial
  or partial listener never kills capture; the final transcription fails closed.
- `max_seconds` caps capture. `paste_delay_ms` waits on the injected sleep
  before delivery.

The first non-empty partial's latency is measured from key-press and reported as
`first_partial_ms` (rounded to 0.001 ms). `budget_met` is true only when that
latency is strictly below `first_partial_budget_ms` (500 ms by default). A turn
with no partial has nothing to measure and reports `budget_met=False`.

Delivery reuses the guarded sinks from `dictation.py`: a refusing sink (for
example, credential text) leaves the buffer unchanged and carries the named
reason in `refused_reason`. A spoken edit command mutates the buffer instead of
typing anything. `CodeDictationResult.to_receipt()` returns counts, timings and
a bounded text preview only, never audio.

## Tests

```bash
PYTHONPATH=src python -m pytest tests/test_code_dictation.py -q
```

The suite covers the 30-case corpus, formatter fail-closed paths, command
parsing, buffer edits with undo/redo, the state machine, latency budgets
(under, over, exact boundary, custom, no partial) and guarded delivery, all with
injected fakes.
