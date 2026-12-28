# Security — `savvy-twinsight`

## Credentials

- The runner reads an OpenRouter key from the caller or `OPENROUTER_API_KEY` only. It never reads a local credential store, auth file or database.
- Keys are never logged, written to predictions/manifests, or included in exception messages.
- No API keys, signing keys or audit keys are committed to this repository. `audit_key.json` is generated locally by `twinsight audit sample` and is git-ignored.

## Signing

- `twinsight certify --sign-key <pem>` signs with an Ed25519 PKCS8 PEM key supplied by the caller (`cryptography` is the optional `sign` extra).
- `--format evaluation-verdict` emits the integer-only `EVALUATION_VERDICT` envelope for Lokahi's witness adapter: canonical JSON (sorted keys, no whitespace, UTF-8), lowercase-hex Ed25519 signature over the unsigned object, raw public key and SHA-256 `keyId` in the signature entry. It is bounded evidence only and never an ALLOW decision.

## Reporting

Report suspected vulnerabilities through GitHub security advisories on `Dirgha-AI/savvy` (see the repository `SECURITY.md`). Do not open a public issue with exploit details.
