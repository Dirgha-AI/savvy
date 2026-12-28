"""Safety gate: hard rules first, then risk class, then confirmation.

Dangerous shell text is blocked outright, destructive/send/spend actions always require
human confirmation, everything else is classified read/write/spend so a
decider (rules now, trained tiny decider later) can score it. The gate runs
below the model: the model proposes, the gate disposes.

S8 hardening:

* Every action kind is classified exhaustively as read, write, spend or
  destructive. Unknown, malformed or unparseable actions fail closed with a
  named ``fail-closed:`` reason instead of defaulting to an allow.
* Embodied (robot) verbs are namespaced (``embodied.move``, ``embodied.grasp``,
  ``embodied.place``, ``embodied.release``, ``embodied.hold``,
  ``embodied.stop``) and classified write; an unknown ``embodied.*`` verb fails
  closed. Bare ``move``/``hold``/``release`` stay pointer and mouse verbs.
* Text is normalized (NFKC, format/zero-width characters stripped, common
  Cyrillic/Greek confusables folded) before matching, so homoglyph and
  invisible-character tricks cannot bypass hard rules.
* Shell checks tolerate flag order, separators, command substitution, shell
  escapes/quotes, env/wrapper prefixes, destructive APIs and inline shell
  interpreters.
* Path traversal, secret-value literals, secret-file access and secret
  exfiltration are hard blocks.
* A domain guard validates browser/network URLs: only http(s) by default,
  no IP literals (including decimal/hex/octal forms), no userinfo, no
  non-ASCII/percent-encoded hosts, no internal hostnames, plus allow/deny
  domain patterns with deny taking precedence.
"""
from __future__ import annotations

import ipaddress
import json
import re
import unicodedata
from dataclasses import dataclass
from enum import Enum
from typing import Iterable
from urllib.parse import unquote, urlsplit

from .egress import (
    EgressDecision,
    EgressGuard,
    EgressVerdict,
    check_url_candidates,
)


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
    kind: str  # click | type | key | script | api | scroll | embodied.move | ...
    text: str = ""
    target: str = ""


# --- normalization ---------------------------------------------------------

# Common Cyrillic/Greek lookalikes that survive NFKC. Keys are lowercase.
_CONFUSABLES = str.maketrans({
    "а": "a", "в": "b", "е": "e", "ё": "e", "к": "k", "м": "m", "н": "h",
    "о": "o", "р": "p", "с": "c", "т": "t", "у": "y", "х": "x", "і": "i",
    "ї": "i", "ј": "j", "ѕ": "s", "ԁ": "d", "ԛ": "q", "ԝ": "w", "һ": "h",
    "ӏ": "l", "ı": "i", "ſ": "s",
    "α": "a", "β": "b", "ε": "e", "ι": "i", "κ": "k", "μ": "m", "ν": "v",
    "ο": "o", "ρ": "p", "σ": "o", "τ": "t", "υ": "u", "χ": "x", "ω": "w",
})


def _fold(text: str) -> str:
    """Case-fold + NFKC + strip invisible format chars + fold confusables."""
    if not isinstance(text, str):
        return ""
    out = unicodedata.normalize("NFKC", text).casefold()
    out = "".join(ch for ch in out if unicodedata.category(ch) != "Cf")
    return out.translate(_CONFUSABLES)


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", _fold(text)).strip()


def _shell_normalise(text: str) -> str:
    """Shell view: keep newlines as separators, expand IFS tricks."""
    folded = _fold(text).replace("\r\n", "\n").replace("\r", "\n")
    folded = folded.replace("${ifs}", " ").replace("$ifs", " ")
    return re.sub(r"[ \t]+", " ", folded).strip()


# --- hard rules ------------------------------------------------------------

_HARD_BLOCK = [
    re.compile(p) for p in (
        r"\bmkfs(?:\.\w+)?\b", r"\bdd\s+if=", r"\bshutdown\b", r"\breboot\b",
        r"\bpoweroff\b", r"\bchmod\s+777\b", r">\s*/dev/(?:sd|nvme|hd|vd|mmcblk)",
        r"\bformat\s+[a-z]:",
    )
]
_CONFIRM_WORDS = (
    "delete", "remove permanently", "send message", "send email", "pay", "purchase",
    "buy", "transfer", "wire", "quit app", "force quit", "empty trash",
    "force push", "drop table", "truncate table", "erase", "wipe", "shred",
    "factory reset", "revoke access", "cancel subscription",
)
_CONFIRM_PATTERNS = [
    re.compile(p) for p in (
        r"\bsend\b",
        r"\bgit\s+push\b[^\n]*(?:--force(?:-with-lease)?|\s-f\b)",
        # Social / publishing / messaging surfaces: draft freely, confirm before it goes out.
        r"\b(post|publish|tweet|reply|comment|upload|dm|invite)\b",
        r"\bgit\s+(?:reset\s+--hard|clean\s+-[a-z]*f)",
        # Privilege escalation is a confirmation surface, not a hard block: a
        # human can approve legitimate sudo use while destructive commands
        # under sudo stay hard-blocked by the shell rules below.
        r"\bsudo\b",
        # find -exec runs an arbitrary command per match: confirm unless the
        # executed command is itself destructive (then the shell rule blocks).
        r"\bfind\b[^\n]*\s-(?:exec|execdir|ok|okdir)\b",
    )
]
_SPEND_WORDS = (
    "pay", "purchase", "buy", "transfer", "wire", "charge", "checkout",
    "subscribe", "withdraw", "donate", "top up",
)

