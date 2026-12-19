#Requires -Version 5.1
<#
.SYNOPSIS
    Builds the Savvy Windows release artifact and its verification files.

.DESCRIPTION
    Produces, under dist\:
      savvy-<version>[-dirty]-windows-x64.exe      the release binary
      savvy-<version>[-dirty]-windows-x64.sha256   SHA-256 of the exe (sha256sum format)
      savvy-<version>[-dirty]-doctor.txt           output of `savvy doctor`

    The version comes from the [package] section of rust\Cargo.toml. A "-dirty"
    suffix is appended when the project has uncommitted changes (read-only git;
    git problems never fail the build). Exits non-zero on any failure.
#>
[CmdletBinding()]
param(
    [string]$RepoRoot
)

# $PSScriptRoot is not populated in param defaults under -File on Windows
# PowerShell 5.1, so resolve it in the body.
if (-not $RepoRoot) {
    $RepoRoot = Split-Path -Parent $PSScriptRoot
}

$ErrorActionPreference = 'Stop'

function Get-ProjectVersion {
    param([string]$CargoToml)
    $section = ''
    foreach ($line in Get-Content -LiteralPath $CargoToml) {
        if ($line -match '^\s*\[([^\]]+)\]\s*$') {
            $section = $Matches[1]
            continue
        }
        if ($section -eq 'package' -and $line -match '^\s*version\s*=\s*"([^"]+)"') {
            return $Matches[1]
        }
    }
    throw "Could not find [package] version in $CargoToml"
}

function Get-DirtySuffix {
    param([string]$RepoRoot)
    $suffix = ''
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        # This project shares its git repository with the surrounding workspace,
        # so scope the status pathspec to the project directory.
        $status = @(git -C $RepoRoot status --porcelain -- . 2>$null)
        if ($LASTEXITCODE -eq 0 -and $status.Count -gt 0) {
            $suffix = '-dirty'
        }
    }
    catch {
        # Git is optional: a missing or broken git never fails the build.
        $suffix = ''
    }
    finally {
        $ErrorActionPreference = $previous
    }
    return $suffix
}

function Invoke-Captured {
    param(
        [string]$FilePath,
        [string[]]$Arguments
    )
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = & $FilePath @Arguments 2>&1
        $code = $LASTEXITCODE
        return [pscustomobject]@{ Output = @($output); ExitCode = $code }
    }
    finally {
        $ErrorActionPreference = $previous
    }
}

try {
    $manifest = Join-Path $RepoRoot 'rust\Cargo.toml'
    $distDir = Join-Path $RepoRoot 'dist'

    if (-not (Test-Path -LiteralPath $manifest)) {
        throw "Cargo manifest not found: $manifest"
    }

    $version = Get-ProjectVersion -CargoToml $manifest
    $releaseVersion = "$version$(Get-DirtySuffix -RepoRoot $RepoRoot)"

    $exeName = "savvy-$releaseVersion-windows-x64.exe"
    $shaName = "savvy-$releaseVersion-windows-x64.sha256"
    $doctorName = "savvy-$releaseVersion-doctor.txt"

    Write-Host "Savvy release build"
    Write-Host "  project : $RepoRoot"
    Write-Host "  version : $releaseVersion"

    # 1. Build the release binary.
    & cargo build --release --manifest-path $manifest
    if ($LASTEXITCODE -ne 0) {
        throw "cargo build failed (exit code $LASTEXITCODE)"
    }

    $builtExe = Join-Path $RepoRoot 'rust\target\release\savvy.exe'
    if (-not (Test-Path -LiteralPath $builtExe)) {
        throw "Expected binary not found after build: $builtExe"
    }

    # 2. Stage the artifact (dist\ is gitignored; keep it self-ignoring too).
    New-Item -ItemType Directory -Force -Path $distDir | Out-Null
    $distGitignore = Join-Path $distDir '.gitignore'
    if (-not (Test-Path -LiteralPath $distGitignore)) {
        Set-Content -LiteralPath $distGitignore -Value @('*', '!.gitignore') -Encoding ASCII
    }

    $distExe = Join-Path $distDir $exeName
    $shaPath = Join-Path $distDir $shaName
    $doctorPath = Join-Path $distDir $doctorName
    Copy-Item -LiteralPath $builtExe -Destination $distExe -Force

    # 3. Checksum in sha256sum format: "<hash>  <filename>".
    $hash = (Get-FileHash -LiteralPath $distExe -Algorithm SHA256).Hash.ToLower()
    Set-Content -LiteralPath $shaPath -Value "$hash  $exeName" -Encoding ASCII

    # 4. Doctor evidence from the staged artifact itself.
    $doctor = Invoke-Captured -FilePath $distExe -Arguments @('doctor')
    Set-Content -LiteralPath $doctorPath -Value $doctor.Output -Encoding UTF8

    $size = (Get-Item -LiteralPath $distExe).Length

    Write-Host ''
    Write-Host 'Summary'
    Write-Host '-------'
    Write-Host "  version     : $releaseVersion"
    Write-Host "  artifact    : $exeName"
    Write-Host ("  size        : {0} bytes ({1:N2} MB)" -f $size, ($size / 1MB))
    Write-Host "  sha256      : $hash"
    Write-Host "  doctor exit : $($doctor.ExitCode)"
    Write-Host "  doctor log  : $doctorPath"
    Write-Host "  checksum    : $shaPath"

    if ($doctor.ExitCode -ne 0) {
        throw "savvy doctor failed with exit code $($doctor.ExitCode); artifact is not promotable"
    }

    Write-Host ''
    Write-Host 'Release artifacts ready in dist.'
    exit 0
}
catch {
    Write-Host ''
    Write-Host "BUILD FAILED: $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
