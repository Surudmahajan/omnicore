# Create a Windows Desktop shortcut with the OmniCore icon
$BackendDir = Split-Path -Parent $PSScriptRoot
$ExePath = Join-Path $BackendDir "dist\OmniCore\OmniCore.exe"
$IconPath = Join-Path $BackendDir "desktop\omnicore.ico"
$Desktop = [Environment]::GetFolderPath("Desktop")
$ShortcutPath = Join-Path $Desktop "OmniCore.lnk"

if (-not (Test-Path $ExePath)) {
    Write-Error "Build OmniCore.exe first using desktop\build_desktop.ps1"
    exit 1
}

$WshShell = New-Object -ComObject WScript.Shell
$Shortcut = $WshShell.CreateShortcut($ShortcutPath)
$Shortcut.TargetPath = $ExePath
$Shortcut.WorkingDirectory = Split-Path $ExePath
$Shortcut.IconLocation = $IconPath
$Shortcut.Description = "OmniCore — Developer Data Infrastructure Platform"
$Shortcut.Save()

Write-Host "Desktop shortcut created: $ShortcutPath"