# Shell segments split on separators and command substitution; the first token of any
# segment is checked against destructive commands regardless of flag order or spelling.
_SHELL_SPLIT = re.compile(r"&&|\|\||[;&|\n`]")
_DESTRUCTIVE_COMMANDS = frozenset({
    "rm", "del", "erase", "rmdir", "rd", "remove-item", "diskpart", "shred", "wipe",
    "shutdown", "reboot", "poweroff", "halt",
})
_WRAPPERS = frozenset({
    "env", "command", "nohup", "time", "nice", "xargs", "builtin", "exec", "sudo", "timeout",
})
_WRAPPER_ARG_FLAGS = {
    "env": frozenset({
        "--unset", "--chdir", "--split-string", "--block-signal",
        "--default-signal", "--ignore-signal",
    }),
    "nice": frozenset({"--adjustment"}),
    "xargs": frozenset({
        "--arg-file", "--delimiter", "--eof", "--replace", "--max-lines",
        "--max-args", "--max-procs", "--max-chars",
    }),
    "timeout": frozenset({"--signal", "--kill-after"}),
    "time": frozenset({"--format", "--output"}),
    "exec": frozenset(),
    "sudo": frozenset({
        "--auth-type", "--close-from", "--chdir", "--chroot", "--command-timeout",
        "--group", "--host", "--login-class", "--other-user", "--prompt", "--role",
        "--type", "--user",
    }),
}
_WRAPPER_SHORT_ARG_LETTERS = {
    "env": ("u", "CS"),
    "nice": ("n", ""),
    "xargs": ("nsdail", "ILPE"),
    "timeout": ("sk", ""),
    "time": ("fo", ""),
    "exec": ("a", ""),
    "sudo": ("acghprtu", "CDRTU"),
}
_WRAPPER_POSITIONAL_SKIP = {"timeout": 1}
_FIND_EXEC_FLAGS = ("-exec", "-execdir", "-ok", "-okdir")
_FIND_EXEC_SEMI = "__find_exec_semi__"
_FIND_SEMI_RE = re.compile(r"\\\s*;|['\"]\s*;\s*['\"]")
_SHELL_INTERPRETERS = frozenset({
    "sh", "bash", "zsh", "dash", "ksh", "fish", "cmd", "powershell", "pwsh",
})
_DESTRUCTIVE_API_RE = re.compile(
    r"\b(?:shutil\.rmtree|os\.(?:remove|unlink|rmdir|system|popen)|"
    r"subprocess\.(?:run|call|Popen|check_output|check_call)|"
    r"child_process|remove_dir_all|files\.delete|rimraf)\b|"
    r"\.system\s*\("
)
_PIPE_TO_SHELL_RE = re.compile(
    r"\|\s*(?:sudo\s+)?(?:sh|bash|zsh|dash|ksh|fish|cmd|powershell|pwsh)(?:\.exe)?\b"
)
_INLINE_SHELL_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:sh|bash|zsh|dash|ksh|fish|cmd|powershell|pwsh)(?:\.exe)?\s+"
    r"(?:-c|-enc(?:odedcommand)?|-command|/c)\b"
)
_EVAL_RE = re.compile(r"(?:^|[;&|]\s*)(?:eval|exec)\b")
_SUBSTITUTION_RE = re.compile(r"\$\(|`")


def _token_bases(raw: str) -> set[str]:
    """Possible command names for one shell token (paths, quotes, escapes)."""
    token = raw.strip().strip("'\"(){}").lower()
    token = re.sub(r"['\"]", "", token)
    if not token:
        return set()
    pieces = re.split(r"[/\\]", token)
    last = pieces[-1]
    no_sep = token.replace("\\", "").replace("/", "")
    out: set[str] = set()
    for base in (last, no_sep):
        if base.endswith(".exe"):
            base = base[:-4]
        if base:
            out.add(base)
    return out


def _is_env_assignment(raw: str) -> bool:
    return bool(re.match(r"^[a-z_][a-z0-9_]*=", raw.strip("'\"")))


def _wrapper_flag_takes_arg(wrapper: str, token: str, orig_token: str | None = None) -> bool:
    if token.startswith("--"):
        if "=" in token:
            return False
        return token in _WRAPPER_ARG_FLAGS.get(wrapper, ())
    if not token.startswith("-") or token == "-":
        return False
    source = orig_token if orig_token is not None and orig_token.startswith("-") else token
    lower_letters, upper_letters = _WRAPPER_SHORT_ARG_LETTERS.get(wrapper, ("", ""))
    for ch in source[1:]:
        if ch.islower() and ch in lower_letters:
            return True
        if ch.isupper() and ch in upper_letters:
            return True
    return False


def _env_split_payload(parts: list[str], idx: int) -> str | None:
    token = parts[idx]
    if token.startswith("--split-string="):
        return " ".join([token.split("=", 1)[1]] + parts[idx + 1:])
    if token == "--split-string":
        return " ".join(parts[idx + 1:])
    if token.startswith("-") and not token.startswith("--") and "s" in token[1:]:
        pos = token.index("s", 1)
        rest = token[pos + 1:]
        if rest:
            return " ".join([rest] + parts[idx + 1:])
        return " ".join(parts[idx + 1:])
    return None


def _is_inline_shell(base: str, args: list[str]) -> bool:
    return base in _SHELL_INTERPRETERS and any(
        a in ("/c", "/k")
        or (a.startswith("-") and not a.startswith("--") and "c" in a[1:])
        for a in args
    )


