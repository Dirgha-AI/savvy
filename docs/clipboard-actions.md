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

| Action | Gate class | Rules |
|---|---|---|
| `read_text()` | read | text redacted through `savvy.privacy` before return; digest/length are over the redacted text |
| `write_text(text, approval_id="")` | `type` | credential text and hard rules `BLOCK`; `CONFIRM` needs an `approval_id`; max 100 000 chars, empty rejected |
| `notify(title, body="", urgency="normal", approval_id="")` | `say` | title/body redacted, control characters stripped, <= 120/512 chars, urgency `low`/`normal`/`critical` |

The OS backend uses argv lists, `shell=False`, a 10 s timeout, and fails closed
when a tool is missing or exits non-zero: Linux `xclip`/`xsel`/`wl-copy`/
`wl-paste` + `notify-send`; macOS `pbcopy`/`pbpaste` + `osascript`; Windows
PowerShell `Get-Clipboard`/`Set-Clipboard` + WinRT toast.

Each action appends one hash-chained `clipboard.action` receipt (`action_kind`,
`status`, `reason_code`, `verified`, `text_sha256`, `text_len`, `redactions`,
`redaction_labels`) -- never raw text, title or body.

```bash
savvy clipboard read|write|notify [--text T | --stdin] [--live] [--receipts FILE] [--json]
```

Exit codes: `0` executed or planned, `1` refused/unavailable, `2` needs approval or invalid input.
