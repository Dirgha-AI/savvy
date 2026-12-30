# TOTP one-time codes for 2FA logins

`{{secret:name}}` in a plan resolves a static secret at the actuator boundary.
`{{totp:name}}` resolves a short-lived RFC 6238 code from a base32 secret the
same way, so a login step can carry a 2FA code without the model ever holding
the shared secret or the code in its history.

```python
from savvy.totp import TotpProvider, resolve_placeholders

def resolve(handle):           # your vault / secret store lookup
    return secrets.get(handle)  # base32 string, or None

provider = TotpProvider(resolve, digits=6, period=30, algorithm="sha1")
plan = resolve_placeholders("type {{totp:work-sso}} and press Enter", provider)
```

## Guarantees

- **Algorithms:** SHA-1, SHA-256, SHA-512; 6, 7 or 8 digits; period 30 s default.
  Verified against the RFC 6238 Appendix B vectors.
- **Verification:** `provider.verify(handle, code, at_ms, skew=1)` compares in
  constant time across +/- `skew` steps and returns `False` for non-digit input.
- **Redaction:** `OneTimeCode.__repr__`/`__str__` never include the code; the
  value is read with `.value` only at the dispatch point.
- **Fail closed:** an unknown handle (`totp_handle_unknown`), invalid base32
  (`invalid_totp_secret`) or malformed placeholder (`totp_placeholder_invalid`)
  raises a typed `TotpError`. A malformed `{{totp:...}}` is never left in the
  text for the model or the page to see.
- **No persistence:** the provider keeps no secret or code state; it resolves,
  computes and releases per call. Receipts carry neither value.

## CLI

`savvy totp` exposes the same provider from the terminal without printing the
shared secret. The secret store is a `0600` JSON object mapping handles to
base32 secrets, read from `--secrets-file` or `$SAVVY_TOTP_SECRETS_FILE` and
defaulting to `$SAVVY_HOME/totp.json`:

```sh
savvy totp code work-sso --secrets-file ~/.savvy/totp.json
# 482913
savvy totp verify work-sso 482913 --secrets-file ~/.savvy/totp.json --json
# {"handle": "work-sso", "valid": true}
```

A missing, group/world-readable or malformed store fails closed with a typed
code (`totp_secrets_file_missing`, `totp_secrets_file_insecure`,
`totp_secrets_file_invalid`), and `verify` exits 1 for an invalid code.

## Integration note

This module is the credential provider only. Wiring `{{totp:handle}}` into the
vault indirection path (`vault.py`) and auto-filling the code on a 2FA page
stays a separate, founder-gated change.
