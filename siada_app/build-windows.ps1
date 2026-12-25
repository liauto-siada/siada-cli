param(
    [string]$RuntimeDir = "",
    [string]$Asar = "",
    [string]$AppName = "Siada",
    [string]$OutputParent = "",
    [switch]$Dev,
    [string]$AcpCommand = "",
    [ValidateSet("", "x64", "arm64")][string]$Arch = ""
)

$ErrorActionPreference = "Stop"

$SourceDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $SourceDir
if (-not $OutputParent) {
    $OutputParent = Join-Path $SourceDir "build"
}
$OutputDir = Join-Path $OutputParent $AppName
if (Test-Path $OutputDir) {
    throw "Existing app directory found at $OutputDir"
}

function Write-Utf8NoBom {
    param(
        [string]$Path,
        [string]$Content
    )
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Content, $utf8NoBom)
}

function Resolve-TargetArch {
    param([string]$RequestedArch)
    if ($RequestedArch) { return $RequestedArch }
    $rawArch = if ($env:PROCESSOR_ARCHITEW6432) {
        $env:PROCESSOR_ARCHITEW6432.ToUpperInvariant()
    } elseif ($env:PROCESSOR_ARCHITECTURE) {
        $env:PROCESSOR_ARCHITECTURE.ToUpperInvariant()
    } else {
        "AMD64"
    }
    if ($rawArch -eq "ARM64") { return "arm64" }
    return "x64"
}

function Resolve-WindowsRuntime {
    param(
        [string]$Requested,
        [string]$TargetArch
    )
    $candidate = if ($Requested) { $Requested } elseif ($env:SIADA_APP_WIN_RUNTIME) { $env:SIADA_APP_WIN_RUNTIME } else { "" }
    if ($candidate) {
        if ((Test-Path (Join-Path $candidate "electron.exe")) -or (Test-Path (Join-Path $candidate "Siada.exe"))) {
            return $candidate
        }
        throw "No runnable Electron/Siada runtime at $candidate"
    }
    $cacheRoot = Join-Path $env:LOCALAPPDATA "Siada\electron-runtime-$TargetArch"
    $cachedDist = Join-Path $cacheRoot "node_modules\electron\dist"
    if (-not (Test-Path (Join-Path $cachedDist "electron.exe"))) {
        New-Item -ItemType Directory -Force -Path $cacheRoot | Out-Null
        Write-Host "Installing cached Electron Windows runtime ($TargetArch) into $cacheRoot..."
        $prevArch = $env:npm_config_arch
        try {
            $env:npm_config_arch = $TargetArch
            & npm --prefix $cacheRoot install electron --no-audit --no-fund
        } finally {
            if ($null -eq $prevArch) { Remove-Item Env:npm_config_arch -ErrorAction SilentlyContinue }
            else { $env:npm_config_arch = $prevArch }
        }
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path (Join-Path $cachedDist "electron.exe"))) {
            throw "Failed to install Electron runtime into $cacheRoot"
        }
    }
    return $cachedDist
}

function Invoke-Rcedit {
    param(
        [string]$BuildDir,
        [string]$ExePath,
        [string]$IconPath,
        [string]$Version,
        [string]$ProductName
    )
    $rceditVersion = "4.0.1"
    $toolRoot = Join-Path $env:LOCALAPPDATA "Siada\tools\rcedit-$rceditVersion"
    $pkgDir = Join-Path $toolRoot "node_modules\rcedit"
    if (-not (Test-Path (Join-Path $pkgDir "package.json"))) {
        New-Item -ItemType Directory -Force -Path $toolRoot | Out-Null
        & npm --prefix $toolRoot install "rcedit@$rceditVersion" --no-audit --no-fund
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path (Join-Path $pkgDir "package.json"))) {
            throw "Failed to install rcedit@$rceditVersion into $toolRoot"
        }
    }
    $runnerPath = Join-Path $BuildDir "run-rcedit.cjs"
    $runnerCode = @'
const mod = require(process.argv[2]);
const rcedit = typeof mod === "function" ? mod : (mod.rcedit || mod.default);
if (typeof rcedit !== "function") {
  throw new Error("Unsupported rcedit module export");
}
const [exePath, iconPath, version, productName] = process.argv.slice(3);
Promise.resolve(rcedit(exePath, {
  icon: iconPath,
  "file-version": version,
  "product-version": version,
  "version-string": {
    ProductName: productName,
    FileDescription: productName,
  },
})).catch((err) => {
  console.error(err);
  process.exit(1);
});
'@
    Write-Utf8NoBom -Path $runnerPath -Content $runnerCode
    $maxAttempts = 5
    for ($attempt = 1; $attempt -le $maxAttempts; $attempt++) {
        & node $runnerPath $pkgDir $ExePath $IconPath $Version $ProductName
        if ($LASTEXITCODE -eq 0) { return }
        if ($attempt -eq $maxAttempts) {
            throw "rcedit failed while updating $ExePath metadata"
        }
        Write-Host "rcedit attempt $attempt/$maxAttempts failed (file may be locked by antivirus scan), retrying in 2s..."
        Start-Sleep -Seconds 2
    }
}

