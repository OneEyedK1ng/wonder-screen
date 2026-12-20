#define MyAppName "WonderScreen"
#define MyAppVersion "4.10"
#define MyAppPublisher "OneEyedK1ng"
#define MyAppURL "https://github.com/OneEyedK1ng/wonder-screen"
#define MyAppExeName "WonderScreen.exe"

[Setup]
AppId={{8D6B4F9E-3C1A-4D7E-9A2B-5F0D87AD70DB}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
LicenseFile=LICENSE
OutputDir=dist
OutputBaseFilename=WonderScreen-Setup
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "autostart"; Description: "Start WonderScreen with Windows (minimized to tray)"; GroupDescription: "Startup & TRCC:"
Name: "disabletrcc"; Description: "Disable official TRCC autostart (\TRCCAppStartup)"; GroupDescription: "Startup & TRCC:"

[Files]
Source: "dist\WonderScreen\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "Reset-Screen-USB.bat"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\Reset Screen USB"; Filename: "{app}\Reset-Screen-USB.bat"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "WonderScreen"; ValueData: """{app}\{#MyAppExeName}"" --minimized"; Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "taskkill.exe"; Parameters: "/F /IM TRCC.exe /IM USBLCD.exe /IM USBLCDNEW.exe"; Flags: runhidden; Tasks: disabletrcc
Filename: "schtasks.exe"; Parameters: "/Change /TN ""\TRCCAppStartup"" /DISABLE"; Flags: runhidden; Tasks: disabletrcc
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "taskkill.exe"; Parameters: "/F /IM WonderScreen.exe /IM USBLCDNEW.exe /T"; Flags: runhidden; RunOnceId: "KillWonderScreen"