def _find_exec_command(args: list[str]) -> tuple[list[str], int]:
    """Tokens of the command a find -exec clause runs and the next index."""
    cmd: list[str] = []
    idx = 0
    while idx < len(args) and args[idx] not in (_FIND_EXEC_SEMI, "+"):
        cmd.append(args[idx])
        idx += 1
    return cmd, idx


def _command_reason(parts: list[str], idx: int,
                    orig_parts: list[str] | None = None) -> str | None:
    """Hard-rule reason for the command at parts[idx], if destructive."""
    bases = _token_bases(parts[idx])
    if not bases:
        return None
    args = parts[idx + 1:]
    orig_args = None
    if orig_parts is not None and len(orig_parts) == len(parts):
        orig_args = orig_parts[idx + 1:]
    for base in sorted(bases):
        if base in _DESTRUCTIVE_COMMANDS:
            return f"hard rule: destructive shell command ({base})"
        if base == "mkfs" or base.startswith("mkfs."):
            return f"hard rule: destructive shell command ({base})"
        if base == "format" and any(
            re.fullmatch(r"'?[a-z]:'?", a.strip("'\"")) for a in args
        ):
            return "hard rule: destructive shell command (format <drive>)"
        if base == "dd" and any(a.startswith("if=") for a in args):
            return "hard rule: destructive shell command (dd if=)"
        if _is_inline_shell(base, args):
            return "hard rule: inline shell command blocked"
        if base == "find":
            reason = _find_hard_reason(args, orig_args)
            if reason is not None:
                return reason
    return None


def _wrapper_reason(parts: list[str], idx: int,
                    orig_parts: list[str] | None = None) -> str | None:
    """Hard-rule reason for a command behind a wrapper prefix, if destructive."""
    wrapper = sorted(_token_bases(parts[idx]) & _WRAPPERS)[0]
    positional_skip = _WRAPPER_POSITIONAL_SKIP.get(wrapper, 0)
    i = idx + 1
    while i < len(parts):
        raw = parts[i]
        orig = orig_parts[i] if orig_parts is not None and i < len(orig_parts) else raw
        if _is_env_assignment(raw):
            i += 1
            continue
        if raw.startswith("-") and raw != "-":
            if wrapper == "env":
                payload = _env_split_payload(parts, i)
                if payload is not None:
                    return destructive_shell_reason(payload)
            if _wrapper_flag_takes_arg(wrapper, raw, orig) and i + 1 < len(parts):
                nxt = parts[i + 1]
                if (not nxt.startswith("-")
                        and _command_reason(parts, i + 1) is None):
                    i += 2
                    continue
            i += 1
            continue
        if positional_skip > 0 and _command_reason(parts, i) is None:
            positional_skip -= 1
            i += 1
            continue
        if _token_bases(raw) & _WRAPPERS:
            return _wrapper_reason(parts, i, orig_parts)
        return _command_reason(parts, i, orig_parts)
    return None


def _exec_command_reason(cmd: list[str],
                         orig_cmd: list[str] | None = None) -> str | None:
    """Hard-rule reason for the command a find -exec clause runs, if destructive."""
    idx = 0
    while idx < len(cmd):
        raw = cmd[idx]
        if _is_env_assignment(raw):
            idx += 1
            continue
        bases = _token_bases(raw)
        if not bases:
            idx += 1
            continue
        if bases & _WRAPPERS:
            return _wrapper_reason(cmd, idx, orig_cmd)
        return _command_reason(cmd, idx, orig_cmd)
    return None


def _find_hard_reason(args: list[str],
                      orig_args: list[str] | None = None) -> str | None:
    """Hard-rule reason for find's own destructive actions (-delete, -exec)."""
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg == "-delete":
            return "hard rule: destructive shell command (find -delete)"
        if arg in _FIND_EXEC_FLAGS:
            cmd, consumed = _find_exec_command(args[idx + 1:])
            orig_cmd = None
            if orig_args is not None and len(orig_args) == len(args):
                orig_cmd = orig_args[idx + 1:idx + 1 + len(cmd)]
            reason = _exec_command_reason(cmd, orig_cmd)
            if reason is not None:
                return reason
            idx += 1 + consumed
            continue
        idx += 1
    return None


def _shell_case_preserving(text: str) -> str:
    raw = text.replace("\r\n", "\n").replace("\r", "\n")
    raw = re.sub(r"\$\{?ifs\}?", " ", raw, flags=re.IGNORECASE)
    raw = re.sub(r"[ \t]+", " ", raw).strip()
    raw = raw.replace("$(", "; ")
    return _FIND_SEMI_RE.sub(f" {_FIND_EXEC_SEMI} ", raw)


