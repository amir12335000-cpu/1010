#define MyAppName "Alzahra Student"
#define MyAppVersion "1.0.0"
#define MyAppExeName "Alzahra-Student.exe"

[Setup]
AppId={{D92A1B2C-4A11-4F3E-9D10-101010101001}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
DefaultDirName={localappdata}\Programs\Alzahra Student
DefaultGroupName=Alzahra Student
DisableProgramGroupPage=yes
OutputDir=..\..\dist
OutputBaseFilename=Alzahra-Student-Setup
Compression=lzma2
SolidCompression=yes
PrivilegesRequired=lowest
WizardStyle=modern
UninstallDisplayName=Alzahra Student
CloseApplications=yes
RestartApplications=no

[Files]
Source: "..\..\dist\Alzahra-Student\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userdesktop}\Alzahra Student"; Filename: "{app}\{#MyAppExeName}"
Name: "{autoprograms}\Alzahra Student"; Filename: "{app}\{#MyAppExeName}"

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "اجرای برنامه الزهرا"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "taskkill.exe"; Parameters: "/F /T /IM {#MyAppExeName}"; Flags: runhidden; RunOnceId: "StopAlzahra"

[UninstallDelete]
Type: filesandordirs; Name: "{app}"

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
begin
  Result := '';
  // Stop the previous app before replacing files locked by the running process.
  // A non-zero result is harmless when the app is not running.
  Exec(ExpandConstant('{sys}\\taskkill.exe'),
       '/F /T /IM {#MyAppExeName}',
       '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  ResultCode: Integer;
  DataDir: String;
begin
  if CurStep = ssInstall then
  begin
    // Every explicit install/reinstall starts a fresh local student session.
    // Keep the old server-side device/transfer history; only local identity,
    // pending queue and cached scan sections are reset.
    DataDir := ExpandConstant('{userappdata}\\AlzahraStudent');
    DeleteFile(DataDir + '\\student.json');
    DeleteFile(DataDir + '\\scan_sections.json');
    DeleteFile(DataDir + '\\outbox.json');
  end;

  if CurStep = ssPostInstall then
  begin
    Exec(ExpandConstant('{cmd}'), '/C attrib +h "' + ExpandConstant('{app}\\_internal') + '"', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  end;
end;