function New-IconFromPng {
    param(
        [string]$PngPath,
        [string]$IcoPath
    )
    Add-Type -AssemblyName System.Drawing
    $srcImage = [System.Drawing.Image]::FromFile($PngPath)
    try {
        $sizes = @(16, 32, 48, 256)
        $pngBuffers = @()
        foreach ($size in $sizes) {
            $bmp = New-Object System.Drawing.Bitmap($size, $size)
            try {
                $gfx = [System.Drawing.Graphics]::FromImage($bmp)
                try {
                    $gfx.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
                    $gfx.DrawImage($srcImage, 0, 0, $size, $size)
                } finally {
                    $gfx.Dispose()
                }
                $ms = New-Object System.IO.MemoryStream
                try {
                    $bmp.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png)
                    $pngBuffers += ,$ms.ToArray()
                } finally {
                    $ms.Dispose()
                }
            } finally {
                $bmp.Dispose()
            }
        }
        $fs = [System.IO.File]::Open($IcoPath, [System.IO.FileMode]::Create)
        $bw = New-Object System.IO.BinaryWriter($fs)
        try {
            $bw.Write([UInt16]0)
            $bw.Write([UInt16]1)
            $bw.Write([UInt16]$sizes.Count)
            $offset = 6 + 16 * $sizes.Count
            for ($i = 0; $i -lt $sizes.Count; $i++) {
                $dim = if ($sizes[$i] -ge 256) { 0 } else { $sizes[$i] }
                $bytes = $pngBuffers[$i]
                $bw.Write([Byte]$dim)
                $bw.Write([Byte]$dim)
                $bw.Write([Byte]0)
                $bw.Write([Byte]0)
                $bw.Write([UInt16]1)
                $bw.Write([UInt16]32)
                $bw.Write([UInt32]$bytes.Length)
                $bw.Write([UInt32]$offset)
                $offset += $bytes.Length
            }
            foreach ($bytes in $pngBuffers) {
                $bw.Write($bytes)
            }
        } finally {
            $bw.Dispose()
            $fs.Dispose()
        }
    } finally {
        $srcImage.Dispose()
    }
}