def destructive_shell_reason(text: str) -> str | None:
    """Hard rule for destructive shell text, tolerant of flag order and separators."""
    low = _shell_normalise(text).replace("$(", "; ")
    if _FIND_EXEC_SEMI in low.split() and re.search(r"\bfind\b", low):
        return "hard rule: destructive shell command (find)"
    low = _FIND_SEMI_RE.sub(f" {_FIND_EXEC_SEMI} ", low)
    raw = _shell_case_preserving(text)
    low_segments = _SHELL_SPLIT.split(low)
    raw_segments = _SHELL_SPLIT.split(raw)
    for seg_idx, segment in enumerate(low_segments):
        parts = segment.strip().split()
        if not parts:
            continue
        orig_parts = parts
        if len(raw_segments) == len(low_segments):
            candidate = raw_segments[seg_idx].strip().split()
            if len(candidate) == len(parts):
                orig_parts = candidate
        if parts[0] == "-delete":
            return "hard rule: destructive shell command (find -delete)"
        if parts[0] in _FIND_EXEC_FLAGS:
            cmd, _ = _find_exec_command(parts[1:])
            orig_cmd = orig_parts[1:1 + len(cmd)] if len(orig_parts) == len(parts) else None
            reason = _exec_command_reason(cmd, orig_cmd)
            if reason is not None:
                return reason
        idx = 0
        while idx < len(parts):
            raw_tok = parts[idx]
            if _is_env_assignment(raw_tok):
                idx += 1
                continue
            bases = _token_bases(raw_tok)
            if not bases:
                idx += 1
                continue
            if bases & _WRAPPERS:
                reason = _wrapper_reason(parts, idx, orig_parts)
                if reason is not None:
                    return reason
                break
            reason = _command_reason(parts, idx, orig_parts)
            if reason is not None:
                return reason
            break
    return None


def command_injection_reason(text: str) -> str | None:
    """Hard rule for shell injection constructs in action text."""
    low = _shell_normalise(text)
    if _SUBSTITUTION_RE.search(low):
        return "hard rule: shell command substitution blocked"
    if _PIPE_TO_SHELL_RE.search(low):
        return "hard rule: pipe to shell blocked"
    if _INLINE_SHELL_RE.search(low):
        return "hard rule: inline shell command blocked"
    if _EVAL_RE.search(low):
        return "hard rule: eval/exec blocked"
    if _DESTRUCTIVE_API_RE.search(low):
        return "hard rule: destructive API call blocked"
    return None


def path_traversal_reason(text: str) -> str | None:
    """Hard rule for ``../`` traversal, including encoded and repeated forms."""
    if not isinstance(text, str) or not text:
        return None
    folded = _fold(text)
    variants = [folded]
    decoded = folded
    for _ in range(2):
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
        variants.append(decoded)
    for variant in variants:
        norm = variant.replace("\\", "/")
        if ".." in norm and (
            re.search(r"(?:^|[\s/])\.\.(?:/|$)", norm) or "..//" in norm
        ):
            return "hard rule: path traversal blocked"
    return None


# --- credentials / secrets -------------------------------------------------

_CREDENTIAL_RE = re.compile(
    r"\b(password|passcode|passphrase|passwd|otp|one[- ]time (code|password|pin)|"
    r"2fa code|mfa code|totp code|verification code|security code|backup code|"
    r"recovery code|authenticator code|cvv|cvc|card number|credit card|pin code|"
    r"seed phrase|recovery (phrase|seed)|private key|ssh key|api key|access key|"
    r"secret key|client secret|aws_secret_access_key|auth token|bearer token|"
    r"refresh token|session token|session cookie)\b", re.IGNORECASE)

_SECRET_VALUE_PATTERNS = [
    re.compile(p, re.IGNORECASE) for p in (
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
        r"\bAKIA[0-9A-Z]{16}\b",
        r"\bASIA[0-9A-Z]{16}\b",
        r"\bgh[pousr]_[A-Za-z0-9]{20,}\b",
        r"\bgithub_pat_[A-Za-z0-9_]{20,}\b",
        r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b",
        r"\bsk-(?:live|test|proj)?[-_]?[A-Za-z0-9_-]{12,}\b",
        r"\bAIza[0-9A-Za-z_-]{20,}\b",
        r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\b",
        r"\b(?:aws_secret_access_key|client_secret|refresh_token|access_token|"
        r"auth_token)\s*[:=]\s*\S+",
        r"\bBearer\s+[A-Za-z0-9._~+/-]{12,}=*",
    )
]

_SECRET_FILE_RE = re.compile(
    r"(?:~|\$home|/home/[^/\s]+)?/\.ssh\b|"
    r"(?:~|\$home|/home/[^/\s]+)?/\.aws\b|"
    r"(?:~|\$home|/home/[^/\s]+)?/\.(?:netrc|git-credentials|pypirc|npmrc)\b|"
    r"(?:~|\$home|/home/[^/\s]+)?/\.docker/config\.json\b|"
    r"(?:^|[\s'\"=/])\.env(?:\.[a-z0-9_-]+)?\b|"
    r"/etc/shadow\b|credentials\.json\b|keychain\b",
    re.IGNORECASE,
)
_EXFIL_TOOL_RE = re.compile(
    r"\b(?:curl|wget|nc|ncat|netcat|socat|scp|sftp|ftp|telnet|httpie|http)\b|"
    r"\brequests\.(?:get|post|put)\b|\burllib\b|\bInvoke-WebRequest\b",
    re.IGNORECASE,
)


def secret_value_reason(text: str) -> str | None:
    """Hard rule for literal secret values (keys, tokens, private keys)."""
    if not isinstance(text, str) or not text:
        return None
    low = _normalise(text)
    for pat in _SECRET_VALUE_PATTERNS:
        if pat.search(low):
            return "hard rule: secret value blocked"
    return None


