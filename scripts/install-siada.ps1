# Universal public installer for Siada on Windows (defaults to installing siada-cli only).
param(
    [string]$Version = "latest",
    [switch]$App,
    [switch]$Browser,
    [switch]$OnlyApp,
    [switch]$OnlyBrowser,
    [switch]$Force,
    [switch]$NoLaunch
)
$ErrorActionPreference = "Stop"

function Invoke-Checked {
    param([string]$Command, [string[]]$Arguments)
    & $Command @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Command failed with exit code $LASTEXITCODE" }
}

if ($Version -ne "latest" -and $Version -notmatch '^\d+\.\d+\.\d+((a|b|rc)\d+)?$') {
    throw "Invalid Siada version: $Version"
}

$InstallApp = $App.IsPresent -or $OnlyApp.IsPresent
$InstallBrowser = $Browser.IsPresent -or $OnlyBrowser.IsPresent
$InstallCli = -not ($OnlyApp.IsPresent -or $OnlyBrowser.IsPresent)

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    $LocalBin = Join-Path $env:USERPROFILE ".local\bin"
    $UvPath = Join-Path $LocalBin "uv.exe"
    if (-not (Test-Path $UvPath)) {
        & ([scriptblock]::Create((New-Object System.Net.WebClient).DownloadString("https://astral.sh/uv/install.ps1")))
    }
    $env:PATH = "$LocalBin;$env:PATH"
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { throw "uv installation failed." }
}

function Get-InstalledCliVersion {
    $lines = & uv tool list 2>$null
    if ($LASTEXITCODE -ne 0) { return $null }
    foreach ($line in $lines) {
        if ($line -match '^siada-cli\s+v(\S+)') {
            return $Matches[1]
        }
    }
    return $null
}

function Get-LatestPyPiVersion {
    try {
        $info = Invoke-RestMethod -Uri "https://pypi.org/pypi/siada-cli/json" -TimeoutSec 15
        return $info.info.version
    } catch {
        return $null
    }
}

$ToolBin = (& uv tool dir --bin).Trim()
if ($LASTEXITCODE -ne 0 -or -not $ToolBin) { throw "Cannot locate uv tool directory." }
$env:PATH = "$ToolBin;$env:PATH"

if ($InstallCli) {
    $CurrentVer = Get-InstalledCliVersion
    $CliExe = Join-Path $ToolBin "siada-cli.exe"
    $CliExists = ($null -ne $CurrentVer) -and (Test-Path $CliExe)
    $SkipCli = $false

    if (-not $Force.IsPresent -and $CliExists) {
        if ($Version -eq "latest") {
            $LatestVer = Get-LatestPyPiVersion
            if ($LatestVer -and ($CurrentVer -eq $LatestVer)) {
                Write-Host "siada-cli $CurrentVer is already up to date, skipping CLI reinstall."
                $SkipCli = $true
            } elseif (-not $LatestVer) {
                Invoke-Checked uv @("tool", "upgrade", "--python", "python3.12",
                    "--default-index", "https://pypi.org/simple", "siada-cli")
                $SkipCli = $true
            }
        } elseif ($CurrentVer -eq $Version) {
            Write-Host "siada-cli $CurrentVer is already installed, skipping CLI reinstall."
            $SkipCli = $true
        }
    }

    if (-not $SkipCli) {
        $Package = "siada-cli@latest"
        if ($Version -match '(a|b|rc)\d+$') {
            $Release = Invoke-RestMethod -Uri "https://test.pypi.org/pypi/siada-cli/$Version/json" -TimeoutSec 30
            $Package = ($Release.urls | Where-Object { $_.filename -like "*.whl" } | Select-Object -First 1).url
            if (-not $Package) { throw "TestPyPI wheel for siada-cli $Version was not found." }
        } elseif ($Version -ne "latest") {
            $Package = "siada-cli==$Version"
        }
        Invoke-Checked uv @("tool", "install", "--force", "--python", "python3.12", "--compile", "--with", "pip",
            "--default-index", "https://pypi.org/simple", $Package)
    }

    Invoke-Checked uv @("tool", "update-shell")
    $ToolBin = (& uv tool dir --bin).Trim()
    $env:PATH = "$ToolBin;$env:PATH"
}

if ($InstallApp) {
    $ToolDir = (& uv tool dir).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $ToolDir) { throw "Cannot locate uv tool directory." }
    $ToolPython = Join-Path $ToolDir "siada-cli\Scripts\python.exe"
    if (-not (Test-Path $ToolPython)) {
        throw "siada-cli environment not found in $ToolDir. Install siada-cli first (omit -OnlyApp)."
    }
    $AppArgs = @("-m", "siada.desktop_app")
    if ($Force.IsPresent) { $AppArgs += "--force" }
    if ($NoLaunch.IsPresent) { $AppArgs += "--no-launch" }
    Invoke-Checked $ToolPython $AppArgs
}

if ($InstallBrowser) {
    $BrowserInstaller = Join-Path $ToolBin "siada-browser.exe"
    if (-not (Test-Path $BrowserInstaller)) {
        throw "siada-browser.exe not found in $ToolBin. Install siada-cli first (omit -OnlyBrowser)."
    }
    Invoke-Checked $BrowserInstaller @("setup", "--no-wait", "--host", "127.0.0.1")
    Invoke-Checked $BrowserInstaller @("start")
    Write-Host "Siada browser service is ready."
}

if (-not $InstallApp -and -not $InstallBrowser) {
    Write-Host "siada-cli is ready. Run 'siada-cli' to start."
}
