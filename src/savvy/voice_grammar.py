"""Deterministic voice-command grammar: utterance -> structured command.

This is the spoken-intent layer above the planner line grammar. It parses one
utterance into an intent (open, click, type, scroll, run, spend, delete,
approve, cancel, confirm) plus typed slots (target, text, amount, currency,
unit, direction, code, ...), with a confidence score and a clarification
question when the utterance is ambiguous or missing a required slot.

It is stdlib-only and pure: no audio, no model, no I/O. Normalization folds
Latin accents and case, expands currency symbols, handles common number words
and thousands separators, and maps a small multilingual verb alias table
(Spanish, French, German, Hindi transliteration and Devanagari) onto the same
canonical intents. Unknown words stay unknown rather than guessing.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from .gate import Action

INTENTS = (
    "open", "click", "type", "scroll", "run", "spend",
    "delete", "approve", "cancel", "confirm",
)

#: Confidence at or above this is treated as clear enough to act on.
CONFIDENCE_THRESHOLD = 0.7

_CLEAR = 0.95
_MISSING_SLOT = 0.45
_AMBIGUOUS = 0.35
_UNKNOWN = 0.0

_CURRENCY_SYMBOLS = {
    "$": "usd", "€": "eur", "£": "gbp", "₹": "inr", "¥": "jpy",
}

_CURRENCY_WORDS = {
    "usd": "USD", "dollar": "USD", "dollars": "USD", "buck": "USD", "bucks": "USD",
    "eur": "EUR", "euro": "EUR", "euros": "EUR",
    "gbp": "GBP", "pound": "GBP", "pounds": "GBP", "quid": "GBP",
    "inr": "INR", "rupee": "INR", "rupees": "INR", "rs": "INR",
    "rupaye": "INR", "rupay": "INR", "रुपये": "INR", "रुपए": "INR",
    "jpy": "JPY", "yen": "JPY", "yuan": "CNY", "cny": "CNY", "renminbi": "CNY",
}

_UNITS = {
    "percent": "percent", "%": "percent",
    "pixel": "pixel", "pixels": "pixel", "px": "pixel",
    "line": "line", "lines": "line", "ligne": "line", "lignes": "line",
    "zeile": "line", "zeilen": "line", "linea": "line", "lineas": "line",
    "page": "page", "pages": "page", "pagina": "page", "paginas": "page",
    "seite": "page", "seiten": "page",
    "screen": "screen", "screens": "screen",
    "second": "second", "seconds": "second", "sec": "second", "secs": "second",
    "minute": "minute", "minutes": "minute", "min": "minute",
    "step": "step", "steps": "step",
    "meter": "meter", "meters": "meter", "metre": "meter", "metres": "meter",
    "kilometer": "kilometer", "kilometers": "kilometer", "km": "kilometer",
}

_DIRECTIONS = {
    "up": "up", "down": "down", "left": "left", "right": "right",
    "arriba": "up", "abajo": "down", "izquierda": "left", "derecha": "right",
    "haut": "up", "bas": "down", "gauche": "left", "droite": "right",
    "oben": "up", "unten": "down", "links": "left", "rechts": "right",
    "upar": "up", "uper": "up", "neeche": "down", "nichhe": "down",
    "baayein": "left", "dayein": "right",
    "ऊपर": "up", "नीचे": "down", "बाएं": "left", "दाएं": "right",
}

_INTENT_KEYWORDS: dict[str, frozenset[str]] = {
    "open": frozenset({
        "open", "launch", "start", "go",
        "abrir", "abre", "ouvre", "ouvrir",
        "offne", "oeffne", "kholo", "khol", "खोलो",
    }),
    "click": frozenset({
        "click", "tap", "press",
        "clic", "clique", "cliquer", "klicke", "klicken", "क्लिक",
    }),
    "type": frozenset({
        "type", "write", "enter", "say", "dictate", "insert",
        "escribe", "escribir", "teclea", "teclear",
        "tape", "ecris", "ecrire", "saisis",
        "tippe", "tippen", "schreibe", "schreiben",
        "likho", "likh", "लिखो",
    }),
    "scroll": frozenset({
        "scroll", "swipe",
        "desplaza", "desplazar", "desliza",
        "defile", "defiler", "scrolle", "scrollen",
        "स्क्रॉल",
    }),
    "run": frozenset({
        "run", "execute", "exec",
        "ejecuta", "ejecutar", "corre",
        "lance", "lancer",
        "fuhre", "ausfuhren", "starte",
        "chalao", "चलाओ",
    }),
    "spend": frozenset({
        "pay", "spend", "buy", "purchase", "send", "transfer", "wire",
        "charge", "checkout",
        "paga", "pagar", "gasta", "gastar", "compra", "comprar",
        "paie", "payer", "depense", "depenser", "achete", "acheter",
        "bezahle", "bezahlen", "kaufe", "kaufen", "ausgeben",
        "kharch", "खर्च",
    }),
    "delete": frozenset({
        "delete", "remove", "erase", "trash", "wipe",
        "borra", "borrar", "elimina", "eliminar",
        "supprime", "supprimer", "efface", "effacer",
        "losche", "loschen", "entferne", "entfernen", "entfernen",
        "hatao", "mitao", "हटाओ", "मिटाओ",
    }),
    "approve": frozenset({
        "approve", "accept", "allow", "authorize",
        "autorise", "autoriser", "aprueba", "aprobar", "autoriza", "autorizar",
        "approuve", "approuver", "valide", "valider",
        "genehmige", "genehmige", "genehmigen",
        "manzoor", "manzoori", "मंजूरी",
    }),
    "cancel": frozenset({
        "cancel", "abort", "stop",
        "annule", "annuler", "cancelar", "anula", "anular",
        "abbrechen", "storniere", "radd", "ruko", "रद्द", "रोको",
    }),
    "confirm": frozenset({
        "confirm", "confirms", "confirma", "confirme", "confirmer",
        "bestatige", "bestatigen", "pushti", "पुष्टि",
    }),
}

_INTENT_BY_WORD: dict[str, tuple[str, ...]] = {}
for _intent, _words in _INTENT_KEYWORDS.items():
    for _word in _words:
        _INTENT_BY_WORD.setdefault(_word, ())
        _INTENT_BY_WORD[_word] = _INTENT_BY_WORD[_word] + (_intent,)

_LEADING_FILLERS = frozenset({
    "hey", "savvy", "please", "kindly", "can", "could", "would", "you",
    "por", "favor", "porfavor", "bitte", "sil", "te", "plait", "s'il",
    "yes", "ok", "okay", "just", "now",
})

_CONNECTORS = frozenset({
    "the", "a", "an", "my", "our", "this", "that", "these", "those",
    "on", "at", "to", "in", "into", "for", "of", "from", "with", "by",
    "el", "la", "las", "los", "un", "una", "unos", "unas", "de", "del", "al",
    "en", "le", "les", "une", "du", "des", "sur", "dans", "pour",
    "der", "die", "das", "den", "dem", "auf", "im", "zur", "zum", "aus",
    "ko", "se", "mera", "meri", "karo", "kro", "please", "now",
})

_NEGATIONS = frozenset({"not", "dont", "never", "no", "cannot", "cant"})
_DO_WORDS = frozenset({"do", "does", "did"})

_ONES = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19,
}
_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_NUMBER_WORDS = frozenset(_ONES) | frozenset(_TENS) | frozenset({"hundred", "thousand"})

_NUM_RE = re.compile(r"^\d+(?:\.\d+)?$")
_CONFIRM_CODE_RE = re.compile(r"^\d{2,8}$")
_QUOTED_RE = re.compile(r'"([^"]+)"|\'([^\']+)\'')


@dataclass(frozen=True)
class VoiceCommand:
    """One structured voice command with slots, confidence and clarification."""

    intent: str
    slots: dict[str, Any] = field(default_factory=dict)
    confidence: float = 1.0
    clarification: str = ""
    alternatives: tuple[str, ...] = ()
    normalized: str = ""

    @property
    def needs_clarification(self) -> bool:
        return bool(self.clarification) or self.confidence < CONFIDENCE_THRESHOLD

    def to_action(self) -> Action:
        return command_to_action(self)


def _fold(text: str) -> str:
    """Lowercase and strip Latin diacritics; leave non-Latin scripts intact."""
    out: list[str] = []
    for ch in text:
        if ord(ch) < 0x2C60:  # Latin blocks incl. Latin Extended
            decomposed = unicodedata.normalize("NFKD", ch)
            out.append("".join(c for c in decomposed if not unicodedata.combining(c)))
        else:
            out.append(ch)
    return "".join(out).lower()


def _prepare(text: str) -> tuple[str, str]:
    """Return (display_text, folded_text) with punctuation/currency normalized."""
    base = text or ""
    base = base.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
    base = base.replace("–", " ").replace("—", " ")
    base = re.sub(r"(?<=\w)'(?=\w)", "", base)  # don't -> dont
    base = re.sub(r"(?<=\d),(?=\d{3}\b)", "", base)  # 1,200 -> 1200
    for symbol, code in _CURRENCY_SYMBOLS.items():
        base = base.replace(symbol, f" {code} ")
    base = re.sub(r"\s+", " ", base).strip()
    return base, _fold(base)


def _is_word_char(ch: str) -> bool:
    """Word char: alnum or a combining mark (Devanagari matras etc.)."""
    return ch.isalnum() or unicodedata.category(ch).startswith("M")


def _tokenize(text: str) -> list[tuple[str, int, int]]:
    """Split into (token, start, end); combining marks stay inside their word."""
    tokens: list[tuple[str, int, int]] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch.isdigit():
            j = i + 1
            while j < n and text[j].isdigit():
                j += 1
            if j + 1 < n and text[j] == "." and text[j + 1].isdigit():
                j += 1
                while j < n and text[j].isdigit():
                    j += 1
            tokens.append((text[i:j], i, j))
            i = j
        elif ch == "%":
            tokens.append(("%", i, i + 1))
            i += 1
        elif _is_word_char(ch):
            j = i + 1
            while j < n:
                if _is_word_char(text[j]):
                    j += 1
                elif text[j] in "._" and j + 1 < n and _is_word_char(text[j + 1]):
                    j += 1
                else:
                    break
            tokens.append((text[i:j], i, j))
            i = j
        else:
            i += 1
    return tokens


def _is_number_token(token: str) -> bool:
    return bool(_NUM_RE.fullmatch(token))


def _parse_number_at(tokens: list[str], i: int) -> tuple[int | float, int] | None:
    """Parse a numeric or word-number expression starting at ``i``."""
    if i >= len(tokens):
        return None
    tok = tokens[i]
    value: float | int | None = None
    consumed = 0
    if _is_number_token(tok):
        value = float(tok)
        consumed = 1
        if i + 1 < len(tokens) and tokens[i + 1] in ("k", "thousand"):
            value *= 1000
            consumed += 1
        elif i + 1 < len(tokens) and tokens[i + 1] in ("m", "million"):
            value *= 1_000_000
            consumed += 1
    elif tok in _NUMBER_WORDS or (tok == "a" and i + 1 < len(tokens)
                                  and tokens[i + 1] in ("hundred", "thousand")):
        total = 0
        current = 0
        j = i
        if tokens[j] == "a":
            current = 1
            j += 1
        while j < len(tokens):
            word = tokens[j]
            if word in _ONES:
                current += _ONES[word]
            elif word in _TENS:
                current += _TENS[word]
            elif word == "hundred":
                current = (current or 1) * 100
            elif word == "thousand":
                total += (current or 1) * 1000
                current = 0
            else:
                break
            j += 1
        if j == i:
            return None
        value = total + current
        consumed = j - i
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        return int(value), consumed
    return value, consumed


def _strip_lead_words(raw: str, words: frozenset[str]) -> str:
    s = raw.strip().strip("\"'")
    changed = True
    while changed and s:
        changed = False
        low = _fold(s)
        for word in sorted(words, key=len, reverse=True):
            folded_word = _fold(word)
            if low == folded_word:
                return ""
            if low.startswith(folded_word + " "):
                s = s[len(word):].lstrip(" ,")
                changed = True
                break
    return s.strip().strip(".,!?;:")


def _clean_target(raw: str) -> str:
    return _strip_lead_words(raw, _CONNECTORS)


def _raw_slice(base: str, base_tokens: list[tuple[str, int, int]],
               fold_tokens: list[tuple[str, int, int]], index: int) -> str:
    """Raw text from token ``index`` to the end, preserving punctuation/case."""
    if index >= len(fold_tokens):
        return ""
    if index < len(base_tokens):
        return base[base_tokens[index][1]:].strip()
    return base[fold_tokens[index][1]:].strip()


def _find_keyword(tokens: list[str]) -> tuple[int, str] | None:
    for i, token in enumerate(tokens):
        intents = _INTENT_BY_WORD.get(token)
        if intents:
            return i, intents[0]
    return None


def _parse_intent_keyword(tokens: list[str]) -> tuple[int, str, int]:
    """Find the leading intent keyword/phrase; returns (index, intent, length)."""
    if len(tokens) >= 2 and tokens[0] == "never" and tokens[1] == "mind":
        return 0, "cancel", 2
    if len(tokens) >= 2 and tokens[0] in ("double", "right", "left") and tokens[1] == "click":
        return 0, "click", 2
    if len(tokens) >= 2 and tokens[0] == "go" and tokens[1] == "to":
        return 0, "open", 2
    if len(tokens) >= 2 and tokens[0] == "send" and tokens[1] == "money":
        return 0, "spend", 2
    for i, token in enumerate(tokens):
        intents = _INTENT_BY_WORD.get(token)
        if intents:
            return i, intents[0], 1
    return -1, "", 0


def _find_amount(tokens: list[str]) -> tuple[int | float | None, str, set[int]]:
    """Find a currency-adjacent amount first, then any number; return used indices."""
    # Pass 1: number adjacent to a currency token (before or after).
    for i in range(len(tokens)):
        parsed = _parse_number_at(tokens, i)
        if parsed is None:
            continue
        amount, consumed = parsed
        used = set(range(i, i + consumed))
        before = i - 1
        after = i + consumed
        currency = ""
        if after < len(tokens) and tokens[after] in _CURRENCY_WORDS:
            currency = _CURRENCY_WORDS[tokens[after]]
            used.add(after)
        elif before >= 0 and tokens[before] in _CURRENCY_WORDS:
            currency = _CURRENCY_WORDS[tokens[before]]
            used.add(before)
        if currency:
            return amount, currency, used
    # Pass 2: first bare number.
    for i in range(len(tokens)):
        parsed = _parse_number_at(tokens, i)
        if parsed is None:
            continue
        amount, consumed = parsed
        return amount, "", set(range(i, i + consumed))
    return None, "", set()


def _parse_scroll(tokens: list[str]) -> tuple[str, dict[str, Any]]:
    slots: dict[str, Any] = {}
    for token in tokens:
        direction = _DIRECTIONS.get(token)
        if direction:
            slots["direction"] = direction
            break
    for i in range(len(tokens)):
        parsed = _parse_number_at(tokens, i)
        if parsed is None:
            continue
        amount, consumed = parsed
        slots["amount"] = amount
        next_i = i + consumed
        if next_i < len(tokens) and tokens[next_i] in _UNITS:
            slots["unit"] = _UNITS[tokens[next_i]]
        break
    return slots.get("direction", ""), slots


def _parse_spend(tokens: list[str]) -> tuple[int | float | None, dict[str, Any]]:
    amount, currency, used = _find_amount(tokens)
    if amount is None:
        return None, {}
    slots: dict[str, Any] = {"amount": amount}
    if currency:
        slots["currency"] = currency
    connectors = {"to", "for", "on", "from", "at", "a", "pour", "fur", "para", "por", "an", "auf"}
    amount_indices = [i for i in used]
    amount_start = min(amount_indices)
    # Prefer the first connector after the amount; else the last connector before it.
    after = [i for i, token in enumerate(tokens)
             if i not in used and i > amount_start and token in connectors]
    before = [i for i, token in enumerate(tokens)
              if i not in used and i < amount_start and token in connectors]
    connector_idx = after[0] if after else (before[-1] if before else None)
    target_tokens: list[str] = []
    if connector_idx is not None:
        if connector_idx > amount_start:
            target_tokens = [t for i, t in enumerate(tokens)
                             if i > connector_idx and i not in used]
        else:
            target_tokens = [t for i, t in enumerate(tokens)
                             if i < connector_idx and i not in used]
    else:
        target_tokens = [t for i, t in enumerate(tokens) if i not in used]
    target = _clean_target(" ".join(target_tokens))
    if target:
        slots["target"] = target
    return amount, slots


def _parse_type(rest_raw: str, rest_fold: list[str]) -> dict[str, Any]:
    slots: dict[str, Any] = {}
    quoted = _QUOTED_RE.search(rest_raw)
    connector_idx = None
    for i, token in enumerate(rest_fold):
        if token in ("into", "in", "dans", "to", "en"):
            connector_idx = i
            break
    if quoted is not None:
        text = quoted.group(1) if quoted.group(1) is not None else quoted.group(2)
        slots["text"] = text
        remainder = rest_raw[quoted.end():]
        low_remainder = _fold(remainder)
        m = re.search(r"\b(?:into|in|to|dans)\b", low_remainder)
        if m:
            target = _clean_target(remainder[m.end():])
            if target:
                slots["target"] = target
        return slots
    if connector_idx is not None:
        rest_tokens = _tokenize(rest_raw)
        if connector_idx < len(rest_tokens):
            text = rest_raw[:rest_tokens[connector_idx][1]].strip().strip("\"'")
            if text:
                slots["text"] = text
            if connector_idx + 1 < len(rest_tokens):
                target = _clean_target(rest_raw[rest_tokens[connector_idx + 1][1]:])
                if target:
                    slots["target"] = target
            return slots
    text = rest_raw.strip().strip("\"'")
    if text:
        slots["text"] = text
    return slots


def _parse_confirm(rest_raw: str, rest_fold: list[str],
                   base: str, base_tokens: list[tuple[str, int, int]],
                   fold_tokens: list[tuple[str, int, int]],
                   rest_start: int) -> VoiceCommand:
    cleaned = [t for t in rest_fold]
    # strip leading filler/articles for code/target detection
    lead_words = {"the", "a", "an", "please", "karo", "now", "that", "this"}
    while cleaned and cleaned[0] in lead_words:
        cleaned = cleaned[1:]
    if not cleaned:
        return VoiceCommand(
            "confirm", {}, confidence=0.5,
            clarification="Confirm what? Include the action or confirmation code.",
            normalized=" ".join(rest_fold),
        )
    if cleaned[0] in ("code", "pin") and len(cleaned) >= 2 and _CONFIRM_CODE_RE.fullmatch(cleaned[1]):
        return VoiceCommand("confirm", {"code": cleaned[1]}, confidence=_CLEAR)
    if len(cleaned) == 1 and _CONFIRM_CODE_RE.fullmatch(cleaned[0]):
        return VoiceCommand("confirm", {"code": cleaned[0]}, confidence=_CLEAR)
    # Recursively parse an embedded action (confirm delete report.pdf).
    for i, token in enumerate(cleaned):
        intents = _INTENT_BY_WORD.get(token)
        if intents and intents[0] not in ("confirm", "cancel"):
            # find this token's position in rest_fold, then slice original base
            offset = rest_fold.index(token)
            absolute = rest_start + offset
            if absolute < len(base_tokens):
                sub_utterance = base[base_tokens[absolute][1]:].strip()
            else:
                sub_utterance = " ".join(cleaned[i:])
            sub = parse_voice_command(sub_utterance)
            slots: dict[str, Any] = {"action": sub.intent}
            slots.update(sub.slots)
            return VoiceCommand("confirm", slots, confidence=_CLEAR,
                                normalized=sub_utterance)
    target = _clean_target(rest_raw)
    if target:
        return VoiceCommand("confirm", {"target": target}, confidence=_CLEAR)
    return VoiceCommand(
        "confirm", {}, confidence=0.5,
        clarification="Confirm what? Include the action or confirmation code.",
    )


def _negated_command(tokens: list[str], base: str,
                     base_tokens: list[tuple[str, int, int]],
                     fold_tokens: list[tuple[str, int, int]],
                     start: int) -> VoiceCommand:
    filtered: list[tuple[int, str]] = []
    skip_next = False
    for offset, token in enumerate(tokens):
        if skip_next:
            skip_next = False
            continue
        if token in _DO_WORDS and offset + 1 < len(tokens) and tokens[offset + 1] in _NEGATIONS:
            skip_next = True
            continue
        if token in _NEGATIONS:
            continue
        filtered.append((start + offset, token))
    slots: dict[str, Any] = {"negated": True}
    for absolute, token in filtered:
        intents = _INTENT_BY_WORD.get(token)
        if intents:
            slots["action"] = intents[0]
            if absolute + 1 < len(base_tokens):
                raw_rest = base[base_tokens[absolute][1]:]
                rest_tokens = _tokenize(raw_rest)
                if rest_tokens:
                    target = _clean_target(raw_rest[rest_tokens[0][1]:])
                    if target:
                        slots["target"] = target
            break
    return VoiceCommand("cancel", slots, confidence=_CLEAR)


def _disjunction(tokens: list[str]) -> tuple[str, str] | None:
    for i, token in enumerate(tokens):
        if token != "or":
            continue
        left = None
        for j in range(i - 1, -1, -1):
            if tokens[j] not in _LEADING_FILLERS and tokens[j] not in _CONNECTORS:
                left = _INTENT_BY_WORD.get(tokens[j])
                if left:
                    break
                left = None
                break
        right = None
        for j in range(i + 1, len(tokens)):
            if tokens[j] not in _LEADING_FILLERS and tokens[j] not in _CONNECTORS:
                right = _INTENT_BY_WORD.get(tokens[j])
                break
        if left and right and left[0] != right[0]:
            return left[0], right[0]
    return None


def parse_voice_command(utterance: str) -> VoiceCommand:
    """Parse one utterance into a :class:`VoiceCommand`."""
    base, folded = _prepare(utterance)
    base_tokens = _tokenize(base)
    fold_tokens = _tokenize(folded)
    ftoks = [t[0] for t in fold_tokens]
    if not ftoks:
        return VoiceCommand(
            "unknown", {}, confidence=_UNKNOWN,
            clarification="Say a command.", normalized=folded,
        )

    # Strip leading wake/politeness fillers.
    start = 0
    while start < len(ftoks) and ftoks[start] in _LEADING_FILLERS:
        start += 1
    if start >= len(ftoks):
        return VoiceCommand(
            "unknown", {}, confidence=_UNKNOWN,
            clarification="Say a command.", normalized=folded,
        )
    tokens = ftoks[start:]

    # Negation / cancel words: "don't delete ...", "do not pay ...", "never ..."
    first = tokens[0]
    if first in _NEGATIONS or (first in _DO_WORDS and len(tokens) > 1 and tokens[1] in _NEGATIONS):
        return _negated_command(tokens, base, base_tokens, fold_tokens, start)

    # Explicit disjunction between two different intents is ambiguous.
    amb = _disjunction(tokens)
    if amb is not None:
        a, b = amb
        return VoiceCommand(
            a, {}, confidence=_AMBIGUOUS, alternatives=(a, b),
            clarification=f"Did you mean to {a} or {b}?",
            normalized=folded,
        )

    idx, intent, keyword_len = _parse_intent_keyword(tokens)
    if idx < 0:
        return VoiceCommand(
            "unknown", {}, confidence=_UNKNOWN,
            clarification=(
                "I did not understand that command. Try open, click, type, "
                "scroll, run, spend, delete, approve, cancel or confirm."
            ),
            normalized=folded,
        )

    absolute = start + idx
    rest_start = absolute + keyword_len
    rest_fold = ftoks[rest_start:]
    rest_raw = _raw_slice(base, base_tokens, fold_tokens, rest_start)
    preset: dict[str, Any] = {}

    if intent == "click":
        phrase = tokens[idx:idx + keyword_len]
        if phrase[:2] == ["double", "click"]:
            preset["count"] = 2
        elif phrase[:2] == ["right", "click"]:
            preset["button"] = "right"
        elif phrase[:2] == ["left", "click"]:
            preset["button"] = "left"
        count_match = re.search(
            r"\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
            r"(?:times|clicks?)\b",
            _fold(rest_raw),
        )
        if count_match:
            word = count_match.group(1)
            if word.isdigit():
                preset["count"] = int(word)
            else:
                parsed = _parse_number_at([word], 0)
                if parsed is not None:
                    preset["count"] = parsed[0]
            rest_raw = re.sub(
                r"\b(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
                r"(?:times|clicks?)\b",
                " ", rest_raw, flags=re.IGNORECASE,
            ).strip()

    if intent == "open":
        target = _clean_target(rest_raw)
        if not target:
            return VoiceCommand(intent, {}, confidence=_MISSING_SLOT,
                                clarification="Open what?", normalized=folded)
        return VoiceCommand(intent, {"target": target}, confidence=_CLEAR, normalized=folded)

    if intent == "click":
        target = _clean_target(rest_raw)
        slots = dict(preset)
        if target:
            slots["target"] = target
        if not target:
            return VoiceCommand(intent, slots, confidence=_MISSING_SLOT,
                                clarification="Click what?", normalized=folded)
        return VoiceCommand(intent, slots, confidence=_CLEAR, normalized=folded)

    if intent == "type":
        slots = _parse_type(rest_raw, rest_fold)
        if not slots.get("text"):
            return VoiceCommand(intent, slots, confidence=_MISSING_SLOT,
                                clarification="Type what?", normalized=folded)
        return VoiceCommand(intent, slots, confidence=_CLEAR, normalized=folded)

    if intent == "scroll":
        direction, slots = _parse_scroll(rest_fold)
        if not direction:
            return VoiceCommand(intent, slots, confidence=_MISSING_SLOT,
                                clarification="Scroll which direction?", normalized=folded)
        return VoiceCommand(intent, slots, confidence=_CLEAR, normalized=folded)

    if intent == "run":
        raw_clean = rest_raw.strip().strip("\"'")
        low = _fold(raw_clean)
        for prefix in ("the command ", "command "):
            if low.startswith(prefix):
                raw_clean = raw_clean[len(prefix):]
                break
        command = _clean_target(raw_clean)
        if command.endswith(" aus"):
            command = command[:-4].strip()
        if not command:
            return VoiceCommand(intent, {}, confidence=_MISSING_SLOT,
                                clarification="Run what?", normalized=folded)
        return VoiceCommand(intent, {"command": command}, confidence=_CLEAR, normalized=folded)

    if intent == "spend":
        amount, slots = _parse_spend(rest_fold)
        if amount is None:
            return VoiceCommand(intent, slots, confidence=_MISSING_SLOT,
                                clarification="How much?", normalized=folded)
        return VoiceCommand(intent, slots, confidence=_CLEAR, normalized=folded)

    if intent == "delete":
        target = _clean_target(rest_raw)
        if not target:
            return VoiceCommand(intent, {}, confidence=_MISSING_SLOT,
                                clarification="Delete what?", normalized=folded)
        return VoiceCommand(intent, {"target": target}, confidence=_CLEAR, normalized=folded)

    if intent == "approve":
        target = _clean_target(rest_raw)
        slots = {"target": target} if target else {}
        return VoiceCommand(intent, slots, confidence=_CLEAR, normalized=folded)

    if intent == "cancel":
        target = _clean_target(rest_raw)
        slots = {"target": target} if target else {}
        return VoiceCommand(intent, slots, confidence=_CLEAR, normalized=folded)

    if intent == "confirm":
        return _parse_confirm(rest_raw, rest_fold, base, base_tokens, fold_tokens, rest_start)

    return VoiceCommand(intent, preset, confidence=_CLEAR, normalized=folded)


def _format_amount(amount: Any) -> str:
    if isinstance(amount, float) and amount.is_integer():
        return str(int(amount))
    return str(amount)


def command_to_action(command: VoiceCommand) -> Action:
    """Map a parsed voice command onto the gate's :class:`Action` shape."""
    intent = command.intent
    slots = command.slots
    if intent == "open":
        return Action(kind="open", text=str(slots.get("target", "")), target="")
    if intent == "click":
        return Action(kind="click", text=str(slots.get("target", "")), target="")
    if intent == "type":
        return Action(kind="type", text=str(slots.get("text", "")),
                      target=str(slots.get("target", "")))
    if intent == "scroll":
        parts = [str(slots.get("direction", ""))]
        if "amount" in slots:
            parts.append(_format_amount(slots["amount"]))
        if "unit" in slots:
            parts.append(str(slots["unit"]))
        return Action(kind="scroll", text=" ".join(p for p in parts if p), target="")
    if intent == "run":
        return Action(kind="script", text=str(slots.get("command", "")), target="voice")
    if intent == "spend":
        amount = _format_amount(slots.get("amount", ""))
        currency = str(slots.get("currency", ""))
        target = str(slots.get("target", ""))
        text = f"pay {amount} {currency}".strip()
        if target:
            text = f"{text} to {target}"
        return Action(kind="api", text=text, target="voice")
    if intent == "delete":
        return Action(kind="script", text=f"delete {slots.get('target', '')}".strip(),
                      target="voice")
    if intent == "approve":
        return Action(kind="approve", text=str(slots.get("target", "")), target="voice")
    if intent == "cancel":
        return Action(kind="say", text="cancel", target="voice")
    if intent == "confirm":
        return Action(kind="say", text="confirm", target="voice")
    return Action(kind="say", text="", target="voice")