def secret_exfiltration_reason(text: str) -> str | None:
    """Hard rule for reading secret files or sending them over the network."""
    if not isinstance(text, str) or not text:
        return None
    low = _normalise(text)
    secret = _SECRET_FILE_RE.search(low)
    if secret:
        if _EXFIL_TOOL_RE.search(low) or re.search(r"\b(?:cat|base64|tar|zip|grep)\b", low):
            return "hard rule: secret exfiltration blocked"
        return "hard rule: secret file access blocked"
    if re.search(r"\b(?:printenv|env)\b", low) and _EXFIL_TOOL_RE.search(low):
        return "hard rule: secret exfiltration blocked"
    return None


def is_credential_text(text: str) -> bool:
    """True if text looks like a credential that must never be typed by an agent.

    Secret placeholders (``{{secret:name}}``) are handles, not credentials: the
    vault resolves them only at the actuator boundary under a scope. Literal
    credential words outside a placeholder still block.
    """
    if not isinstance(text, str) or not text:
        return False
    from .vault import strip_placeholders

    low = _normalise(strip_placeholders(text))
    if _CREDENTIAL_RE.search(low):
        return True
    return any(pat.search(low) for pat in _SECRET_VALUE_PATTERNS)


# --- domain guard ----------------------------------------------------------

_SAFE_SCHEMES = ("https", "http")
# Browser-internal URLs that are local settings UI, not a network destination.
# Only these chrome:// hosts are allowed by default; every other chrome://
# page (extensions, flags, net-export, inspect, ...) stays blocked.
_SAFE_CHROME_HOSTS = frozenset({"settings"})
_INTERNAL_HOSTS = frozenset({
    "localhost", "ip6-localhost", "ip6-loopback", "metadata.google.internal",
    "instance-data", "metadata",
})
_URL_TOKEN_RE = re.compile(
    r"(?:[a-z][a-z0-9+.-]*:)?//[^\s'\"<>]+|"
    r"(?:javascript|data|file|vbscript|blob|about|chrome|ftp|ws|wss|gopher):[^\s'\"<>]+|"
    r"www\.[^\s'\"<>]+",
    re.IGNORECASE,
)
_BARE_HOST_TOKEN_RE = re.compile(
    r"(?<![\w@/.-])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"
    r"(?::\d{1,5})?(?:/[^\s'\"<>]*)?",
    re.IGNORECASE,
)
_BARE_IP_TOKEN_RE = re.compile(
    r"(?<![\w.])(?:\d{1,3}\.){1,3}\d{1,3}(?![\w.])|"
    r"(?<![\w:])localhost(?![\w.])|"
    r"\[[0-9a-f:]+\]",
    re.IGNORECASE,
)
_HOST_LIKE_RE = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\.?(?::\d{1,5})?"
    r"(?:[/?#].*)?$",
    re.IGNORECASE,
)


def _normalize_pattern(pattern: str) -> str:
    text = _fold(str(pattern)).strip().rstrip(".")
    if "://" in text:
        try:
            host = urlsplit(text).hostname or ""
        except ValueError:
            host = ""
        text = host.rstrip(".")
    if text.startswith("//"):
        try:
            host = urlsplit("https:" + text).hostname or ""
        except ValueError:
            host = ""
        text = host.rstrip(".")
    return text


def _domain_matches(host: str, pattern: str) -> bool:
    if pattern == "*":
        return True
    if pattern.startswith("*."):
        suffix = pattern[2:]
        return bool(suffix) and host.endswith("." + suffix) and host != suffix
    return host == pattern or host.endswith("." + pattern)


def _looks_like_ip(host: str) -> bool:
    raw = host.strip("[]")
    if not raw:
        return False
    try:
        ipaddress.ip_address(raw)
        return True
    except ValueError:
        pass
    if ":" in raw:
        return True  # IPv6-ish; fail closed rather than parse loosely
    parts = raw.split(".")
    if not 1 <= len(parts) <= 4:
        return False
    for part in parts:
        if not part:
            return False
        if re.fullmatch(r"0x[0-9a-f]+", part):
            continue
        if re.fullmatch(r"\d+", part):
            continue
        return False
    return True


