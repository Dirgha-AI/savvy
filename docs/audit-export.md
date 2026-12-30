# Audit export — signed bundles, SIEM records and opt-in metrics (O-06/O-07)

`savvy.audit_export` turns a verified receipt log (hash-chained JSONL from
`savvy.receipts`) into what an auditor or a SIEM needs: a signed **audit
bundle**, **SIEM records** (ECS JSON lines or CEF), and **opt-in metrics**
(Prometheus text, a JSON snapshot or OTLP/JSON).

Every format computes the source-chain state from the receipt log. Bundle and
SIEM exports fail closed on tampered or malformed logs. Metrics retain
`chain_ok = 0` on a broken log and return a nonzero status; they never include
the underlying receipt payloads or hashes. A bundle that loses a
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
savvy audit metrics --receipts receipts.jsonl --format otlp  # OTLP/JSON on stdout

# Network I/O happens only with this explicit --otlp-endpoint flag.
savvy audit metrics --receipts receipts.jsonl --format otlp \
  --otlp-endpoint https://collector.example:4318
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
from savvy.telemetry import export_otlp, otlp_metrics

signer = signer_from_seed(bytes.fromhex(seed_hex))   # (pub, key_id, sign)
bundle = build_bundle("receipts.jsonl", signer=signer)
ok, message = verify_bundle(bundle, signer[0])
siem_cef(bundle["records"]); prometheus_text(metrics_snapshot(bundle["records"]))
```

## Metrics

`savvy_receipts_total` (counter), `savvy_receipts_by_kind{kind="..."}`
(counter), `savvy_receipts_chain_ok` (gauge, 1 when the chain verifies).
Nothing is emitted unless the CLI or a caller asks for it.

## OpenTelemetry — O-06

`--format otlp` produces an [OTLP/JSON](https://opentelemetry.io/docs/specs/otlp/#json-protobuf-encoding)
metrics request on stdout. `--otlp-endpoint` explicitly sends that request
once to `POST /v1/metrics`. The flag accepts either a collector base URL or a
full `/v1/metrics` URL over HTTP(S), for example `http://127.0.0.1:4318` or
`https://collector.example:4318/v1/metrics`. It does not read the OTel
environment, so an ambient `OTEL_EXPORTER_OTLP_ENDPOINT` cannot enable egress.

The wire body carries the three aggregate metrics above, `service.name`,
`service.version` and the observation timestamp. The only data-point label is
the existing normalized `kind` label. No receipt JSON, hash, instruction,
session/job ID, screenshot, image, or credentials enter the payload. The CLI
acknowledgement adds `chain_ok`, not the receipt source or chain head. The
snapshot and all kind counts must agree; invalid input and more than 1024 kind
series fail before a request. Numbers are encoded as OTLP JSON int64 strings.

The Python API consumes only the aggregate snapshot:

```python
snapshot = metrics_snapshot(load_records("receipts.jsonl"))
payload = otlp_metrics(snapshot, service_name="computer-use")
result = export_otlp(snapshot, "https://collector.example:4318", timeout_s=5)
```

The standard-library transport has a bounded 0.1–60 second timeout, disables
ambient proxy configuration and redirect following, and uses the platform TLS
certificate validation for HTTPS. There are no retries, per-request custom
headers, or cross-process accumulation state. Exactly one HTTP request is
attempted per explicit export. Success requires HTTP 200 and no rejected points
or partial-success error. Redirects, malformed/oversized responses, partial
acceptance, timeouts, and transport errors produce a typed `TelemetryError`
and a nonzero CLI exit without printing collector free text.

These counters are cumulative for the selected receipt log, not continuously
sampled process runtime metrics. If the log is truncated or the selected log
changes, the collector sees a reset. Snapshots omit `startTimeUnixNano`
because the log's observation start is not recorded. A broken chain is
reported as `chain_ok = 0`; a POST may be acknowledged by the collector while
the CLI still exits 1 to signal damaged evidence. No persistence service,
periodic exporter, tracing, or logs pipeline is installed by this opt-in
command. Prometheus remains the stdout-only default.
