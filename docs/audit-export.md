# Audit export — signed bundles, SIEM records and opt-in metrics

`savvy.audit_export` turns a verified receipt log (hash-chained JSONL from
`savvy.receipts`) into what an auditor or a SIEM needs: a signed **audit
bundle**, **SIEM records** (ECS JSON lines or CEF), and **metrics** (Prometheus
text or a JSON snapshot, opt-in; no network call).

Every export verifies the source chain first and fails closed on tampered or
malformed logs (all formats, including the SIEM streams). A bundle that loses a
record, breaks a link, changes `kinds`, carries the wrong key or lacks the
public key for its signature is rejected by `verify_bundle`.

## CLI

```bash
export SAVVY_AUDIT_SIGNING_KEY=<64 hex chars>      # 32-byte Ed25519 seed, env only
savvy audit export --receipts receipts.jsonl --out bundle.json

SAVVY_AUDIT_PUBLIC_KEY=<64 hex chars> savvy audit verify bundle.json

savvy audit export --receipts receipts.jsonl --format jsonl --out siem.jsonl
savvy audit export --receipts receipts.jsonl --format cef --out siem.cef
savvy audit metrics --receipts receipts.jsonl                 # Prometheus text
savvy audit metrics --receipts receipts.jsonl --format json  # JSON snapshot
```

Exit codes: `0` ok, `1` verification failed / chain broken, `2` usage, key,
write or source error.

## Bundle shape

```json
{"schema": "savvy.audit.bundle.v1", "generated_at": "2026-12-30T00:00:00Z",
 "count": 3, "head": "<last record hash>", "kinds": {"decision": 3},
 "record_digest": "<sha256 of JCS(records)>", "records": [...],
 "signature": {"alg": "Ed25519", "key_id": "ed25519:<sha256(pub)>", "value": "<128 hex>"}}
```

The signature covers `b"savvy-audit-bundle-v1\x00" + canonical_jcs(body)` where
`body` is the bundle without `signature`. `key_id` is derived from the public
key as in receipt v1.

## Library

```python
from savvy.audit_export import (
    build_bundle, signer_from_seed, verify_bundle, siem_jsonl, siem_cef,
    metrics_snapshot, prometheus_text,
)

signer = signer_from_seed(bytes.fromhex(seed_hex))   # (pub, key_id, sign)
bundle = build_bundle("receipts.jsonl", signer=signer)
ok, message = verify_bundle(bundle, signer[0])
siem_cef(bundle["records"]); prometheus_text(metrics_snapshot(bundle["records"]))
```

## Metrics

`savvy_receipts_total` (counter), `savvy_receipts_by_kind{kind="..."}`
(counter), `savvy_receipts_chain_ok` (gauge, 1 when the chain verifies).
Nothing is emitted unless the CLI or a caller asks for it.