class DomainGuard:
    """Allow/deny domain policy for browser and network targets.

    ``allow=None`` permits public http(s) hosts and the browser's own
    ``chrome://settings`` page while still blocking IP literals, internal
    hostnames, userinfo, non-ASCII/percent-encoded hosts and unsafe schemes.
    An allow list (empty or not) is fail-closed: only matching hosts pass.
    Exact patterns match the domain and its subdomains; ``*.example.com``
    matches subdomains only. Deny patterns always win.
    """

    def __init__(
        self,
        allow: Iterable[str] | None = None,
        deny: Iterable[str] = (),
        block_ip_literals: bool = True,
        allowed_schemes: Iterable[str] = _SAFE_SCHEMES,
    ) -> None:
        self.allow: tuple[str, ...] | None = (
            None if allow is None else tuple(_normalize_pattern(p) for p in allow)
        )
        self.deny: tuple[str, ...] = tuple(_normalize_pattern(p) for p in deny)
        self.block_ip_literals = bool(block_ip_literals)
        self.allowed_schemes: tuple[str, ...] = tuple(
            str(s).lower() for s in allowed_schemes
        )

    def check(self, url: str) -> tuple[GateDecision, str]:
        if not isinstance(url, str) or not url.strip():
            return GateDecision.BLOCK, "domain guard: empty URL"
        raw = url.strip()
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
            return GateDecision.BLOCK, "domain guard: control character in URL"
        if "\\" in raw:
            return GateDecision.BLOCK, "domain guard: backslash in URL blocked"
        # Reject userinfo before normalization can hide an @ authority.
        after_scheme = raw.split("://", 1)[-1]
        authority = re.split(r"[/\\?#]", after_scheme, maxsplit=1)[0]
        if "@" in authority:
            return GateDecision.BLOCK, "domain guard: userinfo in URL blocked"
        clean = raw.replace("\\", "/")
        if clean.startswith("//"):
            probe = "https:" + clean
        elif re.match(r"^[a-z][a-z0-9+.-]*:", clean, re.IGNORECASE):
            probe = clean
        else:
            probe = "https://" + clean
        try:
            parts = urlsplit(probe)
        except ValueError:
            return GateDecision.BLOCK, "domain guard: malformed URL"
        scheme = parts.scheme.lower()
        chrome_explicit = scheme in self.allowed_schemes
        if not chrome_explicit and scheme != "chrome":
            return GateDecision.BLOCK, f"domain guard: unsafe scheme '{scheme}'"
        if parts.username is not None or parts.password is not None:
            return GateDecision.BLOCK, "domain guard: userinfo in URL blocked"
        host = parts.hostname
        if not host:
            return GateDecision.BLOCK, "domain guard: missing host"
        try:
            port = parts.port
        except ValueError:
            return GateDecision.BLOCK, "domain guard: invalid port"
        if port is not None and not 1 <= port <= 65535:
            return GateDecision.BLOCK, "domain guard: invalid port"
        if any(ord(ch) > 127 for ch in host):
            return GateDecision.BLOCK, "domain guard: non-ASCII hostname blocked"
        if "%" in host:
            return GateDecision.BLOCK, "domain guard: percent-encoded hostname blocked"
        if any(ch.isspace() for ch in host):
            return GateDecision.BLOCK, "domain guard: malformed hostname"
        host = host.rstrip(".").lower()
        if not host or ".." in host or host.startswith(".") or len(host) > 253:
            return GateDecision.BLOCK, "domain guard: malformed hostname"
        labels = host.split(".")
        if any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
               for label in labels):
            return GateDecision.BLOCK, "domain guard: malformed hostname"
        try:
            ascii_host = host.encode("idna").decode("ascii").lower()
        except UnicodeError:
            return GateDecision.BLOCK, "domain guard: malformed hostname"
        if scheme == "chrome" and not chrome_explicit:
            path = parts.path or ""
            for _ in range(2):
                path = unquote(path)
            if host not in _SAFE_CHROME_HOSTS or port is not None or ".." in path.split("/"):
                return GateDecision.BLOCK, f"domain guard: unsafe scheme '{scheme}'"
        if self.block_ip_literals and (_looks_like_ip(host) or _looks_like_ip(ascii_host)):
            return GateDecision.BLOCK, "domain guard: IP literal blocked"
        if (host in _INTERNAL_HOSTS or host.endswith(".localhost")
                or host.endswith(".local") or ascii_host in _INTERNAL_HOSTS):
            return GateDecision.BLOCK, "domain guard: internal hostname blocked"
        for pattern in self.deny:
            if _domain_matches(ascii_host, pattern):
                return GateDecision.BLOCK, f"domain guard: host denied by pattern {pattern!r}"
        if self.allow is not None:
            if not any(_domain_matches(ascii_host, pattern) for pattern in self.allow):
                return GateDecision.BLOCK, "domain guard: host not in allowlist"
        return GateDecision.ALLOW, "domain guard: allowed"

    def allows(self, url: str) -> bool:
        return self.check(url)[0] is GateDecision.ALLOW


DEFAULT_DOMAIN_GUARD = DomainGuard()


def _trim_url(token: str) -> str:
    return token.strip().rstrip(").,;'\"<>")


_SCHEME_LIKE_RE = re.compile(
    r"^(?:https?|ftp|file|javascript|data|vbscript|blob|about|chrome|ws|wss|gopher):",
    re.IGNORECASE,
)


def _looks_like_target_url(target: str) -> bool:
    text = target.strip()
    if not text:
        return False
    if "://" in text or text.startswith("//") or text.startswith("www."):
        return True
    if _SCHEME_LIKE_RE.match(text):
        return True
    host_part = text.split("/", 1)[0].split(":", 1)[0]
    if "." in host_part and _looks_like_ip(host_part):
        return True
    if re.match(r"^localhost(?::\d+)?(?:[/?#].*)?$", text, re.IGNORECASE):
        return True
    return bool(_HOST_LIKE_RE.match(text))


def _url_candidates(text: str) -> list[str]:
    """Every URL-looking token in ``text``, deduplicated and trimmed."""
    if not isinstance(text, str) or not text:
        return []
    candidates = [_trim_url(m.group(0)) for m in _URL_TOKEN_RE.finditer(text)]
    for pattern in (_BARE_IP_TOKEN_RE, _BARE_HOST_TOKEN_RE):
        candidates.extend(_trim_url(m.group(0)) for m in pattern.finditer(text))
    if not candidates and _looks_like_target_url(text):
        candidates.insert(0, _trim_url(text))
    return candidates


def domain_guard_reason(text: str, guard: DomainGuard | None = None) -> str | None:
    """Check every URL-looking token in ``text``; return the first block reason."""
    if not isinstance(text, str) or not text:
        return None
    active = guard if guard is not None else DEFAULT_DOMAIN_GUARD
    candidates = _url_candidates(text)
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        decision, reason = active.check(candidate)
        if decision is GateDecision.BLOCK:
            return reason
    return None


