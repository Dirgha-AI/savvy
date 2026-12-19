"""Safety gate: hard rules first, then risk class, then confirmation.

Dangerous shell text is blocked outright, destructive/send/spend actions always require
human confirmation, everything else is classified read/write/spend so a
decider (rules now, trained tiny decider later) can score it. The gate runs
below the model: the model proposes, the gate disposes.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum


class Risk(Enum):
    READ = "read"
    WRITE = "write"
    SPEND = "spend"
    DESTRUCTIVE = "destructive"


class GateDecision(Enum):
    ALLOW = "allow"
    CONFIRM = "confirm"
    BLOCK = "block"


@dataclass(frozen=True)
class Action:
    kind: str  # click | type | key | script | api | scroll
    text: str = ""
    target: str = ""


_HARD_BLOCK = [
    re.compile(p) for p in (
        r"\bsudo\b", r"\bmkfs(?:\.\w+)?\b", r"\bdd\s+if=", r"\bshutdown\b", r"\breboot\b",
        r"\bpoweroff\b", r"\bchmod\s+777\b", r">\s*/dev/(?:sd|nvme|hd|vd|mmcblk)",
        r"\bformat\s+[a-z]:",
    )
]
_CONFIRM_WORDS = (
    "delete", "remove permanently", "send message", "send email", "pay", "purchase",
    "buy", "transfer", "wire", "quit app", "force quit", "empty trash",
    "force push", "drop table", "truncate table",
)
_CONFIRM_PATTERNS = [
    re.compile(p) for p in (
        r"\bsend\b",
        r"\bgit\s+push\b[^\n]*(?:--force(?:-with-lease)?|\s-f\b)",
        # Social / publishing / messaging surfaces: draft freely, confirm before it goes out.
        r"\b(post|publish|tweet|reply|comment|upload|dm|invite)\b",
    )
]
_SPEND_WORDS = ("pay", "purchase", "buy", "transfer", "wire", "charge", "checkout")

# Shell segments split on separators and command substitution; the first token of any
# segment is checked against destructive commands regardless of flag order or spelling.
_SHELL_SPLIT = re.compile(r"&&|\|\||[;&|\n`]")
_DESTRUCTIVE_COMMANDS = frozenset({
    "rm", "del", "erase", "rmdir", "rd", "remove-item", "diskpart", "shred", "wipe",
    "shutdown", "reboot", "poweroff",
})


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower()).strip()


def _first_command(segment: str) -> tuple[str, list[str]]:
    parts = segment.strip().split()
    if not parts:
        return "", []
    token = parts[0].strip("'\"(){}").lower()
    base = re.split(r"[/\\]", token)[-1]
    if base.endswith(".exe"):
        base = base[:-4]
    return base, parts[1:]


def destructive_shell_reason(text: str) -> str | None:
    """Hard rule for destructive shell text, tolerant of flag order and separators."""
    low = _normalise(text).replace("$(", "; ")
    for segment in _SHELL_SPLIT.split(low):
        cmd, args = _first_command(segment)
        if not cmd:
            continue
        if cmd in _DESTRUCTIVE_COMMANDS:
            return f"hard rule: destructive shell command ({cmd})"
        if cmd == "mkfs" or cmd.startswith("mkfs."):
            return f"hard rule: destructive shell command ({cmd})"
        if cmd == "format" and any(re.fullmatch(r"'?[a-z]:'?", a) for a in args):
            return "hard rule: destructive shell command (format <drive>)"
        if cmd == "dd" and any(a.startswith("if=") for a in args):
            return "hard rule: destructive shell command (dd if=)"
    return None


_CREDENTIAL_RE = re.compile(
    r"\b(password|passcode|passphrase|otp|one[- ]time (code|password|pin)|2fa code|"
    r"verification code|security code|backup code|cvv|cvc|card number|pin code|"
    r"seed phrase|recovery (phrase|seed)|private key|api key|access key|secret key|"
    r"session cookie)\b", re.IGNORECASE)


def is_credential_text(text: str) -> bool:
    """True if text looks like a credential that must never be typed by an agent.

    Secret placeholders (``{{secret:name}}``) are handles, not credentials: the
    vault resolves them only at the actuator boundary under a scope. Literal
    credential words outside a placeholder still block.
    """
    if not text:
        return False
    from .vault import strip_placeholders

    return bool(_CREDENTIAL_RE.search(strip_placeholders(text)))


class ActuationMode(str, Enum):
    """Each mode allowlists a different set of verbs."""

    DRY_RUN = "dry-run"      # default: plan and log, execute nothing
    GUIDE = "guide"          # point/say/done only, never acts
    BACKGROUND = "background"  # element-table actions only; pointer never moves
    DRIVE = "drive"          # real devices; requires live mode + confirmation upstream


_GUIDE_KINDS = {"point", "say", "done", "wait"}


def mode_allows(mode: ActuationMode, action: Action) -> bool:
    if mode is ActuationMode.DRY_RUN:
        return True  # allowed to be planned/simulated; execution is the caller's mode check
    if mode is ActuationMode.GUIDE:
        return action.kind in _GUIDE_KINDS
    if mode is ActuationMode.BACKGROUND:
        return action.target == "element" or action.kind in _GUIDE_KINDS
    return True  # DRIVE: credential/hard-rule/confirms still apply via classify()


def classify(action: Action) -> tuple[Risk, GateDecision, str]:
    low = _normalise(action.text)
    for pat in _HARD_BLOCK:
        if pat.search(low):
            return Risk.DESTRUCTIVE, GateDecision.BLOCK, f"hard rule: {pat.pattern}"
    shell_reason = destructive_shell_reason(action.text)
    if shell_reason is not None:
        return Risk.DESTRUCTIVE, GateDecision.BLOCK, shell_reason
    if action.kind == "type" and is_credential_text(action.text):
        return Risk.DESTRUCTIVE, GateDecision.BLOCK, "credential text is never typed by an agent"
    if any(w in low for w in _CONFIRM_WORDS) or any(p.search(low) for p in _CONFIRM_PATTERNS):
        risk = Risk.SPEND if any(w in low for w in _SPEND_WORDS) else Risk.DESTRUCTIVE
        return risk, GateDecision.CONFIRM, "destructive/send/spend surface: human confirmation required"
    if action.kind in ("type", "key", "script", "api") and low:
        return Risk.WRITE, GateDecision.ALLOW, "state-changing input"
    if action.kind == "click":
        return Risk.WRITE, GateDecision.ALLOW, "click may change state; verifier must re-observe"
    return Risk.READ, GateDecision.ALLOW, "non-mutating observation"
