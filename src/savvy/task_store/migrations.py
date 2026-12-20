"""Schema versioning for the task store.

There is exactly one schema version today and no in-place upgrade path. That is
deliberate: an unrecognised version means the file was written by a newer or
foreign build, which is corrupt state from this build's point of view. It fails
closed (quarantined) rather than being opened read-write or silently migrated,
because migrating forward would either drop columns or invent defaults for data
this build cannot interpret.

Adding a version means adding a migration function keyed by the version it
reads, then bumping ``SCHEMA_VERSION``; see ``MIGRATIONS`` below.
"""
from __future__ import annotations

import sqlite3
from typing import Callable, Mapping

from .errors import StoreCorruptError

SCHEMA_VERSION = "1"
SCHEMA_VERSION_KEY = "schema_version"
APPROVAL_SECRET_KEY = "approval_secret"
MIN_SECRET_BYTES = 16

# version -> callable(conn). Empty: version 1 is the only shipped schema.
MIGRATIONS: Mapping[str, Callable[[sqlite3.Connection], None]] = {}


def read_meta_rows(conn: sqlite3.Connection) -> dict[str, str]:
    """Return the whole ``meta`` key/value table as strings."""
    cursor = conn.execute("SELECT key, value FROM meta")
    try:
        return {str(row["key"]): str(row["value"]) for row in cursor.fetchall()}
    finally:
        cursor.close()


def write_initial_meta(conn: sqlite3.Connection, secret_hex: str) -> None:
    """Seed the version and approval secret inside the caller's transaction."""
    conn.executemany(
        "INSERT INTO meta (key, value) VALUES (?, ?)",
        [(SCHEMA_VERSION_KEY, SCHEMA_VERSION),
         (APPROVAL_SECRET_KEY, secret_hex)],
    )


def assert_supported_schema_version(meta: Mapping[str, str]) -> None:
    version = meta.get(SCHEMA_VERSION_KEY)
    if version != SCHEMA_VERSION:
        raise StoreCorruptError(f"unsupported schema version {version!r}")


def read_approval_secret(meta: Mapping[str, str]) -> bytes:
    """Decode the store's HMAC secret, refusing an unusable one.

    A short or malformed secret would make approval tokens forgeable, so this
    is a corruption, not a warning.
    """
    raw = meta.get(APPROVAL_SECRET_KEY, "")
    try:
        secret = bytes.fromhex(raw)
    except ValueError:
        raise StoreCorruptError("invalid approval secret") from None
    if len(secret) < MIN_SECRET_BYTES:
        raise StoreCorruptError("missing approval secret")
    return secret
