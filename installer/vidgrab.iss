; vidgrab's Windows installer (Inno Setup 6). Build it with installer\build.ps1,
; which stages the files and passes AppVersion and SourceDir.
;
; Per-user, no admin rights: installs to %LOCALAPPDATA%\Programs\vidgrab. The
; setup program carries vidgrab's code and uv; at the end it runs setup.cmd,
; which downloads Python and the packages uv.lock names (about 300 MB) into the
; app folder, and ffmpeg if the PC has none. Downloads and settings live in
; %LOCALAPPDATA%\vidgrab and stay when vidgrab is uninstalled.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef SourceDir
  #define SourceDir "stage"
#endif

[Setup]
AppId={{8C5E2F4A-6B1D-4E7A-9C3F-2A1B5D7E9F10}
AppName=vidgrab
AppVersion={#AppVersion}
AppVerName=vidgrab {#AppVersion}
AppPublisher=nati2126
DefaultDirName={localappdata}\Programs\vidgrab
DisableProgramGroupPage=yes
DisableDirPage=auto
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir=output
OutputBaseFilename=vidgrab-setup-{#AppVersion}
SetupIconFile={#SourceDir}\vidgrab.ico
UninstallDisplayIcon={app}\vidgrab.ico
UninstallDisplayName=vidgrab
LicenseFile={#SourceDir}\LICENSE
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=no
; Setup's RedirectionGuard (on by default since Inno Setup 6.7) is inherited by
; setup.cmd and stops uv from using the folder links it makes for Python. It
; guards against privilege escalation; this installer never runs elevated.
RedirectionGuard=no

[Tasks]
Name: desktopicon; Description: "Put vidgrab on the &Desktop"
Name: autostart; Description: "&Start with Windows (waits quietly in the tray)"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{autoprograms}\vidgrab"; Filename: "{app}\.venv\Scripts\vidgrab-tray.exe"; WorkingDir: "{app}"; IconFilename: "{app}\vidgrab.ico"; Comment: "Download videos from any page"
Name: "{autodesktop}\vidgrab"; Filename: "{app}\.venv\Scripts\vidgrab-tray.exe"; WorkingDir: "{app}"; IconFilename: "{app}\vidgrab.ico"; Comment: "Download videos from any page"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "vidgrab"; ValueData: """{app}\.venv\Scripts\vidgrab-tray.exe"" --background"; Tasks: autostart

[Run]
Filename: "{app}\setup.cmd"; WorkingDir: "{app}"; StatusMsg: "Downloading Python and vidgrab's components (about 300 MB). This takes a few minutes…"; Flags: runhidden waituntilterminated
Filename: "{app}\.venv\Scripts\vidgrab-tray.exe"; WorkingDir: "{app}"; Description: "Open vidgrab"; Flags: postinstall nowait skipifsilent skipifdoesntexist

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/f /im vidgrab-tray.exe"; Flags: runhidden; RunOnceId: "StopVidgrab"

[UninstallDelete]
; Everything setup.cmd and vidgrab made in the app folder: Python, packages, cache.
Type: filesandordirs; Name: "{app}"

[Code]
procedure StopVidgrab();
var
  Code: Integer;
begin
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/f /im vidgrab-tray.exe', '', SW_HIDE, ewWaitUntilTerminated, Code);
  Sleep(1000);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  { An update replaces files a running vidgrab holds open. Its downloads
    resume when it starts again. }
  StopVidgrab();
  Result := '';
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if (CurStep = ssPostInstall) and not FileExists(ExpandConstant('{app}\setup-ok')) then
    SuppressibleMsgBox('vidgrab couldn''t finish setting up. This is usually the internet connection: ' +
           'check it, then run setup again.' + #13#10#13#10 +
           'Details are in ' + ExpandConstant('{app}\setup.log'), mbError, MB_OK, IDOK);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
  begin
    StopVidgrab();
    { "Start with Windows" may have been turned on from vidgrab's Settings. }
    RegDeleteValue(HKEY_CURRENT_USER, 'Software\Microsoft\Windows\CurrentVersion\Run', 'vidgrab');
  end;
end;
