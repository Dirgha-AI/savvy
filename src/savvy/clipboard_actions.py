"""Clipboard read/write and desktop notification actions behind the gate.

Three gated actions: ``read`` (text redacted through savvy.privacy before it
leaves the call), ``write`` (classified as typing so credential text fails
closed) and ``notify`` (bounded, sanitized). Gate first, dry-run without a
backend, fail closed on error, hash-only receipts. The OS backend only runs
with ``SAVVY_LIVE=1`` or ``--live``.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from .gate import Action, GateDecision, classify
from .privacy import redact
from .receipts import ReceiptLog

LIVE_ENV = "SAVVY_LIVE"
COMMAND_TIMEOUT_S = 10
MAX_TEXT_CHARS = 100_000
MAX_TITLE_CHARS = 120
MAX_BODY_CHARS = 512
URGENCIES = ("low", "normal", "critical")

EXECUTED = "executed"
PLANNED = "planned"
NEEDS_APPROVAL = "needs_approval"
REFUSED = "refused"
UNAVAILABLE = "unavailable"

__all__ = [
    "ClipboardActionError", "LiveRequiredError", "BackendUnavailable",
    "ClipboardResult", "ClipboardBackend", "OsClipboardBackend",
    "ClipboardActionSession", "run_command", "live_enabled",
    "EXECUTED", "PLANNED", "NEEDS_APPROVAL", "REFUSED", "UNAVAILABLE",
]


class ClipboardActionError(ValueError):
    """A malformed clipboard or notification request."""

    def __init__(self, message: str, code: str = "clipboard_action_invalid") -> None:
        super().__init__(message)
        self.code = code


class LiveRequiredError(ClipboardActionError):
    """The OS clipboard backend was requested without ``SAVVY_LIVE=1``."""

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or f"live clipboard backend requires {LIVE_ENV}=1",
                         "live_required")


class BackendUnavailable(ClipboardActionError):
    """The OS tool is missing or failed."""

    def __init__(self, message: str) -> None:
        super().__init__(message, "backend_unavailable")


def live_enabled(env: Mapping[str, str] | None = None) -> bool:
    environ = os.environ if env is None else env
    return str(environ.get(LIVE_ENV, "")).strip() == "1"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _clean_field(value: object, name: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ClipboardActionError(f"{name} must be a string")
    out = "".join(
        ch for ch in value
        if ch in "\t\n" or (ord(ch) >= 0x20 and ord(ch) != 0x7F)
    ).strip()
    if len(out) > limit:
        raise ClipboardActionError(f"{name} exceeds {limit} characters")
    return out


@dataclass(frozen=True)
class ClipboardResult:
    kind: str
    status: str
    reason_code: str
    verified: bool = False
    text_sha256: str = ""
    text_len: int = 0
    redactions: int = 0
    labels: dict[str, int] = field(default_factory=dict)
    text: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": self.kind, "status": self.status,
            "reason_code": self.reason_code, "verified": self.verified,
            "text_sha256": self.text_sha256, "text_len": self.text_len,
            "redactions": self.redactions, "labels": dict(self.labels),
        }
        if self.kind == "read":
            payload["text"] = self.text
        return payload


class ClipboardBackend:
    """Seam for a clipboard + notification provider (injectable in tests)."""

    def read_text(self) -> str:  # pragma: no cover - interface
        raise NotImplementedError

    def write_text(self, text: str) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def notify(self, title: str, body: str, urgency: str = "normal") -> None:  # pragma: no cover
        raise NotImplementedError


def run_command(argv: Sequence[str], stdin_text: str | None = None) -> Any:
    """Default runner: one argv process, no shell, bounded timeout."""
    try:
        return subprocess.run(
            list(argv), input=stdin_text, capture_output=True, text=True,
            timeout=COMMAND_TIMEOUT_S, shell=False,
        )
    except FileNotFoundError:
        raise BackendUnavailable(f"{argv[0]} is not installed") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise BackendUnavailable(f"{argv[0]} failed: {type(exc).__name__}") from None


def _check(proc: Any, what: str) -> str:
    code = getattr(proc, "returncode", 1)
    if code != 0:
        detail = (getattr(proc, "stderr", "") or "").strip()[:200]
        raise BackendUnavailable(f"{what} exited {code}: {detail}")
    return getattr(proc, "stdout", "") or ""


def _ps_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _osascript_quote(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def platform_name(name: str | None = None) -> str:
    raw = str(name if name is not None else sys.platform).strip().lower()
    if raw.startswith("linux"):
        return "linux"
    return {"darwin": "macos", "win32": "windows"}.get(raw, raw)


class OsClipboardBackend(ClipboardBackend):
    """Real OS clipboard/notifications through argv tools (no shell, fail closed)."""

    def __init__(
        self,
        platform: str | None = None,
        runner: Callable[..., Any] | None = None,
        env: Mapping[str, str] | None = None,
        allow_live: bool = False,
    ) -> None:
        self.platform = platform_name(platform)
        self._run = runner or run_command
        self._env = env
        self._allow_live = allow_live
        self._tools: Callable[[str], str | None] = shutil.which

    def _require_live(self) -> None:
        if not self._allow_live and not live_enabled(self._env):
            raise LiveRequiredError()

    def _which(self, *names: str) -> str | None:
        for name in names:
            found = self._tools(name)
            if found:
                return found
        return None

    def _invoke(self, argv: Sequence[str], stdin_text: str | None, what: str) -> str:
        try:
            proc = self._run(argv, stdin_text)
        except ClipboardActionError:
            raise
        except FileNotFoundError:
            raise BackendUnavailable(f"{argv[0]} is not installed") from None
        except Exception as exc:
            raise BackendUnavailable(f"{what} failed: {type(exc).__name__}") from None
        return _check(proc, what)

    def _linux_clip_argv(self, mode: str) -> list[str]:
        names = ("xclip", "xsel", "wl-paste") if mode == "read" else ("xclip", "xsel", "wl-copy")
        tool = self._which(*names)
        if not tool:
            raise BackendUnavailable(f"no clipboard tool ({', '.join(names)})")
        base = os.path.basename(tool)
        if base.startswith("xclip"):
            argv = [tool, "-selection", "clipboard"]
            return argv + (["-o"] if mode == "read" else [])
        if base.startswith("xsel"):
            return [tool, "--clipboard", "--output" if mode == "read" else "--input"]
        return [tool, "--no-newline"] if mode == "read" else [tool]

    def read_text(self) -> str:
        self._require_live()
        if self.platform == "linux":
            return self._invoke(self._linux_clip_argv("read"), None, "clipboard read")
        if self.platform == "macos":
            return self._invoke(["pbpaste"], None, "clipboard read")
        if self.platform == "windows":
            return self._invoke(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 "Get-Clipboard -Raw"], None, "clipboard read")
        raise BackendUnavailable(f"unsupported platform {self.platform!r}")

    def write_text(self, text: str) -> None:
        self._require_live()
        if self.platform == "linux":
            self._invoke(self._linux_clip_argv("write"), text, "clipboard write")
        elif self.platform == "macos":
            self._invoke(["pbcopy"], text, "clipboard write")
        elif self.platform == "windows":
            self._invoke(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 "[Console]::In.ReadToEnd() | Set-Clipboard"], text, "clipboard write")
        else:
            raise BackendUnavailable(f"unsupported platform {self.platform!r}")

    def notify(self, title: str, body: str, urgency: str = "normal") -> None:
        self._require_live()
        if self.platform == "linux":
            tool = self._which("notify-send")
            if not tool:
                raise BackendUnavailable("notify-send is not installed")
            self._invoke([tool, "-u", urgency, "--", title, body], None, "notification")
            return
        if self.platform == "macos":
            script = 'display notification "{}" with title "{}"'.format(
                _osascript_quote(body), _osascript_quote(title))
            self._invoke(["osascript", "-e", script], None, "notification")
            return
        if self.platform == "windows":
            script = (
                "[Windows.UI.Notifications.ToastNotificationManager, "
                "Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
                "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
                "[Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
                "$n = $t.GetElementsByTagName('text'); "
                f"$n.Item(0).AppendChild($t.CreateTextNode({_ps_quote(title)})) | Out-Null; "
                f"$n.Item(1).AppendChild($t.CreateTextNode({_ps_quote(body)})) | Out-Null; "
                "$toast = [Windows.UI.Notifications.ToastNotification]::new($t); "
                "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
                "'Savvy').Show($toast)"
            )
            self._invoke(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                None, "notification")
            return
        raise BackendUnavailable(f"unsupported platform {self.platform!r}")


class ClipboardActionSession:
    """Gate-routed clipboard and notification actions with hash-only receipts."""

    def __init__(
        self,
        backend: ClipboardBackend | None = None,
        receipts: ReceiptLog | None = None,
        secrets: object | None = None,
    ) -> None:
        if backend is not None and not (
            callable(getattr(backend, "read_text", None))
            and callable(getattr(backend, "write_text", None))
            and callable(getattr(backend, "notify", None))
        ):
            raise ClipboardActionError("backend must provide read_text, write_text and notify")
        self._backend = backend
        self._receipts = receipts
        self._secrets = secrets
        self._check_receipts()

    def _check_receipts(self) -> None:
        if self._receipts is not None and not callable(getattr(self._receipts, "append", None)):
            raise ClipboardActionError("receipts must be a ReceiptLog")

    def _record(self, result: ClipboardResult) -> ClipboardResult:
        if self._receipts is not None:
            self._receipts.append("clipboard.action", {
                "action_kind": result.kind,
                "status": result.status,
                "reason_code": result.reason_code,
                "verified": result.verified,
                "text_sha256": result.text_sha256,
                "text_len": result.text_len,
                "redactions": result.redactions,
                "redaction_labels": [
                    f"{name}={count}" for name, count in sorted(result.labels.items())
                ],
            })
        return result

    @staticmethod
    def _gate(action: Action, approval_id: str) -> ClipboardResult | None:
        _risk, decision, reason = classify(action)
        if decision is GateDecision.BLOCK:
            return ClipboardResult(
                kind={"type": "write", "say": "notify"}.get(action.kind, action.kind),
                status=REFUSED, reason_code="gate_blocked")
        if decision is GateDecision.CONFIRM and not (
            isinstance(approval_id, str) and approval_id.strip()
        ):
            return ClipboardResult(
                kind={"type": "write", "say": "notify"}.get(action.kind, action.kind),
                status=NEEDS_APPROVAL, reason_code="approval_required")
        return None

    def read_text(self) -> ClipboardResult:
        refused = self._gate(Action(kind="read"), "")
        if refused is not None:
            return self._record(refused)
        if self._backend is None:
            return self._record(ClipboardResult(
                kind="read", status=PLANNED, reason_code="dry_run"))
        try:
            raw = self._backend.read_text()
        except ClipboardActionError as exc:
            return self._record(ClipboardResult(
                kind="read", status=REFUSED, reason_code=exc.code))
        except Exception:
            return self._record(ClipboardResult(
                kind="read", status=REFUSED, reason_code="backend_error"))
        if not isinstance(raw, str):
            return self._record(ClipboardResult(
                kind="read", status=REFUSED, reason_code="backend_invalid"))
        red = redact(raw, secrets=self._secrets)
        return self._record(ClipboardResult(
            kind="read", status=EXECUTED, reason_code="ok", verified=True,
            text_sha256=_digest(raw), text_len=len(raw),
            redactions=red.total, labels=dict(red.counts), text=red.text))

    def _dispatch(self, kind: str, digest: str, length: int, call) -> ClipboardResult:
        if self._backend is None:
            return self._record(ClipboardResult(
                kind=kind, status=PLANNED, reason_code="dry_run",
                text_sha256=digest, text_len=length))
        try:
            call()
        except ClipboardActionError as exc:
            return self._record(ClipboardResult(
                kind=kind, status=REFUSED, reason_code=exc.code,
                text_sha256=digest, text_len=length))
        except Exception:
            return self._record(ClipboardResult(
                kind=kind, status=REFUSED, reason_code="backend_error",
                text_sha256=digest, text_len=length))
        return self._record(ClipboardResult(
            kind=kind, status=EXECUTED, reason_code="ok", verified=True,
            text_sha256=digest, text_len=length))

    def write_text(self, text: str, approval_id: str = "") -> ClipboardResult:
        if not isinstance(text, str):
            raise ClipboardActionError("text must be a string")
        if not text:
            raise ClipboardActionError("text must not be empty")
        if len(text) > MAX_TEXT_CHARS:
            raise ClipboardActionError(f"text exceeds {MAX_TEXT_CHARS} characters")
        refused = self._gate(Action(kind="type", text=text), approval_id)
        if refused is not None:
            return self._record(refused)
        return self._dispatch("write", _digest(text), len(text),
                              lambda: self._backend.write_text(text))

    def notify(
        self, title: str, body: str = "", urgency: str = "normal",
        approval_id: str = "",
    ) -> ClipboardResult:
        clean_title = _clean_field(title, "title", MAX_TITLE_CHARS)
        if not clean_title:
            raise ClipboardActionError("title must not be empty")
        clean_body = _clean_field(body, "body", MAX_BODY_CHARS)
        if urgency not in URGENCIES:
            raise ClipboardActionError(f"urgency must be one of {', '.join(URGENCIES)}")
        digest = _digest(f"{clean_title}\n{clean_body}")
        refused = self._gate(Action(kind="say", text=f"{clean_title}: {clean_body}"),
                             approval_id)
        if refused is not None:
            return self._record(refused)
        return self._dispatch(
            "notify", digest, len(clean_title) + len(clean_body),
            lambda: self._backend.notify(clean_title, clean_body, urgency))
