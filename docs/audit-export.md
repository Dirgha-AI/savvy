# Audit export — signed bundles, SIEM records and opt-in metrics

`savvy.audit_export` turns a verified receipt log (hash-chained JSONL from
`savvy.receipts`) into what an auditor or a SIEM needs:

- a **signed audit bundle** — the records, count, chain head, per-kind counts
  and a SHA-256 digest of the record list, signed with Ed25519 (optional);
- **SIEM records** — ECS-shaped JSON lines or CEF lines, one per receipt;
- **metrics** — Prometheus text exposition or a JSON snapshot, only when asked
  for (opt-in; no network call).

Every export verifies the source chain first and fails closed: a tampered or
malformed log is never exported, and a bundle that loses a record, breaks a
link, or carries the wrong key is rejected by `verify_bundle`.

## CLI

```bash
# Signed bundle (the signing seed comes from an env var, never argv).
export SAVVY_AUDIT_SIGNING_KEY=<64 hex chars>
savvy audit export --receipts receipts.jsonl --out bundle.json

# Verify offline with the public key (env or --public-key).
SAVVY_AUDIT_PUBLIC_KEY=<64 hex chars> savvy audit verify bundle.json

# SIEM streams. ECS-shaped JSON lines, or Common Event Format.
savvy audit export --receipts receipts.jsonl --format jsonl --out siem.jsonl
savvy audit export --receipts receipts.jsonl --format cef --out siem.cef

# Opt-in metrics.
savvy audit metrics --receipts receipts.jsonl                 # Prometheus text
savvy audit metrics --receipts receipts.jsonl --format json  # JSON snapshot
```

Exit codes: `0` ok, `1` verification failed / chain broken, `2` usage, key or
source error.

## Bundle shape

```json
{
  "schema": "savvy.audit.bundle.v1",
  "generated_at": "2026-12-30T00:00:00Z",
  "count": 3,
  "head": "<last record hash>",
  "kinds": {"decision": 3},
  "record_digest": "<sha256 of JCS(records)>",
  "records": [{"seq": 0, "prev": "GENESIS", "kind": "decision", "payload": {}, "hash": "..."}],
  "signature": {"alg": "Ed25519", "key_id": "ed25519:<sha256(pub)>", "value": "<128 hex>"}
}
```

The signature covers `b"savvy-audit-bundle-v1\x00" + canonical_jcs(body)` where
`body` is the bundle without `signature`. `key_id` is derived from the public
key the same way as receipt v1.

## Library

```python
from savvy.audit_export import (
    build_bundle, signer_from_seed, verify_bundle, siem_jsonl, siem_cef,
    metrics_snapshot, prometheus_text,
)

signer = signer_from_seed(bytes.fromhex(seed_hex))   # (pub, key_id, sign)
bundle = build_bundle("receipts.jsonl", signer=signer)
ok, message = verify_bundle(bundle, signer[0])

siem_jsonl(bundle["records"])            # ECS-shaped JSON lines
siem_cef(bundle["records"])              # CEF lines
prometheus_text(metrics_snapshot(bundle["records"]))
```

`verify_bundle` is fail-closed on: malformed bundle/schema, count mismatch,
seq gap, prev mismatch, canonical hash mismatch, head mismatch, record digest
mismatch, missing public key when signed, wrong `key_id`, malformed or
incorrect signature. An unsigned bundle verifies structurally with
`public_key=None` and reports `unsigned`.

## Metrics

| Metric | Type | Meaning |
|---|---|---|
| `savvy_receipts_total` | counter | receipts in the log |
| `savvy_receipts_by_kind{kind="..."}` | counter | receipts per kind |
| `savvy_receipts_chain_ok` | gauge | 1 when the chain verifies, else 0 |

Nothing is emitted unless the CLI or a caller asks for it.
