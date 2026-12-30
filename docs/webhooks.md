# Signed webhook triggers

`savvy.webhooks` (`savvy webhook`) authenticates inbound webhook deliveries for
the unattended loop: HMAC-SHA256 over a canonical message, a replay window and
a durable idempotency store so a replayed or retried `event_id` never fires twice.

## Signed headers

Senders sign `"{timestamp_s}.{len(id)}:{id}.{len(type)}:{type}." + body` and send
`X-Savvy-Timestamp` (unix seconds, inside the default +/- 300 s window),
`X-Savvy-Signature: v1=<hex HMAC-SHA256>` (comma-separated values allow
rotation), `X-Savvy-Event-Id` (idempotency key, 1-128 chars of
`[A-Za-z0-9._:-]`) and optional `X-Savvy-Event-Type` (default `trigger`).
The receiver fails closed on order: body size (64 KiB default), headers,
timestamp format and replay window, constant-time signature compare, event
id/type syntax, JSON object payload, idempotency store. Codes include
`webhook_header_missing`, `webhook_stale`, `webhook_future`,
`webhook_signature_invalid`, `webhook_payload_invalid`, `webhook_replayed`.

## Dispatch and idempotency
`WebhookReceiver.handle(headers, body, run=callback)` claims the event id
before dispatch; a duplicate raises `webhook_replayed` and never calls the
callback again. A callback error is receipted (`outcome: "error"`, bounded
`error_code`) and the id stays claimed. With no callback it is a `dry_run`:
verified but not claimed. Claims persist in an atomic `0600` JSON store
(`~/.savvy/webhooks-seen.json` default) with bounded retention. Accepted
deliveries append a hash-only `webhook.delivery` receipt: event id hash, event
type, body SHA-256, timestamp, outcome and payload key count.

## CLI and loopback server
```bash
export SAVVY_WEBHOOK_SECRET=...        # never passed on the command line
savvy webhook sign --event-id evt-1 --body-file body.json
savvy webhook verify --headers-json '{...}' --body-file body.json
savvy webhook serve --port 8787        # loopback only: POST /webhook
```

`serve` binds `127.0.0.1` only and answers `202` accepted, `401` bad/missing
signature, `409` replayed, `413` too large, `400` invalid, `404` unknown path.
It runs deliveries as `dry_run`; wire a runner with `WebhookServer(receiver, runner=...)`.

