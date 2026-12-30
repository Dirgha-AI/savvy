# Disposable isolated desktop seat

`savvy.desktop_seat` (`savvy desktop-seat`) gives an agent its own throwaway
container desktop: Xvfb + D-Bus + AT-SPI + GTK + `xdotool`, built from
`docker/desktop/Dockerfile`. The seat runs the live acceptance gate against
itself and is force-removed afterwards, so nobody's real desktop is touched.

```bash
savvy desktop-seat                          # dry run: print the docker plan
savvy desktop-seat up --live --out /tmp/seat    # build -> create -> run -> destroy
savvy desktop-seat down --id <seat> --live      # force-remove a leftover seat
```

## Lifecycle and receipts

| Stage | Docker step |
|---|---|
| `build` | `docker build --tag savvy-desktop-seat:local --file docker/desktop/Dockerfile .` |
| `create` | `docker create --name savvy-seat-<id> --network none --cap-drop ALL --security-opt no-new-privileges --volume <out>:/out ...` |
| `run` | `docker start --attach savvy-seat-<id>` — the container runs `scripts/linux_live_gate.sh /out` |
| `destroy` | `docker rm --force savvy-seat-<id>` — always runs once the container was created, even when `run` fails |

Every stage is appended to a hash-chained receipt log
(`<out>/seat-receipts.jsonl`, exit code + output digest only) and the chain is
verified at the end. `<out>/report.json` and `<out>/receipts.jsonl` are the
live gate's own evidence from inside the seat; `<out>/seat.json` summarises the
lifecycle. The command exits non-zero unless every stage passed and the chain
verifies.

## Isolation

Each seat is network-less (`--network none`), capability-dropped
(`--cap-drop ALL`, `no-new-privileges`), and has its own Xvfb display inside
the container — it cannot fight the host display or another agent's seat. The
mounted output directory is made world-writable so the container writes its
evidence there without extra capabilities. Seat ids are validated
(`[a-z0-9-]`, max 32 chars) and every docker invocation is an argv vector,
never a shell string.

## CI

`.github/workflows/desktop-seat.yml` runs `savvy desktop-seat up --live` on
`ubuntu-latest` (on `main` and as a pull-request check for the seat paths)
and uploads the seat evidence directory as the `desktop-seat-evidence`
artifact. Tests: `tests/test_desktop_seat.py`.
