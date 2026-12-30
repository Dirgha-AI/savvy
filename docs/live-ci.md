# Live-device / live-desktop CI verification

`savvy.live_ci` (`savvy live-ci report`) turns the live-gate evidence from one
or more platforms into a single verification bundle, offline and with no OS
probes. It reads each platform's `report.json` (the JSON `savvy live-gate
--live` writes) and its `receipts.jsonl`, re-verifies the hash chain through
`savvy.receipts.verify`, and emits a hash-chained verification receipt.

```bash
savvy live-ci report --dir collected --json \
  --commit "$GITHUB_SHA" --run-id "$GITHUB_RUN_ID"
```

## What is checked

- Every required platform (`linux`, `macos`, `windows` by default, or
  `--require a,b,c`) has exactly one report.
- Each report is a passed live-gate report: non-empty checks with only
  `pass`/`fail`/`skip` statuses, at least one `pass`, no `fail`, and
  `passed: true`.
- Each report's receipts log exists (the original runner path or the file
  relocated beside `report.json` by an artifact download) and its chain
  verifies with at least one record.
- The bundle records per-platform status, check counts, report and receipt
  SHA-256 digests, and the exact commit / run id / run URL digest when given.

A missing platform, failed or malformed check, broken or tampered chain or
unexpected platform fails closed (exit 1). The bundle prints with `--json`,
writes with `--out FILE`, and one `live_ci.platform` receipt per platform plus
a `live_ci.summary` receipt record the verdict in `<dir>/live-ci-receipts.jsonl`.

## CI wiring

`scripts/live_ci_verify.py` is the per-platform wrapper CI runs: Linux goes
through `scripts/linux_live_gate.sh` (Xvfb + D-Bus + AT-SPI), macOS and Windows
run `savvy.live_gate --live` directly, then the wrapper verifies the
platform's own report into `live-ci-bundle.json` + `live-ci-receipts.jsonl`.
`.github/workflows/live-ci.yml` runs it on a three-OS matrix
(`ubuntu-latest` with Xvfb + imagemagick/scrot, `macos-latest`,
`windows-latest`), uploads each platform's evidence, and an aggregate job runs
`savvy live-ci report` over the collected artifacts, failing the workflow on
any missing, failed or tampered platform. The existing `acceptance-*.yml`
workflows are unchanged. Tests: `tests/test_live_ci.py`.
