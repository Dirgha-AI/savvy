# Savvy voice commands

Savvy's voice path has two stdlib-only layers above the line grammar:

- `src/savvy/voice_grammar.py` turns one spoken utterance into a structured
  `VoiceCommand` (intent, slots, confidence, clarification). It is pure: no audio, no
  model, no I/O.
- `src/savvy/spoken_confirm.py` drives a `VoiceCommandSession`: gate first, dry-run by
  default, and an explicit spoken confirmation before any write, spend or destructive
  action. Every turn appends a hash-chained receipt.

Speech-to-text stays a plug (`src/savvy/voice.py`); both modules consume text and know
nothing about microphones.

## 1. Parsing an utterance

```python
from savvy.voice_grammar import parse_voice_command

cmd = parse_voice_command("pay twenty five dollars to alice")
cmd.intent      # "spend"
cmd.slots       # {"amount": 25, "currency": "USD", "target": "alice"}
cmd.confidence  # 0.95
cmd.needs_clarification  # False
```

`VoiceCommand` carries `intent`, `slots`, `confidence`, `clarification`, `alternatives`
and `normalized`. The intent vocabulary is `open, click, type, scroll, run, spend,
delete, approve, cancel, confirm` (`INTENTS`); anything unrecognized is `unknown`.
A command is acted on only at or above `CONFIDENCE_THRESHOLD` (0.7) with no
clarification pending.

## 2. Normalization and tokenization

Before matching, `_prepare` folds smart quotes and dashes, drops apostrophes so
`don't` becomes `dont`, removes thousands separators (`1,200` -> `1200`), expands
currency symbols to codes (`$` -> `usd`), collapses whitespace and lowercases through
`_fold`. `_fold` strips Latin diacritics with NFKD but leaves non-Latin scripts intact,
so `ÉCRIS` and `écris` match while Devanagari stays Devanagari.

Tokenization keeps combining marks attached to their word, so a Devanagari verb such as
`हटाओ` is one token (base consonants plus the `ा` matra), not several fragments. Verbs
are matched through a multilingual alias table (English, Spanish, French, German, Hindi
transliteration and Devanagari); unknown words stay unknown rather than being guessed
into an intent.

## 3. Slots

| Intent | Required | Slots | Examples |
|---|---|---|---|
| `open` | target | `target` | `open the settings app` -> `settings app` |
| `click` | target | `target`, `count`, `button` | `double click the folder`, `right click desktop`, `click save 3 times` |
| `type` | text | `text`, `target` | `type "Hello, World!" into the name field` |
| `scroll` | direction | `direction`, `amount`, `unit` | `scroll down 2 pages`, `scroll up 500 pixels` |
| `run` | command | `command` | `run the command make build` -> `make build` |
| `spend` | amount | `amount`, `currency`, `target` | `pay 20 dollars to alice`, `spend 1.5k rupees on hosting` |
| `delete` | target | `target` | `delete report.pdf` |
| `approve` | - | `target` | `approve request 42` |
| `cancel` | - | `target`, `negated`, `action` | `cancel the order`, `don't delete that file` |
| `confirm` | code or action | `code`, `action`, `target`, ... | `confirm 4821`, `confirm delete report.pdf` |

Numbers accept digits, decimals, `k`/`thousand`/`m`/`million` scaling and compound
word numbers (`twenty five`, `one hundred twenty`, `a thousand`). A currency symbol or
word next to the amount wins over a bare number; `_find_amount` checks currency-adjacent
numbers first and only then falls back to the first bare number. Click counts, scroll
units and the type connector (`into`, `in`, `to`, `dans`) are parsed from the same
token stream.

## 4. Negation, cancel and ambiguity

A negation in front of a command is not executed as its positive: `don't delete that
file`, `do not pay alice` and `never remove backup` parse as `cancel` with
`{"negated": True, "action": "delete" | "spend" | ...}`. Plain cancel words (`cancel`,
`stop`, `abort`, `never mind`, and their translations) also parse as `cancel`.

