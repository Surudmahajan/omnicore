# Build standalone OmniCore PC Desktop App (.exe + custom icon)
$ErrorActionPreference = "Stop"
$BackendDir = Split-Path -Parent $PSScriptRoot
Set-Location $BackendDir

$Python = if (Test-Path "$BackendDir\.venv\Scripts\python.exe") { "$BackendDir\.venv\Scripts\python.exe" } else { "python" }
$PyInstaller = if (Test-Path "$BackendDir\.venv\Scripts\pyinstaller.exe") { "$BackendDir\.venv\Scripts\pyinstaller.exe" } else { "pyinstaller" }

Write-Host "1/3 Generating multi-size OmniCore icon..."
& $Python desktop/make_icon.py

Write-Host "2/3 Building standalone desktop bundle via PyInstaller..."
& $PyInstaller --noconfirm --clean desktop/OmniCore.spec

Write-Host "3/3 Desktop bundle ready at: $BackendDir\dist\OmniCore\OmniCore.exe"
