# Releasing Savvy

This document covers building release artifacts, verifying them, tagging a release and
publishing to PyPI. Distribution details are in [docs/packaging.md](docs/packaging.md).

## 1. Pre-flight

- [ ] Python tests pass: `PYTHONPATH=src python -m unittest discover -s tests`
- [ ] Rust tests pass: `cargo test --manifest-path rust/Cargo.toml --locked`
- [ ] Clippy is clean: `cargo clippy --manifest-path rust/Cargo.toml -- -D warnings`
- [ ] Versions agree in `pyproject.toml` (`[project] version`), `rust/Cargo.toml`
      (`[package] version`) and `src/savvy/__init__.py` (`__version__`).
- [ ] `pyproject.toml` has `name = "dirgha-savvy"`.
- [ ] `CHANGELOG.md` has an entry for the version.
- [ ] The working tree is clean and committed.

## 2. Build the Windows executable

`scripts/build_release.ps1` builds the Rust release binary and its evidence. It runs on
Windows PowerShell 5.1 or later and needs no extra modules.

From the repository root:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build_release.ps1
```

Outputs land in `dist\` (gitignored, never committed):

| File | Contents |
|---|---|
| `savvy-<version>[-dirty]-windows-x64.exe` | `cargo build --release` binary |
| `savvy-<version>[-dirty]-windows-x64.sha256` | `<sha256>  <exe filename>` |
| `savvy-<version>[-dirty]-doctor.txt` | stdout/stderr of `savvy doctor` |

- `<version>` comes from `[package] version` in `rust/Cargo.toml`.
- `-dirty` is appended when the project has uncommitted changes. The check is a read-only
  `git status` scoped to the project; git problems never fail the build.
- The script exits non-zero if the build, copy, checksum or `doctor` step fails. The
  summary prints version, size, SHA-256 and the `doctor` exit code.

Verify the artifact:

```powershell
Get-FileHash dist\savvy-<version>-windows-x64.exe -Algorithm SHA256
& dist\savvy-<version>-windows-x64.exe doctor
```

The hash must match the first field of the `.sha256` file and `doctor` must exit 0. A
release candidate must be built from a clean tree so its name has no `-dirty` suffix.

## 3. Build Python distributions

With Python 3.11 or 3.12, from the same clean tree:

```bash
python -m pip install --upgrade build twine
python -m build
python -m twine check dist/*
```

This writes `dist/dirgha_savvy-<version>.tar.gz` and
`dist/dirgha_savvy-<version>-py3-none-any.whl`.

Install both in a throwaway virtual environment outside the repository and run the smoke
checks:

```bash
python -m venv /tmp/savvy-release-venv
/tmp/savvy-release-venv/bin/python -m pip install --no-deps dist/dirgha_savvy-<version>-py3-none-any.whl
cd /tmp
/tmp/savvy-release-venv/bin/savvy doctor
/tmp/savvy-release-venv/bin/python -m savvy.cli doctor
```

## 4. SBOM and checksums

Once the wheel, sdist and Windows executable are all in `dist/`:

```bash
python scripts/sbom.py --dist dist --out dist/sbom.cdx.json --checksums dist/SHA256SUMS
```

Check that every artifact you will attach is listed in `SHA256SUMS` and in the SBOM. The
script hashes artifacts named `savvy-*` or `dirgha_savvy-*`.

## 5. Tag and GitHub release

Only the maintainer publishes. After explicit approval:

```bash
git tag -a v<version> -m "savvy <version>"
git push origin v<version>
```

Create a GitHub release for the tag with notes from `CHANGELOG.md` and attach:

- `dirgha_savvy-<version>.tar.gz`
- `dirgha_savvy-<version>-py3-none-any.whl`
- `savvy-<version>-windows-x64.exe`
- `savvy-<version>-windows-x64.sha256`
- `savvy-<version>-doctor.txt`
- `sbom.cdx.json`
- `SHA256SUMS`

## 6. PyPI publishing

Publishing a GitHub release triggers `.github/workflows/publish-pypi.yml`. The workflow
builds sdist and wheel, runs `twine check`, and publishes through PyPI trusted publishing
(OIDC) in the GitHub environment `pypi`. No API token is stored in the repository.

The manual `workflow_dispatch` trigger runs the same jobs. Before the first publish,
confirm the PyPI trusted publisher points at `Dirgha-AI/savvy`, workflow
`publish-pypi.yml`, environment `pypi`, and that the `pypi` environment exists with any
required reviewers.

## 7. Promotion rule and current limits

- Only artifacts whose matching `-doctor.txt` is attached and exits 0 may be promoted. A
  failed or missing `doctor` run means the artifact stays in `dist\` and is not published.
- Windows x64 binary only; no Linux or macOS artifacts are built here.
- No code signing yet: the Windows executable is unsigned, so SmartScreen warns on first
  run. Signing needs a certificate and a signing step.
- Never force-push or move a published tag. Fix defects in a new patch release.
