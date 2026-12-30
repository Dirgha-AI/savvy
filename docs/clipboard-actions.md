# Clipboard and notification actions

`savvy.clipboard_actions` adds gate-routed clipboard read/write and desktop
notification actions. Nothing reaches the OS unless a backend is injected and
`SAVVY_LIVE=1` (or the CLI's `--live` flag) allows it; otherwise the result is
`planned` (dry run).

```python
from savvy.clipboard_actions import ClipboardActionSession, OsClipboardBackend

session = ClipboardActionSession(backend=OsClipboardBackend(allow_live=True))
read = session.read_text()                 # redacted before it leaves the call
session.write_text("Release notes ready")  # gate: typing action
session.notify("Build finished", "all green", urgency="normal")
```

## Behaviour

| Action | Gate class | Rules |
|---|---|---|
| `read_text()` | read | text redacted through `savvy.privacy` (`[EMAIL]`, `[CARD]`, `[SECRET]`, ...) before return |
| `write_text(text, approval_id="")` | `type` | credential text and hard rules `BLOCK`; `CONFIRM` returns `needs_approval` without an `approval_id`; max 100 000 chars, empty rejected |
| `notify(title, body="", urgency="normal", approval_id="")` | `say` | control characters stripped, title <= 120, body <= 512, urgency `low`/`normal`/`critical` |

Statuses: `executed`, `planned`, `needs_approval`, `refused`. The OS backend
uses argv lists, `shell=False`, a 10 s timeout, and fails closed when a tool is
missing or exits non-zero: Linux `xclip`/`xsel`/`wl-copy`/`wl-paste` +
`notify-send`; macOS `pbcopy`/`pbpaste` + `osascript`; Windows PowerShell
`Get-Clipboard`/`Set-Clipboard` + WinRT toast.

Each action appends one hash-chained `clipboard.action` receipt:
`action_kind`, `status`, `reason_code`, `verified`, `text_sha256`, `text_len`,
`redactions`, `redaction_labels` -- never raw text, title or body.

```bash
savvy clipboard read [--live] [--receipts FILE] [--json]
savvy clipboard write --text "hello" [--approval-id ID] [--live] [--receipts FILE] [--json]
savvy clipboard write --stdin --json
savvy clipboard notify --title "Done" --body "all green" [--urgency low|normal|critical] [--live] [--json]
```

Exit codes: `0` executed or planned, `1` refused/unavailable, `2` needs approval or invalid input.
