#Requires -Version 5.1
<#
.SYNOPSIS
    Captures the D1 demo asset: a PNG frame sequence and, when ffmpeg is
    available, a GIF.

.DESCRIPTION
    Grabs the primary screen with System.Drawing (CopyFromScreen) on a fixed
    cadence and writes deterministic frames frame_000.png, frame_001.png, ...
    into -OutDir, one summary line per frame with dimensions and byte size.
    When ffmpeg is on PATH and -NoGif is not set, the frames are assembled into
    -Gif; otherwise only the PNG sequence is kept and the skipped GIF step is
    reported - a GIF is never claimed unless it exists on disk.

    Guard: if the very first frame is a single colour (a locked or black
    screen), the script warns and stops instead of writing a useless asset.

    No external screenshot tool and no Python are needed for the frames; only
    the GIF step uses ffmpeg.

.PARAMETER Frames
    Number of screenshots to take. Default 12.

.PARAMETER IntervalMs
    Milliseconds between captures. Default 400 (2.5 fps in the GIF).

.PARAMETER OutDir
    Directory for the PNG sequence. Default runs/capture.

.PARAMETER Gif
    GIF output path. Default runs/demo-d1.gif.

.PARAMETER NoGif
    Capture frames only; never call ffmpeg.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts/capture_demo.ps1 -Frames 12 -IntervalMs 400 -OutDir runs/capture -Gif runs/demo-d1.gif
#>
param(
    [int]$Frames = 12,
    [int]$IntervalMs = 400,
    [string]$OutDir = "runs/capture",
    [string]$Gif = "runs/demo-d1.gif",
    [switch]$NoGif
)

$ErrorActionPreference = 'Stop'

if ($Frames -lt 1) { throw "-Frames must be at least 1, got $Frames" }
if ($IntervalMs -lt 1) { throw "-IntervalMs must be at least 1, got $IntervalMs" }

Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Windows.Forms

function Test-UniformBitmap {
    # True when every pixel of the bitmap has the same colour. A single-colour
    # frame means every row equals the first row, so hash the frame and hash
    # the first row repeated; equal hashes mean a uniform frame. This stays
    # exact without a per-pixel PowerShell loop.
    param([System.Drawing.Bitmap]$Bitmap)

    $rect = New-Object System.Drawing.Rectangle 0, 0, $Bitmap.Width, $Bitmap.Height
    $data = $Bitmap.LockBits($rect, [System.Drawing.Imaging.ImageLockMode]::ReadOnly, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
    try {
        $stride = $data.Stride
        $raw = New-Object byte[] ($stride * $Bitmap.Height)
        [System.Runtime.InteropServices.Marshal]::Copy($data.Scan0, $raw, 0, $raw.Length)
    }
    finally {
        $Bitmap.UnlockBits($data)
    }

    $oneRow = New-Object byte[] $stride
    [Array]::Copy($raw, 0, $oneRow, 0, $stride)
    $flat = New-Object byte[] $raw.Length
    for ($y = 0; $y -lt $Bitmap.Height; $y++) {
        [Array]::Copy($oneRow, 0, $flat, $y * $stride, $stride)
    }

    $md5 = [System.Security.Cryptography.MD5]::Create()
    try {
        $frameHash = [Convert]::ToBase64String($md5.ComputeHash($raw))
        $flatHash = [Convert]::ToBase64String($md5.ComputeHash($flat))
    }
    finally {
        $md5.Dispose()
    }
    return $frameHash -eq $flatHash
}

New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$bounds = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds

Write-Host 'Savvy demo capture'
Write-Host "  screen : $($bounds.Width)x$($bounds.Height)"
Write-Host "  frames : $Frames every $IntervalMs ms"
Write-Host "  out    : $OutDir"
Write-Host ''

$written = 0
for ($i = 0; $i -lt $Frames; $i++) {
    $bmp = New-Object System.Drawing.Bitmap $bounds.Width, $bounds.Height
    $graphics = [System.Drawing.Graphics]::FromImage($bmp)
    try {
        $graphics.CopyFromScreen($bounds.Location, [System.Drawing.Point]::Empty, $bounds.Size)
    }
    finally {
        $graphics.Dispose()
    }

    if ($i -eq 0 -and (Test-UniformBitmap -Bitmap $bmp)) {
        $shown = '{0}x{1}' -f $bmp.Width, $bmp.Height
        $bmp.Dispose()
        Write-Warning "first frame is a single colour ($shown): screen may be locked or blank - stopping without writing an asset"
        exit 1
    }

    $name = 'frame_{0:D3}.png' -f $i
    $path = Join-Path $OutDir $name
    $width = $bmp.Width
    $height = $bmp.Height
    $bmp.Save($path, [System.Drawing.Imaging.ImageFormat]::Png)
    $bmp.Dispose()
    $bytes = (Get-Item -LiteralPath $path).Length
    Write-Host ("  {0}  {1}x{2}  {3} bytes" -f $name, $width, $height, $bytes)
    $written++

    if ($i -lt $Frames - 1) {
        Start-Sleep -Milliseconds $IntervalMs
    }
}

Write-Host ''
$fps = [string]::Format([System.Globalization.CultureInfo]::InvariantCulture, '{0:0.###}', 1000.0 / $IntervalMs)
$ffmpeg = Get-Command ffmpeg -ErrorAction SilentlyContinue
$gifReason = $null
if ($NoGif) {
    $gifReason = '-NoGif was set'
}
elseif (-not $ffmpeg) {
    $gifReason = 'ffmpeg was not found on PATH'
}

if ($gifReason) {
    Write-Host "GIF skipped: $gifReason."
    Write-Host "Produced: $written PNG frames in $OutDir (frame_000.png ...)."
    Write-Host 'No GIF was written.'
    exit 0
}

$gifDir = Split-Path -Parent $Gif
if ($gifDir) {
    New-Item -ItemType Directory -Force -Path $gifDir | Out-Null
}
$inputPattern = Join-Path $OutDir 'frame_%03d.png'
# ffmpeg writes progress to stderr; under $ErrorActionPreference = 'Stop'
# PowerShell 5.1 would turn that into a terminating NativeCommandError, so
# relax it for the call and read the native exit code immediately.
$previous = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
try {
    $ffmpegOutput = & $ffmpeg.Source -y -framerate $fps -i $inputPattern -vf 'split[a][b];[a]palettegen[p];[b][p]paletteuse' -loop 0 $Gif 2>&1
    $ffmpegCode = $LASTEXITCODE
}
finally {
    $ErrorActionPreference = $previous
}
if ($ffmpegCode -ne 0 -or -not (Test-Path -LiteralPath $Gif)) {
    Write-Warning "ffmpeg did not produce $Gif (exit code $ffmpegCode)."
    Write-Host "Produced: $written PNG frames in $OutDir."
    Write-Host 'No GIF was written.'
    exit 1
}

$gifBytes = (Get-Item -LiteralPath $Gif).Length
Write-Host ("GIF written: {0} ({1} frames at {2} fps, {3} bytes)" -f $Gif, $written, $fps, $gifBytes)
exit 0