An explicit disjunction between two different intents (`open or run the report`) is
ambiguous: the result has low confidence, `alternatives=("open", "run")` and a
clarification question. A missing required slot (`open`, `pay alice`, `confirm`) returns
the intent with a clarification prompt and confidence 0.45; an unrecognized utterance
returns `unknown` at confidence 0.0. In every case `needs_clarification` is true and the
caller should ask rather than act.

## 5. Mapping to the gate

`command_to_action` maps a parsed command onto the gate's `Action`: `open`/`click`/
`type`/`scroll` keep their natural kinds, `run` and `delete` become `script` actions,
`spend` becomes an `api` action (`pay 20 USD to alice`), and `approve`/`cancel`/
`confirm` become `approve`/`say` actions. The gate then classifies the result exactly
like any other action: spend is `SPEND`, delete is `DESTRUCTIVE`, opening settings is
`ALLOW`, and running `rm -rf /` or typing a password is `BLOCK`.

## 6. Spoken confirmation

`VoiceCommandSession` holds a pending risky action and only executes it after an
explicit confirm bound to that action:

```python
from savvy.receipts import ReceiptLog
from savvy.spoken_confirm import VoiceCommandSession

session = VoiceCommandSession(ReceiptLog("receipts.jsonl"))  # dry-run by default
first = session.handle("delete report.pdf")
first.status        # "needs_confirm"
first.reply         # "Say confirm 4821 to delete, or cancel."
session.handle("yes")                 # clarify: bare yes is not consent
session.handle("confirm 4821")        # executes in dry-run, clears pending
```

The rules, in order:

1. **Gate first.** The action is classified before anything is held or dispatched. A
   `BLOCK` decision (credentials, hard destructive rules) is receipted as `blocked` and
   never creates a pending confirmation.
2. **Confirm risky actions.** A gate `CONFIRM` decision, or a risk in
   `DEFAULT_CONFIRM_RISKS` (`write`, `spend`, `destructive`), creates a
   `PendingConfirmation` with a deterministic four-digit code derived from the action
   hash and command id. Read-only commands proceed through the actuator directly.
3. **Explicit confirm only.** The confirmation must bind to the pending action, either
   by code (`confirm 4821`) or by action and target (`confirm delete report.pdf`). A
   bare `confirm` or `yes` only clarifies; a code or target mismatch is rejected and the
   pending action stays open.
4. **Cancel and supersede.** `cancel` (or a negated phrase) aborts the pending action.
   A new command supersedes it. Both are receipted.
5. **Timeout.** A pending confirmation expires after `ttl_s` (default 15 s) on the
   injected clock; an expired confirmation never executes, even if the next utterance
   tries to confirm it. `session.expire()` reports the timeout to a background caller.
6. **Receipts.** Every request, confirmation, cancellation, timeout and execution
   appends a receipt. Payloads hold fixed fields and SHA-256 digests only: the raw
   utterance, the target and the spoken code never appear. A confirm receipt binds the
   pending action hash to the resulting actuation receipt hash.
7. **Dry-run by default.** With `ActuationMode.DRY_RUN` (the default) nothing is
   dispatched: the actuator plans and receipts the rendered command. A live mode still
   needs an injected executor, and `GUIDE` only speaks.

## 7. Corpus and measured accuracy

`tests/fixtures/voice_utterances.jsonl` holds 100 labelled utterances, ten per intent,
each with an expected intent and expected slot values. The corpus test parses every
row, prints the measured intent accuracy and fails below 95%. Measured on this tree:

```
voice command intent accuracy: 100/100 = 100.0%; slot mismatches: 0
```

## 8. Tests

```bash
python3 -m unittest tests.test_voice_grammar tests.test_spoken_confirm -v
# or
python3 -m pytest tests/test_voice_grammar.py tests/test_spoken_confirm.py -q
```

`tests/test_voice_grammar.py` covers the corpus gate, number/currency/unit slots,
click counts and buttons, type text and target, open targets, multilingual
normalization, missing-slot clarifications, disjunction ambiguity, unknown input,
negation/cancel and the gate mapping. `tests/test_spoken_confirm.py` covers gate-first
blocking, explicit confirm and rejection, cancel and negation, timeout, supersede,
receipt privacy and binding, dry-run default and the confirm-risk override. No audio,
model or network is used: the tests inject a fake clock, a fake executor and a
temporary receipt log.
