; OmniCore Windows Installer Script (Inno Setup 6)
; Compiles dist\OmniCore\* into dist\OmniCoreSetup.exe while preserving %LOCALAPPDATA%\OmniCore across upgrades.

#define MyAppName "OmniCore"
#define MyAppVersion "1.0.0"
#define MyAppPublisher "Team CodeCatalyst"
#define MyAppURL "https://omnicoreapi.onrender.com"
#define MyAppExeName "OmniCore.exe"

[Setup]
AppId={{8D6E7B90-4A3F-4E9B-8C7E-7F8B41F8E101}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
AllowNoIcons=yes
OutputDir=..\dist
OutputBaseFilename=OmniCoreSetup
SetupIconFile=omnicore.ico
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "..\dist\OmniCore\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"; IconIndex: 0
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"; IconIndex: 0; Tasks: desktopicon

[Registry]
; Register omnicore:// protocol per-user for Univo browser-to-desktop launch handoff
Root: HKCU; Subkey: "Software\Classes\omnicore"; ValueType: string; ValueName: ""; ValueData: "URL:OmniCore Protocol"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\omnicore"; ValueType: string; ValueName: "URL Protocol"; ValueData: ""
Root: HKCU; Subkey: "Software\Classes\omnicore\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExeName}"",0"
Root: HKCU; Subkey: "Software\Classes\omnicore\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExeName}"" ""%1"""

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent
