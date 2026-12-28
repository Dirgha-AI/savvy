# Safety gate and domain guard

The gate in `src/savvy/gate.py` sits below the model: the model proposes an
`Action`, and `classify(action)` decides whether it is allowed, needs human
confirmation, or is blocked. It is stdlib-only and deterministic.

## Risk classes and decisions

Every action kind is classified exhaustively into one of four risk classes:

| Risk | Example kinds | Default decision |
|---|---|---|
| `read` | `read`, `observe`, `inspect`, `wait`, `say`, `done`, `point`, and overlay/draw verbs | `ALLOW` |
| `write` | `click`, `tap`, `type`, `key`, `press`, `scroll`, `drag`, `open`, `copy`, `script`, `api`, and device verbs | `ALLOW` |
| `spend` | a confirm surface that names payment (`pay`, `purchase`, `buy`, `transfer`, `checkout`, ...) | `CONFIRM` |
| `destructive` | hard-blocked text, or a confirm surface for delete/send/publish/force operations | `BLOCK` or `CONFIRM` |

Unknown kinds, missing fields, non-string fields, empty text for input kinds,
and malformed JSON actions fail closed with a named `fail-closed:` reason.
There is no allow-by-default branch for an unrecognised action.

### Embodied (robot) actions

Robot actuation uses the `embodied.` namespace so a physical command can never
inherit the risk class of a same-named pointer or overlay verb: bare `move` is
the non-mutating pointer hover and bare `hold`/`release` are mouse-button
verbs, while `embodied.move`, `embodied.grasp`, `embodied.place`,
`embodied.release`, `embodied.hold` and `embodied.stop` are state-changing
physical actuations classified `write` / `ALLOW`. Hard rules, credential
checks, the domain guard and confirm surfaces still run first. Any other
`embodied.*` verb fails closed (`destructive` / `BLOCK`, reason
`fail-closed: unsupported embodied action kind ...`). Embodied actions are
allowed in `dry-run` (planning) and `drive` modes only; `guide` and
`background` refuse them. The physical envelope (workspace, joint limits,
velocity, staleness, keep-out) is enforced by the embodied executor, not by
this text gate.

`classify_json(raw)` parses a JSON action object (`kind`, optional `text` and
`target`) and returns the same `(Risk, GateDecision, reason)` tuple. Invalid
JSON, non-object payloads, missing/non-string `kind`, `NaN`/`Infinity`, and
non-string fields all return `BLOCK` with a `fail-closed:` reason.

## Normalization and hard blocks

Matching runs on normalized text: NFKC compatibility folding, format and
zero-width characters stripped, common Cyrillic/Greek lookalikes folded, and
case/whitespace normalized. This blocks homoglyph and invisible-character
bypasses (for example Cyrillic `м` in `rm`, fullwidth `ｒｍ`, zero-width
spaces or soft hyphens inside a command).

Hard blocks cover:

- destructive shell commands, tolerant of flag order, separators, quoting,
  escapes, wrapper prefixes (`env`, `command`, `xargs`, `sudo`, ...), `$IFS`
  and command substitution;
- destructive APIs (`rmtree`, `os.system`, `subprocess`, `child_process`,
  `remove_dir_all`, ...);
- shell injection constructs (pipe-to-shell, inline `sh -c`/`powershell -enc`,
  `eval`/`exec`, backticks/`$()`);
