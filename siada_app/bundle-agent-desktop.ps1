param(
    [Parameter(Mandatory = $true)][string]$BuildDir,
    [Parameter(Mandatory = $true)][string]$ResourcesDir,
    [ValidateSet("", "x64", "arm64")][string]$Arch = ""
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$SourceDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Version = "1.3.1"
$SourceCommit = "b0b7277bea09b770ef9d1fb45aad667bc432cd57"
$ExpectedSha512 = "e6904a90591d07f54801645faa803c958a79fdf7a77f1507235e4f73893c367d8b98bc71a353e401bd162f2a649f2382733b88c2ecc5a7fad91c619ac0457e87"
$ExpectedLicenseSha256 = "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"
$RustRelease = "rustc-1.89.0-aarch64-apple-darwin"
$RustSha256 = "6d2cf6164bef00ff3d2c37ca0a0658ffb7c9c3178882a72d78e35abeba888860"

if (-not $Arch) {
    $rawArch = if ($env:PROCESSOR_ARCHITEW6432) {
        $env:PROCESSOR_ARCHITEW6432.ToUpperInvariant()
    } elseif ($env:PROCESSOR_ARCHITECTURE) {
        $env:PROCESSOR_ARCHITECTURE.ToUpperInvariant()
    } else {
        "AMD64"
    }
    $Arch = if ($rawArch -eq "ARM64") { "arm64" } else { "x64" }
}

$HelpersDir = Join-Path $ResourcesDir "helpers"
$LicensesDir = Join-Path $ResourcesDir "licenses\agent-desktop"
New-Item -ItemType Directory -Force -Path $BuildDir, $HelpersDir, $LicensesDir | Out-Null

$Archive = Join-Path $BuildDir "agent-desktop-$Version.tgz"
Write-Host "Fetching agent-desktop@$Version using the configured npm registry..."
& npm --prefix $SourceDir pack "agent-desktop@$Version" --ignore-scripts --pack-destination $BuildDir
if ($LASTEXITCODE -ne 0 -or -not (Test-Path $Archive)) {
    throw "Failed to fetch agent-desktop@$Version"
}

$ActualSha512 = (Get-FileHash -Algorithm SHA512 -Path $Archive).Hash.ToLowerInvariant()
if ($ActualSha512 -ne $ExpectedSha512) {
    throw "agent-desktop@$Version SHA-512 mismatch: expected $ExpectedSha512, got $ActualSha512"
}

$ExtractDir = Join-Path $BuildDir "agent-desktop-extract"
if (Test-Path $ExtractDir) { Remove-Item -Recurse -Force $ExtractDir }
New-Item -ItemType Directory -Force -Path $ExtractDir | Out-Null
$BinaryEntry = "package/bin/agent-desktop-win32-$Arch.exe"
& tar -xzf $Archive -C $ExtractDir $BinaryEntry
if ($LASTEXITCODE -ne 0) {
    throw "Failed to extract $BinaryEntry from $Archive"
}
$ExtractedBinary = Join-Path $ExtractDir ($BinaryEntry -replace "/", "\")
if (-not (Test-Path $ExtractedBinary)) {
    throw "Extracted binary not found: $ExtractedBinary"
}
Copy-Item -Force $ExtractedBinary (Join-Path $HelpersDir "agent-desktop.exe")

$LicensePath = Join-Path $LicensesDir "LICENSE"
$prevProgress = $ProgressPreference
try {
    $ProgressPreference = "SilentlyContinue"
    Invoke-WebRequest -UseBasicParsing -TimeoutSec 60 `
        -Uri "https://raw.githubusercontent.com/vercel-labs/agent-desktop/$SourceCommit/LICENSE" `
        -OutFile $LicensePath
} finally {
    $ProgressPreference = $prevProgress
}
$ActualLicenseSha256 = (Get-FileHash -Algorithm SHA256 -Path $LicensePath).Hash.ToLowerInvariant()
if ($ActualLicenseSha256 -ne $ExpectedLicenseSha256) {
    throw "agent-desktop LICENSE SHA-256 mismatch: expected $ExpectedLicenseSha256, got $ActualLicenseSha256"
}

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText(
    (Join-Path $LicensesDir "NOTICE"),
    "agent-desktop $Version`nhttps://github.com/vercel-labs/agent-desktop/tree/$SourceCommit`n",
    $utf8NoBom
)
Copy-Item -Force (Join-Path $SourceDir "licenses\agent-desktop-$Version.txt") `
    (Join-Path $LicensesDir "THIRD-PARTY-LICENSES.txt")

$RustDistServer = if ($env:RUSTUP_DIST_SERVER) { $env:RUSTUP_DIST_SERVER.TrimEnd("/") } else { "https://static.rust-lang.org" }
$RustCacheDir = Join-Path $env:LOCALAPPDATA "Siada\Caches\rust"
New-Item -ItemType Directory -Force -Path $RustCacheDir | Out-Null
$RustArchive = Join-Path $RustCacheDir "$RustRelease-$RustSha256.tar.xz"

$NeedDownload = $true
if (Test-Path $RustArchive) {
    $CachedSha = (Get-FileHash -Algorithm SHA256 -Path $RustArchive).Hash.ToLowerInvariant()
    if ($CachedSha -eq $RustSha256) {
        Write-Host "Using cached Rust license archive ($RustRelease)."
        $NeedDownload = $false
    }
}
if ($NeedDownload) {
    $RustTemp = Join-Path $RustCacheDir ".download-$([guid]::NewGuid().ToString('N')).tar.xz"
    $RustUrl = "$RustDistServer/dist/$RustRelease.tar.xz"
    $prevProgress = $ProgressPreference
    try {
        $ProgressPreference = "SilentlyContinue"
        Write-Host "Fetching Rust license archive ($RustRelease)..."
        # Prefer native curl.exe over PowerShell 5.1 Invoke-WebRequest for large (~80MB) downloads.
        $CurlExe = Get-Command curl.exe -ErrorAction SilentlyContinue
        if ($CurlExe) {
            & $CurlExe.Source -fsSL --retry 3 --retry-delay 5 --max-time 180 $RustUrl -o $RustTemp
            if ($LASTEXITCODE -ne 0) {
                throw "Failed to download $RustUrl (curl exit code $LASTEXITCODE)"
            }
        } else {
            Invoke-WebRequest -UseBasicParsing -TimeoutSec 120 -Uri $RustUrl -OutFile $RustTemp
        }
        $DownloadedSha = (Get-FileHash -Algorithm SHA256 -Path $RustTemp).Hash.ToLowerInvariant()
        if ($DownloadedSha -ne $RustSha256) {
            throw "Rust license archive SHA-256 mismatch: expected $RustSha256, got $DownloadedSha"
        }
        Move-Item -Force $RustTemp $RustArchive
    } finally {
        $ProgressPreference = $prevProgress
        if (Test-Path $RustTemp) { Remove-Item -Force $RustTemp -ErrorAction SilentlyContinue }
    }
}

$RustNoticesDir = Join-Path $LicensesDir "rust-1.89.0"
New-Item -ItemType Directory -Force -Path $RustNoticesDir | Out-Null
Write-Host "Extracting Rust license notices from $RustRelease..."
# Windows Server 2022's built-in bsdtar can hang on large multi-stream .tar.xz archives;
# prefer Python's built-in lzma/tarfile when available.
$PythonExe = Get-Command python.exe -ErrorAction SilentlyContinue
if (-not $PythonExe) { $PythonExe = Get-Command python -ErrorAction SilentlyContinue }
if ($PythonExe) {
    $ExtractScript = @'
import os, shutil, sys, tarfile
from pathlib import Path

archive_path, dest_dir, rust_release = sys.argv[1:4]
dest = Path(dest_dir)
file_target = f"{rust_release}/rustc/share/doc/rust/COPYRIGHT-library.html"
dir_prefix = f"{rust_release}/rustc/share/doc/rust/licenses/"
extracted = 0

with tarfile.open(archive_path, "r:xz") as tf:
    for member in tf:
        name = member.name.lstrip("./")
        if name == file_target and member.isfile():
            out = dest / "COPYRIGHT-library.html"
            with tf.extractfile(member) as src, out.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            extracted += 1
        elif name.startswith(dir_prefix):
            rel = name[len(dir_prefix):]
            if not rel or ".." in Path(rel).parts:
                continue
            out = dest / "licenses" / Path(*rel.split("/"))
            if member.isdir():
                out.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                out.parent.mkdir(parents=True, exist_ok=True)
                with tf.extractfile(member) as src, out.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                extracted += 1

if extracted == 0:
    raise SystemExit("No Rust license notices found in archive")
print(f"Extracted {extracted} Rust license notice files.")
'@
    $ExtractScript | & $PythonExe.Source - $RustArchive $RustNoticesDir $RustRelease
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to extract Rust license notices from $RustArchive using Python tarfile"
    }
} else {
    $TarExe = Join-Path $env:SystemRoot "System32\tar.exe"
    if (-not (Test-Path $TarExe)) { $TarExe = "tar" }
    & $TarExe -xf $RustArchive -C $RustNoticesDir --strip-components=5 `
        "$RustRelease/rustc/share/doc/rust/COPYRIGHT-library.html" `
        "$RustRelease/rustc/share/doc/rust/licenses"
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to extract Rust license notices from $RustArchive"
    }
}
