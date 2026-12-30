# Live-device / live-desktop CI verification

`savvy.live_ci` (`savvy live-ci report`) turns live-gate evidence from one or
more platforms into a single verification bundle, offline with no OS probes.
It reads each platform's `report.json` (the JSON `savvy live-gate --live`
writes) and its `receipts.jsonl`, re-verifies the hash chain through
`savvy.receipts.verify`, binds the report checks record-for-record to that
chain, and emits a hash-chained verification receipt.

```bash
savvy live-ci report --dir collected --json --commit "$GITHUB_SHA" --run-id "$GITHUB_RUN_ID"
```

## What is checked

- Every required platform (`linux`, `macos`, `windows` by default, or
  `--require a,b,c`) has exactly one report; unexpected platforms fail.
- Each report is a passed live-gate report: non-empty checks with only
  `pass`/`fail`/`skip` statuses, at least one `pass`, no `fail`, and `passed: true`.
- Each report's receipts log exists (the original runner path or the file
  relocated beside `report.json` by an artifact download), its chain verifies
  with at least one record, and every `live_gate.check` record matches the
  report check (name, status, code, evidence), so a tampered report that flips
  a check to `pass` fails closed.
- The bundle records per-platform status, check counts, report and receipt
  SHA-256 digests, and the exact commit / run id / run URL digest when given.
- The bundle prints with `--json`, writes with `--out FILE`, and emits one
  `live_ci.platform` receipt per platform plus a `live_ci.summary` receipt in
  `<dir>/live-ci-receipts.jsonl`; any failure exits 1.

## CI wiring

`scripts/live_ci_verify.py` is the per-platform wrapper CI runs: Linux goes
through `scripts/linux_live_gate.sh` (Xvfb + D-Bus + AT-SPI), macOS and Windows
run `savvy.live_gate --live` directly, then the wrapper verifies its own
report into `live-ci-bundle.json` + `live-ci-receipts.jsonl`.
`.github/workflows/live-ci.yml` runs it on a three-OS matrix (`ubuntu-latest`
with Xvfb + imagemagick/scrot, `macos-latest`, `windows-latest`), uploads each
platform's evidence, and an aggregate job runs `savvy live-ci report` over the
collected artifacts, failing on any missing, failed or tampered platform. The
existing `acceptance-*.yml` workflows are unchanged. Tests: `tests/test_live_ci.py`.
