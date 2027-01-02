param([switch]$SkipDesktopBuild)
# Build Windows Setup Installer (OmniCoreSetup.exe) via Inno Setup 6
$ErrorActionPreference = "Stop"
$BackendDir = Split-Path -Parent $PSScriptRoot
Set-Location $BackendDir

$ExePath = Join-Path $BackendDir "dist\OmniCore\OmniCore.exe"
if (-not $SkipDesktopBuild -or -not (Test-Path $ExePath)) {
    Write-Host "Building standalone desktop bundle via build_desktop.ps1..."
    & powershell -NoProfile -ExecutionPolicy Bypass -File "$PSScriptRoot\build_desktop.ps1"
}

$IsccCandidates = @(
    (Get-Command "ISCC.exe" -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue),
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    "$env:ProgramFiles\Inno Setup 6\ISCC.exe",
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
) | Where-Object { $_ -and (Test-Path $_) }

$Iscc = $IsccCandidates | Select-Object -First 1
if (-not $Iscc) {
    Write-Warning "Inno Setup 6 (ISCC.exe) is not installed on this PC."
    Write-Host "Install once via:  winget install -e --id JRSoftware.InnoSetup"
    Write-Host "Then re-run:       powershell -ExecutionPolicy Bypass -File .\desktop\build_installer.ps1"
    exit 1
}

Write-Host "Compiling Windows installer via $Iscc..."
& $Iscc "$PSScriptRoot\installer.iss"
Write-Host "Installer ready at: $BackendDir\dist\OmniCoreSetup.exe"
