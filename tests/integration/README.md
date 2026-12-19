# Integration tests

Contract tests that spawn the real release binary instead of mocking it.

## Build the binary first

From the repository root:

```bash
cargo build --release --manifest-path rust/Cargo.toml
```

`mcp_contract.py` uses `rust/target/release/savvy` (`savvy.exe` on Windows) by default.
Point it at another binary with `SAVVY_BIN`:

```bash
SAVVY_BIN=/path/to/savvy python -m unittest tests.integration.mcp_contract
```

If the binary is missing, the test is skipped with a message instead of failing.

## Run

From the repository root:

```bash
PYTHONPATH=src python -m unittest tests.integration.mcp_contract
```

PowerShell:

```powershell
$env:PYTHONPATH = "src"
python -m unittest tests.integration.mcp_contract
```

## What `mcp_contract.py` covers

It speaks newline-delimited JSON-RPC to `savvy mcp` over stdin/stdout and checks:

- `initialize` returns `protocolVersion`, `capabilities.tools`, and `serverInfo.name == "savvy"`.
- `tools/list` returns exactly the six tools `savvy_observe`, `savvy_plan`, `savvy_act`,
  `savvy_decide`, `savvy_stop` and `savvy_replay`; each has a description, and
  observe/plan/act/decide/replay have an object `inputSchema`.
- `tools/call` for every tool returns a text content result and only a dry-run message
  (nothing executes).
- An unknown method gets a JSON-RPC error or a documented no-op, and the server keeps
  serving the next request.
- The process exits 0 when stdin closes.
- A malformed JSON line does not crash the server; the next request is still answered.

Every request is read with a timeout (a reader thread feeds a queue), and `tearDown` always
terminates the child process.
