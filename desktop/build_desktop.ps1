# Build standalone OmniCore PC Desktop App (.exe + custom icon)
$ErrorActionPreference = "Stop"
$BackendDir = Split-Path -Parent $PSScriptRoot
Set-Location $BackendDir

Write-Host "1/3 Generating multi-size OmniCore icon..."
python desktop/make_icon.py

Write-Host "2/3 Building standalone desktop bundle via PyInstaller..."
pyinstaller --noconfirm --clean desktop/OmniCore.spec

Write-Host "3/3 Desktop bundle ready at: $BackendDir\dist\OmniCore\OmniCore.exe"
