# Live OSWorld provider

`savvy.osworld_live` (`savvy osworld live`) is the live side of the OSWorld
harness: `LiveOsWorldProvider` implements the `savvy.osworld.OsworldProvider`
reset / evaluate / execute seam against a real container or VM desktop through
an argv-only, `shell=False`, timeout-bounded runner over a `docker`, `podman`
or `ssh` transport prefix. Dry-run by default: every operation refuses with
`osworld_live_disabled` unless `--live` or `SAVVY_LIVE=1` is set.

```bash
savvy osworld live --target savvy-box --tasks tasks/        # dry run: print the argv plan
savvy osworld live --target savvy-box --tasks tasks/ --live \
    --action "pyautogui.click(10, 10)" --out out/ --json
```

## Phases

- **Transport**: `docker`/`podman` wrap a command as `[transport, "exec", target,
  *argv]`; `ssh` as `["ssh", "-o", "BatchMode=yes", target, shlex-quoted command]`.
  `target` is validated as one argv token. The runner is injectable
  (`run(argv, timeout=...) -> CommandResult`); a raise, bad return, non-zero
  exit or timeout fails closed.
- **Reset**: runs the provider's `reset_commands`, else the task `config`
  `execute` commands, else the documented container restore
  `docker restart <target>` (`podman restart`); `ssh` with no configured
  command fails closed (`osworld_reset_unconfigured`). Every command must exit 0.
- **Evaluate**: runs the evaluator script (`task.evaluator["script"]`, else
  `/tmp/osworld/evaluate.py`) with the task id, reads `result_path` (default
  `/tmp/osworld/result.txt`) with `cat`, and parses one finite float in
  `[0, 1]`; bad exits, missing or malformed output, NaN/inf and out-of-range
  scores fail closed (`osworld_evaluate_failed`, `osworld_evaluate_invalid`).
- **Execute**: parses one `pyautogui.*` call with `ast` (literals only) and
  dispatches through `savvy.os_input.LinuxInputAdapter` (`xdotool`) over the
  remote runner: `click`, `doubleClick`, `rightClick`, `moveTo`, `write`,
  `typewrite`, `press`, `hotkey`, `scroll`; anything else fails closed
  (`osworld_action_invalid`) before a command is sent.

## Receipts

With a `ReceiptLog` attached each phase appends a hash-only receipt:
`osworld.live.reset` (task digest, ok, exit, commands, duration),
`osworld.live.evaluate` (task digest, ok, passed, score, exit) and
`osworld.live.execute` (task digest, action SHA-256, ok, kind). Task payload
digests live in `provider.task_digests`; no screen, action text or secrets.

## CLI and tests

`savvy osworld live --target NAME --tasks PATH [--transport docker|podman|ssh]
[--out DIR] [--receipts FILE] [--evaluator PATH] [--result-path PATH]
[--timeout S] [--max-steps N] [--action ACTION ...] [--live] [--json]`.
Without `--live` it prints the argv plan per task and exits 0; with `--live` it
runs each task through `run_task` with the `--action` list as the agent script
(then `DONE`), writing the layout under `--out` and receipts to `--receipts`
(default `<out>/receipts.jsonl`); errors exit 2. `tests/test_osworld_live.py`
injects the runner and needs no docker or ssh.
