param(
    [Parameter(Mandatory = $true)][string]$OutputPath,
    [ValidateSet("", "x64", "arm64")][string]$Arch = ""
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Source = Join-Path $ScriptDir "main.cpp"
$OutDir = Split-Path -Parent $OutputPath
if ($OutDir) {
    New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
}

$rawHostArch = if ($env:PROCESSOR_ARCHITEW6432) {
    $env:PROCESSOR_ARCHITEW6432.ToUpperInvariant()
} elseif ($env:PROCESSOR_ARCHITECTURE) {
    $env:PROCESSOR_ARCHITECTURE.ToUpperInvariant()
} else {
    "AMD64"
}
$HostArch = if ($rawHostArch -eq "ARM64") { "arm64" } else { "x64" }
$TargetArch = if ($Arch) { $Arch } else { $HostArch }
$VcvarsArch = if ($HostArch -eq $TargetArch) {
    $TargetArch
} elseif ($HostArch -eq "x64" -and $TargetArch -eq "arm64") {
    "amd64_arm64"
} else {
    "arm64_amd64"
}

function Find-MsvcCl {
    if ($HostArch -eq $TargetArch) {
        $cl = Get-Command cl.exe -ErrorAction SilentlyContinue
        if ($cl) { return $cl.Source }
    }
    $vswhere = Join-Path ${env:ProgramFiles(x86)} "Microsoft Visual Studio\Installer\vswhere.exe"
    if (Test-Path $vswhere) {
        $vcComponent = if ($TargetArch -eq "arm64") { "Microsoft.VisualStudio.Component.VC.Tools.ARM64" } else { "Microsoft.VisualStudio.Component.VC.Tools.x86.x64" }
        $installPath = (& $vswhere -latest -products * -requires $vcComponent -property installationPath 2>$null | Select-Object -First 1)
        if ($installPath) {
            $vcvars = Join-Path $installPath "VC\Auxiliary\Build\vcvarsall.bat"
            if (Test-Path $vcvars) { return "VCVARS:$vcvars" }
        }
    }
    return $null
}

$msvc = Find-MsvcCl
if ($msvc) {
    $objPath = Join-Path $env:TEMP ("siada-dictation-helper-" + [guid]::NewGuid().ToString("N") + ".obj")
    try {
        if ($msvc.StartsWith("VCVARS:")) {
            $vcvars = $msvc.Substring(7)
            $cmdLine = "call `"$vcvars`" $VcvarsArch && cl /nologo /std:c++17 /O2 /MT /EHsc /Fo:`"$objPath`" `"$Source`" /Fe:`"$OutputPath`" user32.lib"
            & cmd.exe /d /s /c $cmdLine
        } else {
            & $msvc /nologo /std:c++17 /O2 /MT /EHsc "/Fo:$objPath" $Source "/Fe:$OutputPath" user32.lib
        }
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $OutputPath)) {
            throw "MSVC compilation failed for $Source"
        }
    } finally {
        if (Test-Path $objPath) { Remove-Item -Force $objPath -ErrorAction SilentlyContinue }
    }
    exit 0
}

$clang = Get-Command clang++.exe -ErrorAction SilentlyContinue
if ($clang) {
    $targetTriple = (& $clang.Source -dumpmachine 2>$null | Select-Object -First 1)
    if ($targetTriple -and $targetTriple -match "mingw|gnu") {
        $clangArgs = @("-std=c++17", "-O2", "-static", "-o", $OutputPath, $Source, "-luser32")
    } else {
        $clangArgs = @("-std=c++17", "-O2", "-fms-runtime-lib=static", "-o", $OutputPath, $Source, "-luser32")
    }
    & $clang.Source @clangArgs
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $OutputPath)) {
        throw "clang++ compilation failed for $Source"
    }
    exit 0
}

throw "No supported C++17 compiler found (install Visual Studio C++ Build Tools or LLVM clang++)."
