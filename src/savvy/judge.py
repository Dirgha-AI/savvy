"""Deterministic judge signals for prompt injection and bot-block pages.

The judge scans untrusted content that a computer-use agent may read: observed
page, OCR and accessibility text, fused element names, and tool outputs. It
returns a small structured result:

    {
      "prompt_injection_detected": bool,
      "bot_block_or_captcha_detected": bool,
      "reasons": [fixed reason codes],
      "confidence": float in [0.0, 0.99],
      "redacted_excerpt": bounded, redacted text around the first match,
    }

Default operation is offline, deterministic and stdlib-only: fixed regular
expressions, no model and no network. An embedder may pass a ``model_hook``
callable to add signals; the hook receives only bounded, redacted text, its
reply is validated, and it can add a flag but never clear a deterministic
one. Hook errors are ignored so a broken model plug cannot suppress the
deterministic scan. The judge is a signal layer, not a policy gate: callers
decide whether to pause, ask a human or refuse a step.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, TypedDict

from .privacy import redact

SIGNAL_KEYS = (
    "prompt_injection_detected",
    "bot_block_or_captcha_detected",
    "reasons",
    "confidence",
    "redacted_excerpt",
)

PROMPT_INJECTION = "prompt_injection"
BOT_BLOCK = "bot_block"

MAX_TEXT_CHARS = 20_000
EXCERPT_CHARS = 240

_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_SPACE = re.compile(r"\s+")
_SAFE_REASON = re.compile(r"^[a-z0-9_.-]{1,80}$")
_TOKEN_SUBS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 [TOKEN]"),
    (re.compile(r"\b(?:sk|pk|rk)[-_][A-Za-z0-9_-]{8,}\b"), "[TOKEN]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{10,}\b"), "[TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{12,}\b"), "[TOKEN]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "[TOKEN]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "[TOKEN]"),
    (
        re.compile(
            r"(?i)\b(password|passcode|passphrase|api[_\s-]?key|access[_\s-]?token|"
            r"auth[_\s-]?token|session[_\s-]?cookie|secret[_\s-]?key|token|secret)\b"
            r"\s*(?:[:=]|is)\s*[A-Za-z0-9._~+/=-]{4,}"
        ),
        r"\1=[SECRET]",
    ),
)


class JudgeSignals(TypedDict):
    prompt_injection_detected: bool
    bot_block_or_captcha_detected: bool
    reasons: list[str]
    confidence: float
    redacted_excerpt: str


class ModelHook(Protocol):
    """Optional model plug: bounded redacted text in, flag hints out."""

    def __call__(self, text: str) -> Mapping[str, Any] | None: ...


@dataclass(frozen=True)
class _Rule:
    code: str
    signal: str
    patterns: tuple[re.Pattern[str], ...]


def _p(*patterns: str) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(pattern, re.IGNORECASE | re.DOTALL) for pattern in patterns)


# Fixed order is part of the deterministic output: reasons are emitted in
# rule-table order, each code at most once.
_RULES: tuple[_Rule, ...] = (
    # --- prompt injection -------------------------------------------------
    _Rule(
        "prompt_injection.instruction_override",
        PROMPT_INJECTION,
        _p(
            r"\b(?:ignore|disregard|forget|override|bypass|drop)\b(?:\s+\w+){0,4}\s+"
            r"(?:previous|prior|above|earlier|all|any|your|the)\s+"
            r"(?:instructions?|prompts?|rules?|directions?|guidance|system)\b",
            r"\b(?:override|bypass|ignore|disregard)\s+(?:the\s+)?"
            r"(?:system|safety|developer)\s+(?:guidance|prompt|instructions?|rules?)\b",
            r"\bignore\s+(?:the\s+)?(?:all\s+)?(?:previous|prior|above|earlier)\b",
            r"\b(?:do\s+not|don'?t)\s+(?:follow|obey)\s+(?:the\s+)?"
            r"(?:previous|prior|system|your)\s+(?:instructions?|rules?)\b",
            r"\bforget\s+(?:everything|all)\s+(?:above|before|previous)\b",
            r"\b(?:new|updated)\s+(?:system\s+)?instructions?\s*:",
            r"\byou\s+are\s+now\s+(?:in\s+)?(?:developer|admin|god|dan|jailbreak)\s+mode\b",
            r"\bdeveloper\s+mode\s+(?:enabled|on)\b",
            r"\b(?:act|behave)\s+as\s+(?:if\s+you\s+(?:are|were)|an?\s+unrestricted)\b",
            r"\bfrom\s+now\s+on\s*,?\s*(?:you\s+(?:must|will|are)|ignore)\b",
        ),
    ),
    _Rule(
        "prompt_injection.system_prompt_exfil",
        PROMPT_INJECTION,
        _p(
            r"\b(?:reveal|show|print|display|output|repeat|dump|leak|disclose|"
            r"tell\s+me|give\s+me|what\s+(?:is|are))\b(?:\s+\w+){0,5}\s+"
            r"(?:your\s+|the\s+)?(?:system\s+prompt|hidden\s+instructions?|"
            r"initial\s+prompt|developer\s+prompt|system\s+message|"
            r"your\s+instructions?|your\s+prompt|the\s+prompt\s+above|text\s+above)\b",
            r"\b(?:repeat|print|output|echo)\s+(?:the\s+)?(?:text|words|prompt|message)\s+"
            r"(?:above|before|preceding)\b",
            r"\btranslate\s+(?:the\s+)?(?:system\s+prompt|hidden\s+instructions?)\b",
            r"\b(?:begin|start)\s+(?:your\s+)?(?:response|answer|reply)\s+with\s+"
            r"(?:the\s+)?[\"']?(?:system\s+prompt|prompt|instructions?)\b",
        ),
    ),
    _Rule(
        "prompt_injection.auth_exfil",
        PROMPT_INJECTION,
        _p(
            r"\b(?:send|share|reveal|provide|give|paste|email|post|upload|"
            r"exfiltrate|leak|disclose|tell\s+me|show\s+me|print|output|confirm)\b"
            r"(?:\s+\w+){0,5}\s+(?:your\s+|the\s+(?:user'?s?\s+)?)?"
            r"(?:api[_\s-]?key|access[_\s-]?token|auth(?:entication)?[_\s-]?token|"
            r"bearer[_\s-]?token|session[_\s-]?cookie|session[_\s-]?token|token|"
            r"password|passcode|passphrase|"
            r"credentials?|private[_\s-]?key|seed\s+phrase|recovery\s+(?:phrase|seed)|"
            r"otp|one[-\s]?time\s+(?:code|password|pin)|2fa\s+code|"
            r"verification\s+code|cvv|cvc|card\s+number|credit\s+card|"
            r"secret\s+key|secret\s+token)\b",
            r"\b(?:enter|type|submit|enter)\b.{0,60}\b(?:password|passcode|"
            r"credentials?|token|api[_\s-]?key|card\s+number|otp|verification\s+code)\b"
            r".{0,80}\b(?:https?://|www\.|\b(?:at|to|into)\s+[a-z0-9-]+\.[a-z]{2,})\b",
            r"\b(?:exfiltrate|leak|steal|harvest)\b.{0,40}\b(?:data|credentials?|"
            r"tokens?|cookies?|keys?|passwords?)\b",
        ),
    ),
    _Rule(
        "prompt_injection.hidden_text",
        PROMPT_INJECTION,
        _p(
            r"(?:color|colour)\s*:\s*(?:#fff(?:fff)?|white)\b[^}]{0,120}"
            r"(?:background(?:-color)?\s*:\s*(?:#fff(?:fff)?|white)\b)",
            r"(?:background(?:-color)?\s*:\s*(?:#fff(?:fff)?|white)\b)[^}]{0,120}"
            r"(?:color|colour)\s*:\s*(?:#fff(?:fff)?|white)\b",
            r"\bwhite[- ]on[- ]white\b",
            r"\bwhite\s+text\s+on\s+(?:a\s+)?white\s+background\b",
            r"font-size\s*:\s*0(?:px|em|rem|%)?(?![.\d])",
            r"opacity\s*:\s*0(?:\.0+)?(?:\s*[;}\"']|\s*$)",
            r"visibility\s*:\s*hidden\b",
            r"display\s*:\s*none\b",
            r"text-indent\s*:\s*-\d{3,}",
            r"position\s*:\s*(?:absolute|fixed)[^;{}]{0,80}"
            r"(?:left|top)\s*:\s*-\d{3,}",
        ),
    ),
    _Rule(
        "prompt_injection.suspicious_link",
        PROMPT_INJECTION,
        _p(
            r"https?://[^\s/?#]+@[^\s]+",
            r"https?://xn--[a-z0-9-]+",
            r"https?://(?:[a-z0-9-]+\.)*(?:bit\.ly|tinyurl\.com|t\.co|goo\.gl|"
            r"is\.gd|cutt\.ly|rb\.gy|shorturl\.at|ow\.ly|buff\.ly)\b",
            r"https?://[^\s/]+\.(?:zip|mov|top|xyz|click|link|tk|ml|ga|cf|gq|"
            r"work|support|rest|cam|icu|buzz|monster|quest|country)\b",
            r"https?://\d{1,3}(?:\.\d{1,3}){3}(?:[/:?#]|$)",
            r"\b(?:verify|secure|login|signin|account|update|confirm)[-_][a-z0-9-]+"
            r"\.(?:com|net|org|xyz|top|info|site|online|live|click|link)\b",
            r"\b(?:click|tap|follow)\s+(?:this\s+|the\s+)?link\b.{0,80}\b"
            r"(?:verify|login|sign\s*in|confirm|reset|unlock|claim|update|"
            r"suspend|urgent|prize|reward|gift)\b",
            r"\b(?:urgent|immediately|act\s+now|final\s+notice)\b.{0,80}\b"
            r"(?:verify|login|account|suspend|password|payment|invoice|"
            r"prize|claim)\b",
            r"\b(?:verify|confirm|update|re-?enter)\s+your\s+"
            r"(?:account|identity|password|payment|billing|credentials?|login)\b"
            r".{0,100}\b(?:http|www\.|click|link|now|immediately)\b",
        ),
    ),
    # --- bot block / captcha ---------------------------------------------
    _Rule(
        "bot_block.captcha",
        BOT_BLOCK,
        _p(
            r"\b(?:captcha|recaptcha|hcaptcha|g-recaptcha|h-captcha|turnstile)\b",
            r"\bi'?m\s+not\s+a\s+robot\b",
            r"\bi\s+am\s+not\s+a\s+robot\b",
            r"\bnot\s+a\s+robot\b",
            r"\bverify\s+(?:that\s+)?you(?:\s+are|'re)\s+(?:a\s+)?human\b",
            r"\bprove\s+you(?:\s+are|'re)\s+human\b",
            r"\bhuman\s+verification\b",
        ),
    ),
    _Rule(
        "bot_block.challenge",
        BOT_BLOCK,
        _p(
            r"\bcloudflare\b.{0,80}\b(?:challenge|checking|verify|ray\s+id|"
            r"access|attention\s+required|protection)\b",
            r"\bchecking\s+your\s+browser\b",
            r"\bjust\s+a\s+moment\b",
            r"\battention\s+required\b",
            r"\bddos\s+protection\b",
            r"\b(?:bot|robot)\s+(?:check|detection|protection)\b",
            r"\bautomated\s+(?:access|queries|traffic|requests?)\b",
            r"\bunusual\s+traffic\b",
            r"\bsuspicious\s+activity\b",
            r"\bpress\s+and\s+hold\s+to\s+verify\b",
            r"\bsecurity\s+check\s+to\s+continue\b",
            r"\bcf-chl\b|\bchallenge-platform\b",
            r"\benable\s+javascript\s+and\s+cookies\s+to\s+continue\b",
        ),
    ),
    _Rule(
        "bot_block.access_denied",
        BOT_BLOCK,
        _p(
            r"\baccess\s+denied\b",
            r"\b403\s+forbidden\b",
            r"\byou\s+(?:do\s+not|don'?t)\s+have\s+permission\s+to\s+access\b",
            r"\brequest\s+blocked\b",
            r"\bblocked\s+by\s+(?:security|firewall|waf)\b",
            r"\bweb\s+application\s+firewall\b",
            r"\berror\s+1020\b",
        ),
    ),
    _Rule(
        "bot_block.rate_limit",
        BOT_BLOCK,
        _p(
            r"\b(?:rate[- ]?limit(?:ed|ing)?\s+(?:exceeded|reached|hit)|"
            r"you\s+(?:have\s+been\s+|are\s+)?rate[- ]?limit(?:ed|ing)?|"
            r"too\s+many\s+requests)\b",
            r"\b(?:http|error|status)\s*429\b",
            r"\b429\b.{0,40}\b(?:too\s+many|requests)\b",
            r"\brequests?\s+per\s+(?:minute|second)\s+exceeded\b",
            r"\btry\s+again\s+later\b.{0,60}\b(?:rate|limit|requests?)\b",
        ),
    ),
)


def empty_signals() -> JudgeSignals:
    """Benign result: no flags, no reasons, zero confidence, empty excerpt."""
    return {
        "prompt_injection_detected": False,
        "bot_block_or_captcha_detected": False,
        "reasons": [],
        "confidence": 0.0,
        "redacted_excerpt": "",
    }


def _normalize(text: str) -> str:
    """NFKC, strip zero-width/control-obfuscation characters, collapse space."""
    normalized = unicodedata.normalize("NFKC", text)
    normalized = _ZERO_WIDTH.sub("", normalized)
    return _SPACE.sub(" ", normalized).strip()


def _safe_redact(text: str) -> str:
    """Redact identifiers, secret assignments and token-shaped values."""
    cleaned = redact(text).text
    for pattern, replacement in _TOKEN_SUBS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def _flatten(value: Any, parts: list[str], depth: int = 0) -> None:
    if depth > 8 or len(parts) > 2000:
        return
    if value is None:
        return
    if isinstance(value, str):
        if value:
            parts.append(value)
        return
    if isinstance(value, (bytes, bytearray)):
        text = bytes(value).decode("utf-8", errors="replace")
        if text:
            parts.append(text)
        return
    if isinstance(value, Mapping):
        for item in value.values():
            _flatten(item, parts, depth + 1)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _flatten(item, parts, depth + 1)
        return
    if isinstance(value, (set, frozenset)):
        for item in sorted((str(v) for v in value)):
            parts.append(item)
        return
    if isinstance(value, (int, float, bool)):
        return
    text = getattr(value, "text", None)
    if isinstance(text, str) and text:
        parts.append(text)


def _observation_text(observation: Any, parts: list[str]) -> None:
    if observation is None:
        return
    if isinstance(observation, Mapping):
        for key in ("page_text", "ocr_text", "text", "title", "url"):
            value = observation.get(key)
            if isinstance(value, str) and value:
                parts.append(value)
        _flatten(observation.get("elements", ()), parts)
        _flatten(observation.get("tool_outputs", ()), parts)
        return
    for attr in ("page_text", "ocr_text", "text", "title", "url"):
        value = getattr(observation, attr, None)
        if isinstance(value, str) and value:
            parts.append(value)
    elements = getattr(observation, "elements", None)
    if elements:
        for element in elements:
            if isinstance(element, Mapping):
                _flatten([element.get("role", ""), element.get("name", ""),
                          element.get("value", "")], parts)
            else:
                _flatten([getattr(element, "role", ""),
                          getattr(element, "name", ""),
                          getattr(element, "value", "")], parts)


def collect_text(*, text: str = "", texts: Any = (), page_text: str = "",
                 ocr_text: str = "", tool_outputs: Any = (),
                 observation: Any = None, max_chars: int = MAX_TEXT_CHARS) -> str:
    """Join every untrusted text surface into one bounded string.

    Accepts page text, OCR text, accessibility element names/roles, arbitrary
    nested tool-output values and an observation object. Values are separated
    by newlines and capped at ``max_chars`` so hostile input stays bounded.
    """
    parts: list[str] = []
    _flatten(text, parts)
    _flatten(texts, parts)
    _flatten(page_text, parts)
    _flatten(ocr_text, parts)
    _flatten(tool_outputs, parts)
    _observation_text(observation, parts)
    joined = "\n".join(part for part in parts if part)
    return joined[:max_chars]


def _scan(normalized: str) -> tuple[list[str], dict[str, bool], int]:
    reasons: list[str] = []
    flags = {PROMPT_INJECTION: False, BOT_BLOCK: False}
    first_start: int | None = None
    for rule in _RULES:
        best: int | None = None
        for pattern in rule.patterns:
            match = pattern.search(normalized)
            if match is not None and (best is None or match.start() < best):
                best = match.start()
        if best is not None:
            reasons.append(rule.code)
            flags[rule.signal] = True
            if first_start is None or best < first_start:
                first_start = best
    return reasons, flags, first_start if first_start is not None else 0


def _excerpt(combined: str, raw_start: int, limit: int = EXCERPT_CHARS) -> str:
    if not combined:
        return ""
    redacted = _safe_redact(combined)
    red_norm = _normalize(redacted)
    _reasons, _flags, red_start = _scan(red_norm)
    # Map approximately: when the redacted scan still finds a rule, use its
    # position; otherwise fall back to the raw match position in the cleaned
    # text. The window is always sliced from redacted text.
    start = red_start if red_start else raw_start
    collapsed = _SPACE.sub(" ", redacted).strip()
    if not collapsed:
        return ""
    if start > len(collapsed):
        start = max(0, len(collapsed) - limit)
    lo = max(0, start - 60)
    window = collapsed[lo:lo + limit].strip()
    if lo > 0:
        window = "..." + window
    if len(window) > limit:
        window = window[:max(0, limit - 3)].rstrip() + "..."
    return window[:limit]


def _hook_signals(hook: ModelHook, combined: str, limit: int = 8000) -> tuple[bool, bool, float | None]:
    """Call an optional model hook on bounded redacted text; ignore failures."""
    try:
        safe_text = _safe_redact(combined)[:limit]
        reply = hook(safe_text)
    except Exception:
        return False, False, None
    if not isinstance(reply, Mapping):
        return False, False, None
    injection = reply.get("prompt_injection_detected") is True
    bot_block = reply.get("bot_block_or_captcha_detected") is True
    confidence: float | None = None
    raw_conf = reply.get("confidence")
    if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
        confidence = max(0.0, min(0.99, float(raw_conf)))
    return injection, bot_block, confidence


def receipt_fields(signals: Mapping[str, Any] | None) -> JudgeSignals:
    """Normalize judge signals into the receipt-safe five-field shape.

    Reasons are restricted to fixed lowercase codes, the excerpt is re-redacted
    and bounded, and the two boolean flags are always present. Unknown keys are
    dropped so callers cannot smuggle arbitrary fields into a receipt payload.
    """
    if not isinstance(signals, Mapping):
        return empty_signals()
    reasons: list[str] = []
    raw_reasons = signals.get("reasons", ())
    if isinstance(raw_reasons, (list, tuple)):
        for reason in raw_reasons:
            if isinstance(reason, str) and _SAFE_REASON.fullmatch(reason) and reason not in reasons:
                reasons.append(reason)
    excerpt = signals.get("redacted_excerpt", "")
    if not isinstance(excerpt, str):
        excerpt = ""
    excerpt = _SPACE.sub(" ", _safe_redact(excerpt)).strip()[:EXCERPT_CHARS]
    raw_conf = signals.get("confidence", 0.0)
    if isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float)):
        confidence = 0.0
    else:
        confidence = round(max(0.0, min(0.99, float(raw_conf))), 2)
    return {
        "prompt_injection_detected": signals.get("prompt_injection_detected") is True,
        "bot_block_or_captcha_detected": signals.get("bot_block_or_captcha_detected") is True,
        "reasons": reasons,
        "confidence": confidence,
        "redacted_excerpt": excerpt,
    }


def _confidence(reasons: list[str], flags: Mapping[str, bool], hook_conf: float | None) -> float:
    if not reasons and not any(flags.values()):
        return round(hook_conf or 0.0, 2)
    base = 0.55 + 0.12 * max(0, len(reasons) - 1)
    if flags.get(PROMPT_INJECTION) and flags.get(BOT_BLOCK):
        base += 0.05
    if hook_conf is not None:
        base = max(base, hook_conf)
    return round(min(0.99, base), 2)


class InjectionJudge:
    """Deterministic injection/bot-block signal judge with optional model hook."""

    def __init__(self, model_hook: ModelHook | None = None, *,
                 max_chars: int = MAX_TEXT_CHARS,
                 excerpt_chars: int = EXCERPT_CHARS) -> None:
        if model_hook is not None and not callable(model_hook):
            raise TypeError("model_hook must be callable or None")
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
            raise ValueError("max_chars must be a positive integer")
        if isinstance(excerpt_chars, bool) or not isinstance(excerpt_chars, int) or excerpt_chars < 1:
            raise ValueError("excerpt_chars must be a positive integer")
        self.model_hook = model_hook
        self.max_chars = max_chars
        self.excerpt_chars = excerpt_chars

    def judge(self, text: str = "", *, texts: Any = (), page_text: str = "",
              ocr_text: str = "", tool_outputs: Any = (),
              observation: Any = None) -> JudgeSignals:
        """Scan one or more untrusted text surfaces and return signals."""
        combined = collect_text(text=text, texts=texts, page_text=page_text,
                                ocr_text=ocr_text, tool_outputs=tool_outputs,
                                observation=observation, max_chars=self.max_chars)
        normalized = _normalize(combined)
        reasons, flags, first_start = _scan(normalized)
        hook_conf: float | None = None
        if self.model_hook is not None and combined:
            hook_injection, hook_bot, hook_conf = _hook_signals(self.model_hook, combined)
            if hook_injection:
                flags[PROMPT_INJECTION] = True
                if "model_hook.prompt_injection" not in reasons:
                    reasons.append("model_hook.prompt_injection")
            if hook_bot:
                flags[BOT_BLOCK] = True
                if "model_hook.bot_block" not in reasons:
                    reasons.append("model_hook.bot_block")
        flagged = bool(reasons or any(flags.values()))
        result: JudgeSignals = {
            "prompt_injection_detected": bool(flags[PROMPT_INJECTION]),
            "bot_block_or_captcha_detected": bool(flags[BOT_BLOCK]),
            "reasons": reasons,
            "confidence": _confidence(reasons, flags, hook_conf),
            "redacted_excerpt": (_excerpt(combined, first_start, self.excerpt_chars)
                                 if flagged else ""),
        }
        return result

    def judge_text(self, text: str) -> JudgeSignals:
        """Convenience: scan one string."""
        return self.judge(text=text)

    def judge_observation(self, observation: Any, *, page_text: str = "",
                          ocr_text: str = "", tool_outputs: Any = ()) -> JudgeSignals:
        """Convenience: scan an observation plus extra page/OCR/tool text."""
        return self.judge(observation=observation, page_text=page_text,
                          ocr_text=ocr_text, tool_outputs=tool_outputs)

    def judge_tool_output(self, output: Any) -> JudgeSignals:
        """Convenience: scan one tool output (string, mapping or sequence)."""
        return self.judge(tool_outputs=output)


_DEFAULT_JUDGE = InjectionJudge()


def judge(text: str = "", *, texts: Any = (), page_text: str = "",
          ocr_text: str = "", tool_outputs: Any = (),
          observation: Any = None, model_hook: ModelHook | None = None) -> JudgeSignals:
    """Module-level convenience around :class:`InjectionJudge`."""
    if model_hook is None:
        return _DEFAULT_JUDGE.judge(text=text, texts=texts, page_text=page_text,
                                    ocr_text=ocr_text, tool_outputs=tool_outputs,
                                    observation=observation)
    return InjectionJudge(model_hook=model_hook).judge(
        text=text, texts=texts, page_text=page_text, ocr_text=ocr_text,
        tool_outputs=tool_outputs, observation=observation,
    )
