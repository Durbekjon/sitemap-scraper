; Inno Setup script: turns the built app folder into one installer .exe.
; The installed app needs nothing else on the PC (no Python, no admin rights).
#define AppName "Sitemap Scraper By Durbek & Bek"
#define AppVersion "1.0.0"

[Setup]
AppId={{6B0E2C0F-6C1D-4E6B-9B7E-5A0D7A3C51D2}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher=Durbek & Bek
DefaultDirName={autopf}\{#AppName}
DisableProgramGroupPage=yes
DisableDirPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=dist
OutputBaseFilename=SitemapScraper-Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayName={#AppName}
SetupIconFile=assets\icon.ico
UninstallDisplayIcon={app}\{#AppName}.exe
; close a running copy of the app so its files can be replaced
CloseApplications=force
RestartApplications=no

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; Flags: checkedonce

[Files]
Source: "dist\{#AppName}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppName}.exe"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppName}.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppName}.exe"; Description: "Open {#AppName}"; Flags: nowait postinstall skipifsilent

[Code]
// Restart Manager can miss the app's background processes, so also end any
// running copy by name before files are copied (and before uninstalling).
procedure KillRunningApp();
var
  Code: Integer;
begin
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /T /IM "{#AppName}.exe"', '',
       SW_HIDE, ewWaitUntilTerminated, Code);
  Sleep(500);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  KillRunningApp();
  Result := '';
end;

function InitializeUninstall(): Boolean;
begin
  KillRunningApp();
  Result := True;
end;
