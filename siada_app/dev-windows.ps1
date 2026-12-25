param(
    [switch]$Rebuild
)

$ErrorActionPreference = "Stop"

$SourceDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $SourceDir
$BuildDir = Join-Path $SourceDir "build"
$AppDir = Join-Path $BuildDir "Siada Dev"
$AppExe = Join-Path $AppDir "Siada Dev.exe"

$Acp = $env:SIADA_APP_ACP_COMMAND
if (-not $Acp) {
    $poetryCmd = Get-Command poetry -ErrorAction SilentlyContinue
    if ($poetryCmd) {
        $venv = (& poetry -C $RepoRoot env info --path 2>$null | Select-Object -First 1)
        if ($venv) {
            foreach ($scriptName in @("siada-cli.exe", "siada-cli.cmd")) {
                $candidate = Join-Path $venv.Trim() "Scripts\$scriptName"
                if (Test-Path $candidate) {
                    $Acp = $candidate
                    break
                }
            }
        }
    }
}
if (-not $Acp -or -not [System.IO.Path]::IsPathRooted($Acp) -or -not (Test-Path $Acp)) {
    throw "Run 'poetry install --with dev', or set SIADA_APP_ACP_COMMAND to an absolute executable path."
}

New-Item -ItemType Directory -Force -Path $BuildDir | Out-Null
$needsBuild = $Rebuild -or -not (Test-Path $AppExe)
if ($needsBuild) {
    $prefix = $AppDir.TrimEnd("\") + "\"
    $running = @(Get-Process -ErrorAction SilentlyContinue | Where-Object {
        try { $_.Path -and $_.Path.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase) } catch { $false }
    })
    if ($running.Count -gt 0) {
        throw "Quit Siada Dev before rebuilding ($($running.Count) process(es) still running in $AppDir)."
    }
    $stageParent = Join-Path $BuildDir (".dev-stage-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
    $backupDir = Join-Path $BuildDir (".dev-backup-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
    New-Item -ItemType Directory -Force -Path $stageParent | Out-Null
    try {
        $buildArgs = @{
            AppName      = "Siada Dev"
            OutputParent = $stageParent
            Dev          = $true
            AcpCommand   = $Acp
        }
        if ($env:SIADA_APP_WIN_RUNTIME) { $buildArgs.RuntimeDir = $env:SIADA_APP_WIN_RUNTIME }
        if ($env:SIADA_APP_ASAR) { $buildArgs.Asar = $env:SIADA_APP_ASAR }
        & (Join-Path $SourceDir "build-windows.ps1") @buildArgs
        $stagedApp = Join-Path $stageParent "Siada Dev"
        if (Test-Path $AppDir) { Move-Item -Force $AppDir $backupDir }
        Move-Item -Force $stagedApp $AppDir
        if (Test-Path $backupDir) { Remove-Item -Recurse -Force $backupDir -ErrorAction SilentlyContinue }
    } catch {
        if ((Test-Path $backupDir) -and -not (Test-Path $AppDir)) {
            Move-Item -Force $backupDir $AppDir -ErrorAction SilentlyContinue
        }
        throw
    } finally {
        if (Test-Path $stageParent) { Remove-Item -Recurse -Force $stageParent -ErrorAction SilentlyContinue }
    }
}

Write-Host "Siada Dev: $AppExe"
Write-Host "Log: $(Join-Path $BuildDir 'siada-dev.log')"
$env:SIADA_APP_ACP_COMMAND = $Acp
Start-Process -FilePath $AppExe