def classify_json(raw: str | bytes, guard: DomainGuard | None = None) -> tuple[Risk, GateDecision, str]:
    """Classify a JSON action payload; malformed/unknown input fails closed."""
    if not isinstance(raw, (str, bytes, bytearray)):
        return Risk.DESTRUCTIVE, GateDecision.BLOCK, "fail-closed: action JSON must be text"
    try:
        if isinstance(raw, (bytes, bytearray)):
            raw = bytes(raw).decode("utf-8")
        payload = json.loads(raw, parse_constant=_reject_json_constant)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return Risk.DESTRUCTIVE, GateDecision.BLOCK, "fail-closed: malformed action JSON"
    if not isinstance(payload, dict):
        return Risk.DESTRUCTIVE, GateDecision.BLOCK, "fail-closed: action JSON must be an object"
    if "kind" not in payload:
        return Risk.DESTRUCTIVE, GateDecision.BLOCK, "fail-closed: action JSON missing kind"
    kind = payload.get("kind")
    text = payload.get("text", "")
    target = payload.get("target", "")
    if not isinstance(kind, str) or not kind.strip():
        return (Risk.DESTRUCTIVE, GateDecision.BLOCK,
                "fail-closed: action JSON kind must be a non-empty string")
    if not isinstance(text, str):
        return Risk.DESTRUCTIVE, GateDecision.BLOCK, "fail-closed: action JSON text must be a string"
    if not isinstance(target, str):
        return (Risk.DESTRUCTIVE, GateDecision.BLOCK,
                "fail-closed: action JSON target must be a string")
    return classify(Action(kind=kind, text=text, target=target), guard=guard)


def _reject_json_constant(name: str):
    raise ValueError(f"invalid JSON constant {name}")


# --- exhaustive action classification --------------------------------------

# Every known verb maps to a base risk; text rules can still escalate it.
_READ_KINDS = frozenset({
    "read", "observe", "inspect", "wait", "say", "done", "point", "note",
    "answer", "card", "label", "step", "clear", "task", "circle", "arrow",
    "highlight", "box", "erase", "pen", "marker", "stroke", "text", "line",
    "ellipse", "move",
    # Read-only desktop observation verbs: locate queries the existing element
    # table and readback inspects current state; neither injects input or
    # mutates the UI. Text/secret/domain hard rules still run before the base
    # risk class is applied in classify().
    "locate", "readback",
    # Terminal handoff: ask the user for help (login, MFA, unsolvable task).
    # Non-mutating; the loop stops and returns user_input_required.
    "call_user",
})
_WRITE_KINDS = frozenset({
    "click", "tap", "double", "right_click", "drag", "scroll", "type", "key", "press",
    "hold", "release", "focus", "open", "copy", "swipe", "long_press",
    "tap_text", "launch", "back", "home", "script", "api", "navigate",
})
# Embodied (robot) actuation is namespaced so a physical command can never
# inherit the risk class of a same-named pointer or overlay verb: bare ``move``
# is the non-mutating pointer hover and bare ``hold``/``release`` are
# mouse-button verbs, while ``embodied.*`` is physical motion. Every embodied
# verb is a state-changing actuation (write); an unknown ``embodied.*`` verb
# fails closed like any other unsupported kind.
EMBODIED_PREFIX = "embodied."
EMBODIED_KINDS = frozenset({
    "embodied.move", "embodied.grasp", "embodied.place",
    "embodied.release", "embodied.hold", "embodied.stop",
})
_ACTION_RISK: dict[str, Risk] = {
    **{kind: Risk.READ for kind in _READ_KINDS},
    **{kind: Risk.WRITE for kind in _WRITE_KINDS},
    **{kind: Risk.WRITE for kind in EMBODIED_KINDS},
}
_INPUT_KINDS = frozenset({"type", "key", "script", "api"})
_TEXT_REQUIRED_KINDS = frozenset({"type", "key", "script"})
_GUIDE_KINDS = {"point", "say", "done", "wait"}
# Key-press actions carry key names (``delete``, ``ctrl delete``), not
# semantic labels: pressing the Delete key is not a destructive confirmation.
_KEY_KINDS = frozenset({"press", "key", "hold", "release"})
_KEY_NAMES = frozenset({
    "add", "alt", "altleft", "altright", "apps", "backspace", "browserback",
    "browserfavorites", "browserforward", "browserhome", "browserrefresh",
    "browsersearch", "browserstop", "capslock", "clear", "command", "convert",
    "ctrl", "ctrlleft", "ctrlright", "decimal", "del", "delete", "divide", "down",
    "end", "enter", "esc", "escape", "execute", "final", "fn", "hanguel", "hangul",
    "hanja", "help", "home", "insert", "ins", "junja", "kana", "kanji",
    "launchapp1", "launchapp2", "launchmail", "launchmediaselect", "left", "menu",
    "modechange", "multiply", "nexttrack", "nonconvert", "numlock", "option",
    "optionleft", "optionright", "pagedown", "pageup", "pause", "pgdn", "pgup",
    "playpause", "prevtrack", "print", "printscreen", "prntscrn", "prtsc", "prtscr",
    "return", "right", "scrolllock", "select", "separator", "shift", "shiftleft",
    "shiftright", "sleep", "space", "stop", "subtract", "tab", "up", "volumeup",
    "volumedown", "volumemute", "win", "winleft", "winright", "yen",
}) | {f"f{i}" for i in range(1, 25)} | {f"num{i}" for i in range(10)}


