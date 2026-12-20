"""Secret vault indirection: handles in plans/prompts, values only at actuation.

Plans, prompts, logs and receipts never carry a secret value. They carry a
handle placeholder such as ``{{secret:bank_password}}``. The vault holds the
value behind that handle together with the domain/app/target/action scope it
may be used in, and :class:`savvy.actuator.Actuator` resolves the placeholder
only at the actuator boundary -- after the gate, mode and verifier have allowed
the step, and only when the current scope matches the stored scope.

Stdlib-only. Two built-in implementations satisfy :class:`SecretVault`:

* :class:`InMemoryVault` -- process-local, values never written to disk.
* :class:`EncryptedFileVault` -- optional JSON file encrypted and authenticated
  with stdlib ``hashlib``/``hmac`` primitives (PBKDF2-SHA256 key derivation,
  HMAC-SHA256 counter-mode keystream, HMAC-SHA256 tag). It protects secrets at
  rest from casual reads; it is not a substitute for an OS keychain or audited
  cryptography.

Fail closed: an unknown or malformed handle, a missing vault, or a scope that
does not match the stored scope raises :class:`SecretVaultError` without ever
putting the secret value in the error message.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets as _secrets
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Protocol, runtime_checkable
from urllib.parse import urlsplit


class SecretVaultError(ValueError):
    """Base error for vault lookups; messages never contain secret values."""


class UnknownSecretError(SecretVaultError):
    """The handle is unknown or malformed (fail closed)."""


class SecretScopeError(SecretVaultError):
    """The secret exists but is not allowed for this domain/app/target/action."""


class VaultDecryptionError(SecretVaultError):
    """Wrong passphrase, tampered vault file, or malformed vault content."""


_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_PLACEHOLDER = re.compile(r"\{\{\s*secret:\s*([^}]*?)\s*\}\}", re.IGNORECASE)
_PLACEHOLDER_PREFIX = re.compile(r"\{\{\s*secret:", re.IGNORECASE)


def _clean_tuple(values: Iterable[str] | str | None) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, str):
        values = (values,)
    out: list[str] = []
    for value in values:
        if not isinstance(value, str):
            raise ValueError("scope entries must be strings")
        cleaned = value.strip()
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return tuple(out)


def _norm_domain(value: str) -> str:
    text = str(value).strip().lower()
    if not text:
        return ""
    if "://" in text:
        text = urlsplit(text).hostname or ""
    else:
        text = text.split("/", 1)[0]
        if text.count(":") == 1 and text.rsplit(":", 1)[1].isdigit():
            text = text.rsplit(":", 1)[0]
    return text.strip(".").rstrip(".")


def _norm(value: str) -> str:
    return str(value).strip().lower()


def _domain_matches(pattern: str, value: str) -> bool:
    allowed = _norm_domain(pattern)
    current = _norm_domain(value)
    if not allowed or not current:
        return False
    if allowed.startswith("*."):
        base = allowed[2:]
        return bool(base) and (current == base or current.endswith("." + base))
    return allowed == current


@dataclass(frozen=True)
class SecretScope:
    """Where an actuation step is happening: domain, app and target."""

    domain: str = ""
    app: str = ""
    target: str = ""

    @classmethod
    def coerce(cls, value: "SecretScope | Mapping[str, str] | None") -> "SecretScope":
        if value is None:
            return cls()
        if isinstance(value, cls):
            return value
        if isinstance(value, Mapping):
            unknown = set(value) - {"domain", "app", "target"}
            if unknown:
                raise ValueError(f"unknown secret scope fields: {sorted(unknown)}")
            return cls(
                domain=str(value.get("domain", "") or ""),
                app=str(value.get("app", "") or ""),
                target=str(value.get("target", "") or ""),
            )
        raise TypeError("scope must be a SecretScope, mapping or None")


@dataclass(frozen=True)
class SecretEntry:
    """One stored secret with its allowed scope and action verbs."""

    value: str
    domains: tuple[str, ...] = ()
    apps: tuple[str, ...] = ()
    targets: tuple[str, ...] = ()
    actions: tuple[str, ...] = ("type",)

    def allows(self, scope: SecretScope, action: str) -> bool:
        action_name = _norm(action)
        if not self.actions or action_name not in {_norm(a) for a in self.actions}:
            return False
        if self.domains:
            if not any(_domain_matches(pattern, scope.domain) for pattern in self.domains):
                return False
        if self.apps:
            current_app = _norm(scope.app)
            if not current_app or current_app not in {_norm(a) for a in self.apps}:
                return False
        if self.targets:
            current_target = _norm(scope.target)
            if not current_target or current_target not in {_norm(t) for t in self.targets}:
                return False
        return bool(self.domains or self.apps or self.targets)


def _build_entry(
    name: str,
    value: str,
    *,
    domains: Iterable[str] | str | None,
    apps: Iterable[str] | str | None,
    targets: Iterable[str] | str | None,
    actions: Iterable[str] | str | None,
) -> SecretEntry:
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError(
            "secret name must match [A-Za-z0-9][A-Za-z0-9_.-]*"
        )
    if not isinstance(value, str) or not value:
        raise ValueError("secret value must be a non-empty string")
    doms = _clean_tuple(domains)
    app_list = _clean_tuple(apps)
    target_list = _clean_tuple(targets)
    action_list = _clean_tuple(actions if actions is not None else ("type",))
    if not (doms or app_list or target_list):
        raise ValueError("secret must declare at least one domain, app or target scope")
    if not action_list:
        raise ValueError("secret must declare at least one allowed action")
    return SecretEntry(
        value=value,
        domains=doms,
        apps=app_list,
        targets=target_list,
        actions=action_list,
    )


@runtime_checkable
class SecretVault(Protocol):
    """Read-side contract: resolve a handle for one scope and action."""

    def names(self) -> tuple[str, ...]:
        ...  # pragma: no cover - protocol

    def resolve(
        self,
        name: str,
        *,
        scope: SecretScope | None = None,
        action: str = "",
    ) -> str:
        ...  # pragma: no cover - protocol


def _resolve_entry(
    entries: Mapping[str, SecretEntry],
    name: str,
    *,
    scope: SecretScope | Mapping[str, str] | None,
    action: str,
) -> str:
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise UnknownSecretError(f"unknown secret handle {name!r}")
    entry = entries.get(name)
    if entry is None:
        raise UnknownSecretError(f"unknown secret handle {name!r}")
    try:
        current = SecretScope.coerce(scope)
    except (TypeError, ValueError) as exc:
        raise SecretScopeError(f"secret {name!r} scope is invalid: {exc}") from exc
    if not entry.allows(current, action):
        raise SecretScopeError(
            f"secret {name!r} is not allowed for this domain/app/target/action"
        )
    return entry.value


class InMemoryVault:
    """Process-local vault; values live only in memory and never in repr."""

    def __init__(self) -> None:
        self._entries: dict[str, SecretEntry] = {}

    def put(
        self,
        name: str,
        value: str,
        *,
        domains: Iterable[str] | str | None = (),
        apps: Iterable[str] | str | None = (),
        targets: Iterable[str] | str | None = (),
        actions: Iterable[str] | str | None = ("type",),
    ) -> None:
        self._entries[name] = _build_entry(
            name, value, domains=domains, apps=apps, targets=targets, actions=actions
        )

    def remove(self, name: str) -> bool:
        return self._entries.pop(name, None) is not None

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._entries))

    def values(self) -> tuple[str, ...]:
        """Values for redaction helpers; never print or serialize this list."""
        return tuple(entry.value for entry in self._entries.values())

    def resolve(
        self,
        name: str,
        *,
        scope: SecretScope | Mapping[str, str] | None = None,
        action: str = "",
    ) -> str:
        return _resolve_entry(self._entries, name, scope=scope, action=action)

    def __repr__(self) -> str:
        return f"InMemoryVault(names={list(self.names())})"

    __str__ = __repr__


def _derive_keys(passphrase: bytes, salt: bytes, iterations: int) -> tuple[bytes, bytes]:
    master = hashlib.pbkdf2_hmac("sha256", passphrase, salt, iterations, dklen=32)
    enc_key = hmac.new(master, b"savvy-vault-enc", hashlib.sha256).digest()
    mac_key = hmac.new(master, b"savvy-vault-mac", hashlib.sha256).digest()
    return enc_key, mac_key


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    chunks: list[bytes] = []
    counter = 0
    remaining = length
    while remaining > 0:
        block = hmac.new(
            enc_key, nonce + counter.to_bytes(8, "big"), hashlib.sha256
        ).digest()
        chunks.append(block)
        remaining -= len(block)
        counter += 1
    return b"".join(chunks)[:length]


def _xor(data: bytes, stream: bytes) -> bytes:
    return bytes(a ^ b for a, b in zip(data, stream))


def _aad(name: str, entry: SecretEntry) -> bytes:
    return json.dumps(
        {
            "name": name,
            "domains": list(entry.domains),
            "apps": list(entry.apps),
            "targets": list(entry.targets),
            "actions": list(entry.actions),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


class EncryptedFileVault:
    """Optional file-backed vault encrypted with stdlib hashing/HMAC primitives."""

    VERSION = 1
    KDF = "pbkdf2-sha256"

    def __init__(
        self,
        path: str | os.PathLike[str],
        passphrase: str | bytes,
        *,
        iterations: int = 120_000,
    ) -> None:
        if isinstance(passphrase, str):
            passphrase_bytes = passphrase.encode("utf-8")
        elif isinstance(passphrase, (bytes, bytearray)):
            passphrase_bytes = bytes(passphrase)
        else:
            raise TypeError("passphrase must be str or bytes")
        if not passphrase_bytes:
            raise ValueError("passphrase must be non-empty")
        if not isinstance(iterations, int) or isinstance(iterations, bool) or iterations < 1:
            raise ValueError("iterations must be a positive integer")
        self.path = Path(path)
        self._passphrase = passphrase_bytes
        self._iterations = iterations
        self._salt = _secrets.token_bytes(16)
        self._entries: dict[str, SecretEntry] = {}
        if self.path.exists():
            self._load()
        else:
            self._save()

    def _load(self) -> None:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise VaultDecryptionError("vault file is unreadable or malformed") from exc
        if not isinstance(payload, dict):
            raise VaultDecryptionError("vault file is malformed")
        if payload.get("version") != self.VERSION or payload.get("kdf") != self.KDF:
            raise VaultDecryptionError("unsupported vault format")
        iterations = payload.get("iterations")
        salt_hex = payload.get("salt")
        entries = payload.get("entries")
        if (
            not isinstance(iterations, int)
            or isinstance(iterations, bool)
            or iterations < 1
            or not isinstance(salt_hex, str)
            or not isinstance(entries, dict)
        ):
            raise VaultDecryptionError("vault file is malformed")
        try:
            salt = bytes.fromhex(salt_hex)
        except ValueError as exc:
            raise VaultDecryptionError("vault file is malformed") from exc
        if not salt:
            raise VaultDecryptionError("vault file is malformed")
        enc_key, mac_key = _derive_keys(self._passphrase, salt, iterations)
        parsed: dict[str, SecretEntry] = {}
        for name, record in entries.items():
            if not isinstance(name, str) or not isinstance(record, dict):
                raise VaultDecryptionError("vault file is malformed")
            try:
                entry = SecretEntry(
                    value="",  # filled after authentication
                    domains=_clean_tuple(record.get("domains", ())),
                    apps=_clean_tuple(record.get("apps", ())),
                    targets=_clean_tuple(record.get("targets", ())),
                    actions=_clean_tuple(record.get("actions", ("type",))),
                )
                nonce = bytes.fromhex(record["nonce"])
                ciphertext = bytes.fromhex(record["ciphertext"])
                tag = bytes.fromhex(record["mac"])
            except (KeyError, TypeError, ValueError) as exc:
                raise VaultDecryptionError("vault file is malformed") from exc
            aad = _aad(name, entry)
            expected = hmac.new(
                mac_key, b"v1\0" + aad + b"\0" + nonce + ciphertext, hashlib.sha256
            ).digest()
            if not hmac.compare_digest(expected, tag):
                raise VaultDecryptionError("vault authentication failed")
            plaintext = _xor(ciphertext, _keystream(enc_key, nonce, len(ciphertext)))
            try:
                value = plaintext.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise VaultDecryptionError("vault authentication failed") from exc
            if not value:
                raise VaultDecryptionError("vault authentication failed")
            parsed[name] = SecretEntry(
                value=value,
                domains=entry.domains,
                apps=entry.apps,
                targets=entry.targets,
                actions=entry.actions,
            )
        self._salt = salt
        self._iterations = iterations
        self._entries = parsed

    def _save(self) -> None:
        enc_key, mac_key = _derive_keys(self._passphrase, self._salt, self._iterations)
        records: dict[str, dict] = {}
        for name in sorted(self._entries):
            entry = self._entries[name]
            nonce = _secrets.token_bytes(16)
            plaintext = entry.value.encode("utf-8")
            ciphertext = _xor(plaintext, _keystream(enc_key, nonce, len(plaintext)))
            aad = _aad(name, entry)
            tag = hmac.new(
                mac_key, b"v1\0" + aad + b"\0" + nonce + ciphertext, hashlib.sha256
            ).digest()
            records[name] = {
                "nonce": nonce.hex(),
                "ciphertext": ciphertext.hex(),
                "mac": tag.hex(),
                "domains": list(entry.domains),
                "apps": list(entry.apps),
                "targets": list(entry.targets),
                "actions": list(entry.actions),
            }
        payload = {
            "version": self.VERSION,
            "kdf": self.KDF,
            "iterations": self._iterations,
            "salt": self._salt.hex(),
            "entries": records,
        }
        data = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent)
        )
        try:
            os.chmod(tmp_name, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def put(
        self,
        name: str,
        value: str,
        *,
        domains: Iterable[str] | str | None = (),
        apps: Iterable[str] | str | None = (),
        targets: Iterable[str] | str | None = (),
        actions: Iterable[str] | str | None = ("type",),
    ) -> None:
        entry = _build_entry(
            name, value, domains=domains, apps=apps, targets=targets, actions=actions
        )
        previous = self._entries.get(name)
        self._entries[name] = entry
        try:
            self._save()
        except BaseException:
            if previous is None:
                self._entries.pop(name, None)
            else:
                self._entries[name] = previous
            raise

    def remove(self, name: str) -> bool:
        previous = self._entries.pop(name, None)
        if previous is None:
            return False
        try:
            self._save()
        except BaseException:
            self._entries[name] = previous
            raise
        return True

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._entries))

    def values(self) -> tuple[str, ...]:
        return tuple(entry.value for entry in self._entries.values())

    def resolve(
        self,
        name: str,
        *,
        scope: SecretScope | Mapping[str, str] | None = None,
        action: str = "",
    ) -> str:
        return _resolve_entry(self._entries, name, scope=scope, action=action)

    def __repr__(self) -> str:
        return f"EncryptedFileVault(path={str(self.path)!r}, names={list(self.names())})"

    __str__ = __repr__


def has_placeholder(text: str) -> bool:
    """True when ``text`` contains any ``{{secret:...}}`` placeholder prefix."""
    return isinstance(text, str) and bool(_PLACEHOLDER_PREFIX.search(text))


def placeholder_names(text: str) -> tuple[str, ...]:
    """Valid handle names referenced by ``text`` in order (duplicates kept)."""
    if not isinstance(text, str):
        return ()
    return tuple(match.group(1).strip() for match in _PLACEHOLDER.finditer(text))


def strip_placeholders(text: str) -> str:
    """Remove placeholder tokens, leaving surrounding literal text for gate checks."""
    if not isinstance(text, str):
        return ""
    return _PLACEHOLDER.sub("", text)


def mask_placeholders(text: str, replacement: str = "[SECRET]") -> str:
    """Replace every placeholder token with a redaction marker."""
    if not isinstance(text, str):
        return ""
    return _PLACEHOLDER.sub(replacement, text)


def resolve_text(
    text: str,
    vault: SecretVault | None,
    *,
    scope: SecretScope | Mapping[str, str] | None = None,
    action: str = "",
) -> str:
    """Resolve every ``{{secret:name}}`` placeholder in ``text`` at the boundary.

    Fails closed on a missing vault, a malformed token, an unknown handle or a
    scope/action mismatch. Raises :class:`SecretVaultError` without the value.
    """
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    if not has_placeholder(text):
        return text
    if vault is None:
        raise UnknownSecretError("secret placeholder requires a configured vault")

    def _replace(match: re.Match) -> str:
        name = match.group(1).strip()
        if not _NAME.fullmatch(name):
            raise UnknownSecretError(f"unknown secret handle {name!r}")
        return vault.resolve(name, scope=scope, action=action)

    resolved = _PLACEHOLDER.sub(_replace, text)
    if has_placeholder(resolved):
        raise SecretVaultError("malformed secret placeholder")
    return resolved


def scrub(text: str, secrets: object | None = None) -> str:
    """Scrub known secret values (vault or iterable) from text."""
    from .privacy import redact_for_model

    return redact_for_model(text, secrets=secrets)
