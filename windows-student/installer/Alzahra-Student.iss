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
procedure CurStepChanged(CurStep: TSetupStep);
var
  ResultCode: Integer;
begin
  if CurStep = ssPostInstall then
  begin
    Exec(ExpandConstant('{cmd}'), '/C attrib +h "' + ExpandConstant('{app}\_internal') + '"', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  end;
end;