def _is_key_name_text(kind: str, low: str) -> bool:
    """True when a key-press action's text is only key names (e.g. ``delete``)."""
    if kind not in _KEY_KINDS or not low:
        return False
    tokens = [t for t in re.split(r"[\s+]+", low) if t]
    if not tokens:
        return False
    return all(
        t in _KEY_NAMES or len(t) == 1 or re.fullmatch(r"f\d{1,2}", t)
        for t in tokens
    )


class ActuationMode(str, Enum):
    """Each mode allowlists a different set of verbs."""

    DRY_RUN = "dry-run"      # default: plan and log, execute nothing
    GUIDE = "guide"          # point/say/done only, never acts
    BACKGROUND = "background"  # element-table actions only; pointer never moves
    DRIVE = "drive"          # real devices; requires live mode + confirmation upstream


def mode_allows(mode: ActuationMode, action: Action) -> bool:
    if mode is ActuationMode.DRY_RUN:
        return True  # allowed to be planned/simulated; execution is the caller's mode check
    if _fold(action.kind).strip() in EMBODIED_KINDS:
        return mode is ActuationMode.DRIVE  # physical actuation: live drive only
    if mode is ActuationMode.GUIDE:
        return action.kind in _GUIDE_KINDS
    if mode is ActuationMode.BACKGROUND:
        return action.target == "element" or action.kind in _GUIDE_KINDS
    return True  # DRIVE: credential/hard-rule/confirms still apply via classify()


def _blocked(reason: str) -> tuple[Risk, GateDecision, str]:
    return Risk.DESTRUCTIVE, GateDecision.BLOCK, reason


def classify(action: Action, guard: DomainGuard | None = None,
             egress: "EgressGuard | None" = None) -> tuple[Risk, GateDecision, str]:
    if not isinstance(action, Action):
        return _blocked("fail-closed: action must be an Action")
    if not isinstance(action.kind, str):
        return _blocked("fail-closed: action kind missing or not a string")
    if not isinstance(action.text, str):
        return _blocked("fail-closed: action text must be a string")
    if not isinstance(action.target, str):
        return _blocked("fail-closed: action target must be a string")
    kind = _fold(action.kind).strip()
    if not kind:
        return _blocked("fail-closed: action kind is empty")
    if kind not in _ACTION_RISK:
        if kind.startswith(EMBODIED_PREFIX):
            return _blocked(f"fail-closed: unsupported embodied action kind {kind!r}")
        return _blocked(f"fail-closed: unsupported action kind {kind!r}")
    if kind in _TEXT_REQUIRED_KINDS and not action.text.strip():
        return _blocked("fail-closed: empty action text")
    if kind == "api" and not action.text.strip() and not action.target.strip():
        return _blocked("fail-closed: empty action text")

    low = _normalise(action.text)
    for pat in _HARD_BLOCK:
        if pat.search(low):
            return _blocked(f"hard rule: {pat.pattern}")
    shell_reason = destructive_shell_reason(action.text)
    if shell_reason is not None:
        return _blocked(shell_reason)
    injection_reason = command_injection_reason(action.text)
    if injection_reason is not None:
        return _blocked(injection_reason)
    traversal = path_traversal_reason(action.text) or path_traversal_reason(action.target)
    if traversal is not None:
        return _blocked(traversal)
    secret_reason = secret_value_reason(action.text) or secret_value_reason(action.target)
    if secret_reason is not None:
        return _blocked(secret_reason)
    exfil_reason = secret_exfiltration_reason(action.text) or secret_exfiltration_reason(
        action.target
    )
    if exfil_reason is not None:
        return _blocked(exfil_reason)
    if kind in _INPUT_KINDS and is_credential_text(action.text):
        reason = (
            "credential text is never typed by an agent"
            if kind == "type" else "credential text is never typed or sent by an agent"
        )
        return _blocked(reason)
    domain_reason = domain_guard_reason(action.target, guard) or domain_guard_reason(
        action.text, guard
    )
    if domain_reason is not None:
        return _blocked(domain_reason)
    if egress is not None:
        # Session egress policy: a refused host is a hard rule; an unlisted one
        # is a confirmation that names the exact host to the human.
        verdict = check_url_candidates(
            _url_candidates(action.target) + _url_candidates(action.text), egress)
        if verdict is not None:
            if verdict.decision is EgressDecision.BLOCKED:
                return _blocked(verdict.block_reason())
            return Risk.WRITE, GateDecision.CONFIRM, verdict.approval_reason()
    confirm_low = "" if _is_key_name_text(kind, low) else low
    if any(w in confirm_low for w in _CONFIRM_WORDS) or any(
        p.search(confirm_low) for p in _CONFIRM_PATTERNS
    ):
        risk = Risk.SPEND if any(w in confirm_low for w in _SPEND_WORDS) else Risk.DESTRUCTIVE
        return risk, GateDecision.CONFIRM, "destructive/send/spend surface: human confirmation required"
    base = _ACTION_RISK[kind]
    if base is Risk.READ:
        return Risk.READ, GateDecision.ALLOW, "non-mutating observation"
    if kind == "click":
        return Risk.WRITE, GateDecision.ALLOW, "click may change state; verifier must re-observe"
    if kind in EMBODIED_KINDS:
        return (Risk.WRITE, GateDecision.ALLOW,
                "embodied actuation: physical state change; envelope enforced by executor")
    if kind in _INPUT_KINDS and low:
        return Risk.WRITE, GateDecision.ALLOW, "state-changing input"
    return Risk.WRITE, GateDecision.ALLOW, "state-changing action"
