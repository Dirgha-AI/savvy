# Live-device / live-desktop CI verification

`savvy.live_ci` (`savvy live-ci report`) turns live-gate evidence into one
verification bundle offline: it reads each platform's `report.json` and
`receipts.jsonl`, re-verifies the chain via `savvy.receipts.verify`, binds
every report check to the chain (including the receipt's platform), and emits
a hash-chained verification receipt.

```bash
savvy live-ci report --dir collected --json --commit "$GITHUB_SHA" --run-id "$GITHUB_RUN_ID"
```

## What is checked

- Every required platform (`linux`, `macos`, `windows` by default, or
  `--require a,b,c`) has exactly one report; unexpected platforms fail.
- Each report is a passed live-gate report: non-empty checks, only
  `pass`/`fail`/`skip`, at least one `pass`, no `fail`, `passed: true`, and
  exactly one trailing gate `receipts` check (`receipts_verified`).
- Each report's receipts log exists (the original runner path, including a
  Windows path, or the file relocated beside `report.json` by an artifact
  download), its chain verifies with at least one record, and every
  `live_gate.check` record matches a report check (name, status, code,
  evidence, platform). Flipping a check to `pass`, adding a fake `receipts`
  check, or relabelling the platform fails closed.
- The bundle records per-platform status, check counts, report and receipt
  SHA-256 digests, commit / run id / run URL digest when given, and emits one
  `live_ci.platform` receipt per platform plus a `live_ci.summary` receipt in
  `<dir>/live-ci-receipts.jsonl` (digests, statuses, public commit/run
  metadata; the run URL is stored only as a digest). It prints with `--json`,
  writes with `--out FILE`, and exits 1 on any failure.

## CI wiring

`scripts/live_ci_verify.py` is the per-platform wrapper: Linux uses
`scripts/linux_live_gate.sh` (Xvfb + D-Bus + AT-SPI), macOS and Windows run
`savvy.live_gate --live`, then it verifies its own report.
`.github/workflows/live-ci.yml` runs it on a three-OS matrix (`ubuntu-latest`
with Xvfb + imagemagick/scrot, `macos-latest`, `windows-latest`), uploads the
evidence, and an aggregate job runs `savvy live-ci report` over the collected
artifacts, failing on any missing, failed or tampered platform. Existing
`acceptance-*.yml` workflows are unchanged. Tests: `tests/test_live_ci.py`.
