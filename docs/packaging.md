# Packaging and distribution

Savvy is published to PyPI as **`dirgha-savvy`**. The import package and the console script
are both **`savvy`**. The plain name `savvy` on PyPI belongs to an unrelated package, so it
must not be used as the distribution name.

| Field | Value |
|---|---|
| PyPI distribution | `dirgha-savvy` |
| Import package | `savvy` |
| Console script | `savvy` (`savvy.cli:main`) |
| Python requirement | 3.11 or newer |
| Runtime dependencies | none (stdlib only) |
| Licence | Apache-2.0 |

## Build sdist and wheel

Build with Python 3.11 or 3.12 from a clean checkout:

```bash
python -m pip install --upgrade build twine
python -m build
python -m twine check dist/*
```

`python -m build` uses the `setuptools.build_meta` backend declared in `pyproject.toml` and
writes both `dist/dirgha_savvy-<version>.tar.gz` and
`dist/dirgha_savvy-<version>-py3-none-any.whl`. The wheel is pure Python
(`py3-none-any`) and contains the `savvy` package plus its dist-info metadata; tests,
datasets and the Rust crate are not included.

`twine check` must pass for both files before uploading.

## Clean-venv install and doctor

Create a throwaway virtual environment outside the repository and install the wheel:

```bash
python -m venv /tmp/savvy-venv
/tmp/savvy-venv/bin/python -m pip install --no-deps dist/dirgha_savvy-<version>-py3-none-any.whl
cd /tmp
/tmp/savvy-venv/bin/savvy doctor
/tmp/savvy-venv/bin/python -m savvy.cli doctor
/tmp/savvy-venv/bin/python -c "import savvy; print(savvy.__version__)"
```

Expected: only `pip` and `dirgha-savvy` are installed, `import savvy` works with no
third-party packages, and `doctor` reports the gate and receipt self-tests as passing
(optional tools such as Chrome, ffmpeg or voice packages may warn without failing).
Installing the sdist in a second clean venv is a useful extra check.

## SBOM and checksums

`scripts/sbom.py` emits a CycloneDX 1.5 JSON SBOM for built artifacts in `dist/` and can
write a `sha256sum`-compatible checksum file. It is stdlib-only: it reads `pyproject.toml`,
hashes artifacts in `dist/` whose names start with `savvy-` or `dirgha_savvy-` (wheel,
sdist, exe, zip; excluding `sbom.cdx.json` and `SHA256SUMS`), and lists declared optional
dependencies by extra. It does not sign anything.

```bash
python scripts/sbom.py --dist dist --out dist/sbom.cdx.json --checksums dist/SHA256SUMS
```

Run it after every artifact you intend to keep is in `dist/` (wheel, sdist and the Windows
executable from `scripts/build_release.ps1`). Verify a download with:

```bash
sha256sum -c SHA256SUMS
```

## Licence and SBOM audit

`scripts/license_audit.py` is the offline licence gate and the source of the
dependency SBOM, NOTICE attributions and CREDITS table. It reads declared
dependencies from `pyproject.toml`, `requirements*.txt`, `uv.lock` /
`poetry.lock` / `Pipfile.lock` (when present), `rust/Cargo.toml` and
`rust/Cargo.lock`, and fails closed when a dependency:

- has no recorded licence metadata,
- is linked under a strong-copyleft / source-available licence (AGPL, GPL,
  SSPL, BSL, Elastic), or
- is weak copyleft (LGPL) without a declared external process/D-Bus boundary.

```bash
python scripts/license_audit.py --root .
```

Exit codes are `0` clean, `1` policy violations and `2` unreadable or invalid
input. The same inventory can be written out deterministically:

```bash
python scripts/license_audit.py --root . \
  --report dist/license-audit.json \
  --sbom dist/licenses.cdx.json \
  --notice NOTICE --credits CREDITS.md
```

The CycloneDX 1.5 SBOM omits the timestamp unless `--timestamp` (or
`SOURCE_DATE_EPOCH`) is set, and its serial number is derived from the
inventory, so identical trees produce identical files. `--report` is the
machine-checkable JSON audit report (schema version 1) with per-dependency
licence, classification and linkage plus the violation list.

Licence overrides and weak-copyleft boundaries are declared in
`pyproject.toml`; an unlisted package is treated as missing metadata, not as
permissive:

```toml
[tool.license-audit.overrides]
some-package = "MIT"

[tool.license-audit.weak-copyleft-boundaries]
at-spi2-core = "external-dbus-boundary"
```

Approved boundaries are `external-process-boundary`, `external-dbus-boundary`
and `external-binary-boundary`. Regenerate `NOTICE` with the `--notice`
command above whenever a dependency is added or removed; CI runs the gate.

## PyPI trusted publishing

`.github/workflows/publish-pypi.yml` builds and publishes the distributions:

1. Triggered by a published GitHub release or manually via `workflow_dispatch`.
2. Job `build` checks out the repo, sets up Python 3.12, installs `build` and `twine`,
   runs `python -m build`, runs `python -m twine check dist/*` and uploads `dist/` as the
   `release-dists` artifact.
3. Job `publish` runs in the GitHub environment named `pypi` with `id-token: write`
   permission. It downloads the artifact and publishes through
   `pypa/gh-action-pypi-publish` using OIDC trusted publishing. There is no API token
   stored in the repository.

One-time setup before the first publish:

1. Register a trusted publisher on PyPI for project `dirgha-savvy`: owner `Dirgha-AI`,
   repository `savvy`, workflow `publish-pypi.yml`, environment `pypi`.
2. Create the `pypi` environment in the GitHub repository (optionally with required
   reviewers) so publication needs explicit approval.
3. Confirm `pyproject.toml` has `name = "dirgha-savvy"` and the version matches the tag.

## Release assets

A GitHub release for tag `v<version>` carries:

| Asset | Built by |
|---|---|
| `dirgha_savvy-<version>.tar.gz` | `python -m build` |
| `dirgha_savvy-<version>-py3-none-any.whl` | `python -m build` |
| `savvy-<version>-windows-x64.exe` | `scripts/build_release.ps1` |
| `savvy-<version>-windows-x64.sha256` | `scripts/build_release.ps1` |
| `savvy-<version>-doctor.txt` | `scripts/build_release.ps1` |
| `sbom.cdx.json` | `scripts/sbom.py` |
| `SHA256SUMS` | `scripts/sbom.py` |

Only artifacts whose matching `doctor` output is attached and passing should be promoted;
see [RELEASE.md](../RELEASE.md) for the build, tag and release sequence.

## Current limits

- **No code signing.** The Windows executable is unsigned and has no signing certificate,
  so SmartScreen warns on first run.
- **Windows x64 binary only.** No Linux or macOS binaries are built by
  `scripts/build_release.ps1`.
- **PyPI publication is pending.** The workflow and distribution name are prepared; the
  trusted publisher, a tagged release and maintainer approval are still needed.
- **Goods are not reproducible bit-for-bit.** Wheel and zip metadata carry build
  timestamps.