$TargetArch = Resolve-TargetArch -RequestedArch $Arch
$Runtime = Resolve-WindowsRuntime -Requested $RuntimeDir -TargetArch $TargetArch
$PackageJson = Get-Content -Raw -Path (Join-Path $SourceDir "package.json") | ConvertFrom-Json
$Version = [string]$PackageJson.version
New-Item -ItemType Directory -Force -Path $OutputParent | Out-Null
$BuildDir = Join-Path $OutputParent (".siada-app-build-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
New-Item -ItemType Directory -Force -Path $BuildDir | Out-Null

try {
    $StageApp = Join-Path $BuildDir $AppName
    $StageResources = Join-Path $StageApp "resources"
    $StageSource = Join-Path $BuildDir "source"
    New-Item -ItemType Directory -Force -Path $StageApp, $StageSource | Out-Null

    Get-ChildItem -Path $Runtime -Force | ForEach-Object {
        if ($_.Name -eq "resources") { return }
        Copy-Item -Recurse -Force $_.FullName (Join-Path $StageApp $_.Name)
    }
    New-Item -ItemType Directory -Force -Path $StageResources | Out-Null
    $RuntimeResources = Join-Path $Runtime "resources"
    if (Test-Path $RuntimeResources) {
        Get-ChildItem -Path $RuntimeResources -Force | ForEach-Object {
            if ($_.Name -in @("app.asar", "app.asar.unpacked", "default_app.asar", "helpers", "licenses")) { return }
            Copy-Item -Recurse -Force $_.FullName (Join-Path $StageResources $_.Name)
        }
    }

    $SourceExe = if (Test-Path (Join-Path $StageApp "electron.exe")) {
        Join-Path $StageApp "electron.exe"
    } elseif (Test-Path (Join-Path $StageApp "Siada.exe")) {
        Join-Path $StageApp "Siada.exe"
    } else {
        throw "No Electron executable found in runtime $Runtime"
    }
    $TargetExe = Join-Path $StageApp "$AppName.exe"
    if ($SourceExe -ne $TargetExe) {
        Move-Item -Force $SourceExe $TargetExe
    }

    $IconPath = Join-Path $BuildDir "siada.ico"
    New-IconFromPng -PngPath (Join-Path $SourceDir "siada-dock.png") -IcoPath $IconPath
    Invoke-Rcedit -BuildDir $BuildDir -ExePath $TargetExe -IconPath $IconPath -Version $Version -ProductName $AppName

    $BundleArgs = @{
        BuildDir     = $BuildDir
        ResourcesDir = $StageResources
        Arch         = $TargetArch
    }
    & (Join-Path $SourceDir "bundle-agent-desktop.ps1") @BundleArgs

    $WinDictationBuilder = Join-Path $SourceDir "dictation-helper-win\build-windows.ps1"
    if (Test-Path $WinDictationBuilder) {
        & $WinDictationBuilder -OutputPath (Join-Path $StageResources "helpers\siada-dictation-helper.exe") -Arch $TargetArch
    }

    if ($Dev) {
        Copy-Item -Force (Join-Path $SourceDir "dev-bootstrap.cjs") (Join-Path $StageSource "dev-bootstrap.cjs")
        Write-Utf8NoBom -Path (Join-Path $StageSource "dev-source.json") -Content (@{ source = $SourceDir; acpCommand = $AcpCommand } | ConvertTo-Json -Compress)
        Write-Utf8NoBom -Path (Join-Path $StageSource "package.json") -Content (@{
            name        = "siada-desktop-dev"
            productName = $AppName
            version     = $Version
            main        = "dev-bootstrap.cjs"
        } | ConvertTo-Json)
    } else {
        $MainFiles = @(
            "package.json", "main.cjs", "onboarding.cjs", "platform.cjs", "file-applications.cjs",
            "desktop-smoke.cjs", "task-dispatch.cjs", "task-window-preload.cjs",
            "settings-preload.cjs", "siada-task.py", "siada-journal.cjs",
            "journal-preload.bundle.cjs", "notch-chat.cjs", "dictation.cjs",
            "dictation-preload.cjs", "permission-guide.cjs", "permission-guide-preload.cjs",
            "voice-settings.cjs", "quick-note-window.cjs", "quick-note-preload.cjs", "siada-dock.png"
        )
        foreach ($fileName in $MainFiles) {
            Copy-Item -Force (Join-Path $SourceDir $fileName) (Join-Path $StageSource $fileName)
        }
        $StageRenderer = Join-Path $StageSource "renderer"
        $StageAssets = Join-Path $StageRenderer "assets"
        New-Item -ItemType Directory -Force -Path $StageRenderer, $StageAssets | Out-Null
        Copy-Item -Recurse -Force (Join-Path $SourceDir "renderer\*") $StageRenderer
        foreach ($asset in @("dsh-icons.js", "scrollbars.css", "siada-theme.css")) {
            Copy-Item -Force (Join-Path $RepoRoot "siada_ui\public\assets\$asset") (Join-Path $StageAssets $asset)
        }
        $Commit = try { (& git -C $SourceDir rev-parse --short HEAD 2>$null).Trim() } catch { "unknown" }
        $Branch = try { (& git -C $SourceDir rev-parse --abbrev-ref HEAD 2>$null).Trim() } catch { "unknown" }
        $BuiltAt = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
        Write-Utf8NoBom -Path (Join-Path $StageSource "build-info.json") -Content (@{
            version = $Version
            commit  = if ($Commit) { $Commit } else { "unknown" }
            branch  = if ($Branch) { $Branch } else { "unknown" }
            builtAt = $BuiltAt
        } | ConvertTo-Json)
    }

    $AsarOut = Join-Path $StageResources "app.asar"
    $AsarPackArgs = @("pack", $StageSource, $AsarOut)
    if (-not $Dev) {
        $AsarPackArgs += @("--unpack", "siada-task.py")
    }
    if ($Asar) {
        & $Asar @AsarPackArgs
    } else {
        & npm exec --yes --package=@electron/asar@4.3.4 -- asar @AsarPackArgs
    }
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $AsarOut)) {
        throw "Failed to pack $AsarOut"
    }

    New-Item -ItemType Directory -Force -Path $OutputParent | Out-Null
    Move-Item -Force $StageApp $OutputDir
    Write-Host "Built Windows app: $OutputDir"
} finally {
    if (Test-Path $BuildDir) {
        Remove-Item -Recurse -Force $BuildDir -ErrorAction SilentlyContinue
    }
}