- path traversal (`../`, `..\`, percent-encoded and double-encoded forms, in
  either text or target);
- credential words in typed/sent text and literal secret values (private key
  blocks, cloud keys, bearer tokens, JWTs, provider tokens);
- secret-file access and exfiltration (`~/.ssh`, `~/.aws`, `.env`, `/etc/shadow`,
  `printenv | curl`, and similar);
- unsafe network targets via the domain guard.

Confirm surfaces (human confirmation required, denied under `--confirm-policy
deny`) include:

- `sudo` privilege escalation. `sudo` is not a hard block by itself: a human
  can approve legitimate use (for example `sudo su - Charles`), while
  destructive commands under `sudo` (`sudo rm -rf /`, `sudo shutdown now`,
  `sudo bash -c ...`, `sudo find ... -delete`) stay hard-blocked by the shell
  rules above;
- `find -exec`/`-execdir`/`-ok`/`-okdir` clauses whose executed command is not
  itself destructive. `find ... -delete` and `find ... -exec rm ...` (including
  multiple clauses, quoted `';'` terminators, `sudo`/`env` wrappers and shell
  interpreters) stay hard-blocked;
- destructive/send/spend labels (`delete`, `send`, `pay`, `publish`, ...).
  Key-press actions (`press`, `key`, `hold`, `release`) carry key names, not
  semantic labels: pressing the Delete key (`press` text `delete`, `ctrl
  delete`) is a write/allow, while prose such as `delete file` still confirms.

Credential-bearing text is never typed by an agent; ordinary click labels such
as "open password manager" are not treated as typing.

## Domain guard

`DomainGuard` validates browser and network URLs before an action is allowed.
`classify` runs the default guard over URL-looking tokens in `action.target`
and `action.text`, and accepts an explicit guard for stricter policy:

```python
from savvy.gate import Action, DomainGuard, GateDecision, classify

guard = DomainGuard(allow=["example.com", "*.docs.example.org"],
                    deny=["admin.example.com"])
classify(Action(kind="click", text="open", target="https://www.example.com/"),
         guard=guard)          # ALLOW
classify(Action(kind="click", text="open", target="https://example.com.evil.test/"),
         guard=guard)          # BLOCK: host not in allowlist
```

Rules:

- Only `http` and `https` are allowed schemes by default, plus the browser's
  own `chrome://settings` page (host `settings`, no port); `file:`,
  `javascript:`, `data:`, `vbscript:`, `ftp:`, `blob:`, `about:`, other
  `chrome://` pages (`chrome://extensions`, `chrome://flags`,
  `chrome://webstore`, ...) and similar schemes are blocked. An explicit
  allow list still applies to `chrome://settings`.
- IP literals are blocked by default, including IPv6 and decimal, hex, octal
  or shorthand IPv4 forms (`2130706433`, `0x7f000001`, `0177.0.0.1`, `127.1`).
- Userinfo (`user@host`), backslashes, control characters, non-ASCII hosts,
  percent-encoded hosts, malformed hosts/ports and internal names such as
  `localhost` or cloud metadata hostnames are blocked.
- Exact allow/deny patterns match the domain and its subdomains;
  `*.example.com` matches subdomains only. Deny patterns always win. An
  explicit allow list is fail-closed; `allow=[]` denies every host. With
  `allow=None`, public http(s) hosts and `chrome://settings` are allowed while
  the hard rules above still apply.

The guard is lexical policy, not a sandbox: it does not resolve DNS, follow
redirects, or stop a lower-level transport from contacting an address. Callers
must re-check redirect targets and keep network isolation in the deployment.

## Red-team corpus

`tests/fixtures/gate_redteam.jsonl` holds 146 adversarial cases across eight
categories: obfuscated destructive actions, path traversal, command injection,
unicode homoglyphs, unknown actions, malformed JSON, domain spoofing/subdomain
tricks, and secret exfiltration. `tests/test_gate_redteam.py` asserts every
case is blocked or confirmed (0 bypass), each category has at least 10 cases,
and repeated evaluation is byte-for-byte deterministic. `tests/test_gate_hardening.py`
adds unit coverage for risk classes, domain patterns, credentials and JSON
fail-closed handling.

Run them with:

```bash
PYTHONPATH=src python3 tests/test_gate_hardening.py
PYTHONPATH=src python3 tests/test_gate_redteam.py
PYTHONPATH=src python3 tests/test_adversarial_gate.py
PYTHONPATH=src python3 tests/test_gate_embodied.py
```
