"""``savvy totp`` CLI: generate and verify one-time codes from a local store.

The secret store is a 0600 JSON object mapping handles to base32 secrets
(``{"work-sso": "JBSWY3DPEHPK3PXP"}``), read from ``--secrets-file`` or
``$SAVVY_TOTP_SECRETS_FILE`` and defaulting to ``$SAVVY_HOME/totp.json``.
Secrets are never printed; only the short-lived code leaves the process.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .onboarding import default_home
from .totp import ALLOWED_DIGITS, ALGORITHMS, TotpError, TotpProvider

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2


class TotpCliError(Exception):
    code = "totp_cli_error"


class SecretsFileMissing(TotpCliError):
    code = "totp_secrets_file_missing"


class SecretsFileInsecure(TotpCliError):
    code = "totp_secrets_file_insecure"


class SecretsFileInvalid(TotpCliError):
    code = "totp_secrets_file_invalid"


def _posix_modes_enforced() -> bool:
    return os.name == "posix"


def secrets_path(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    env = os.environ.get("SAVVY_TOTP_SECRETS_FILE")
    if env:
        return Path(env)
    return default_home() / "totp.json"


def load_secrets(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise SecretsFileMissing(
            f"TOTP secret store not found: {path} "
            "(create a 0600 JSON object mapping handles to base32 secrets)")
    try:
        mode = path.stat().st_mode
    except OSError as exc:
        raise SecretsFileInvalid(f"cannot read TOTP secret store: {type(exc).__name__}") from None
    if _posix_modes_enforced() and mode & 0o077:
        # A POSIX mode check: on Windows os.stat() reports 0o666 for every file
        # and chmod only toggles the read-only bit; the store's directory ACL
        # (the user profile) is the boundary there.
        raise SecretsFileInsecure(
            f"TOTP secret store {path} must not be group/other readable (chmod 600)")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise SecretsFileInvalid(f"TOTP secret store {path} is not valid JSON") from None
    if not isinstance(data, dict):
        raise SecretsFileInvalid("TOTP secret store must be a JSON object of handle -> base32 secret")
    secrets: dict[str, str] = {}
    for handle, value in data.items():
        if not isinstance(handle, str) or not isinstance(value, str):
            raise SecretsFileInvalid("TOTP secret store values must be strings")
        secrets[handle] = value
    return secrets


def _provider(args: argparse.Namespace) -> TotpProvider:
    secrets = load_secrets(secrets_path(args.secrets_file))
    return TotpProvider(
        lambda handle: secrets.get(handle),
        digits=args.digits,
        period=args.period,
        algorithm=args.algorithm,
    )


def _error(code: str, message: str) -> None:
    print(json.dumps({"error": message, "code": code}, sort_keys=True),
          file=sys.stderr)


def _add_common(parser: argparse.ArgumentParser, *, suppress: bool = False) -> None:
    default = argparse.SUPPRESS if suppress else None
    parser.add_argument("--secrets-file", default=default,
                        help="0600 JSON store of handle -> base32 secret "
                             "(default: $SAVVY_TOTP_SECRETS_FILE or $SAVVY_HOME/totp.json)")
    parser.add_argument("--digits", type=int, choices=ALLOWED_DIGITS,
                        default=argparse.SUPPRESS if suppress else 6)
    parser.add_argument("--period", type=int,
                        default=argparse.SUPPRESS if suppress else 30,
                        help="seconds per code step (default 30)")
    parser.add_argument("--algorithm", choices=tuple(ALGORITHMS),
                        default=argparse.SUPPRESS if suppress else "sha1")
    parser.add_argument("--json", action="store_true", dest="json_output",
                        default=argparse.SUPPRESS if suppress else False,
                        help="print the result as JSON")


def _cmd_code(args: argparse.Namespace) -> int:
    provider = _provider(args)
    code = provider.code(args.handle)
    if args.json_output:
        print(json.dumps({
            "handle": code.handle,
            "code": code.value,
            "digits": code.digits,
            "period": code.period,
            "algorithm": provider.algorithm,
            "valid_until_ms": code.valid_until_ms,
        }, sort_keys=True))
    else:
        print(code.value)
    return EXIT_OK


def _cmd_verify(args: argparse.Namespace) -> int:
    provider = _provider(args)
    valid = provider.verify(args.handle, args.code, skew=args.skew)
    if args.json_output:
        print(json.dumps({"handle": args.handle, "valid": valid}, sort_keys=True))
    else:
        print("valid" if valid else "invalid")
    return EXIT_OK if valid else EXIT_FAIL


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="savvy totp",
        description="Generate or verify RFC 6238 one-time codes for a 2FA login.",
    )
    _add_common(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    code = sub.add_parser("code", help="print the current code for a handle")
    _add_common(code, suppress=True)
    code.add_argument("handle", help="secret handle in the TOTP secret store")
    code.set_defaults(func=_cmd_code)

    verify = sub.add_parser("verify", help="check a submitted code within the skew window")
    _add_common(verify, suppress=True)
    verify.add_argument("handle", help="secret handle in the TOTP secret store")
    verify.add_argument("code", help="submitted numeric code")
    verify.add_argument("--skew", type=int, default=1,
                        help="accept +/- this many time steps (default 1)")
    verify.set_defaults(func=_cmd_verify)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (TotpCliError, TotpError) as exc:
        _error(getattr(exc, "code", "totp_error"), str(exc))
        return EXIT_FAIL


if __name__ == "__main__":
    raise SystemExit(main())
