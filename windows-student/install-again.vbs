Option Explicit
Dim shell, fso, base, cleanup, exe
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
base = fso.GetParentFolderName(WScript.ScriptFullName)
cleanup = "$f=Join-Path $env:APPDATA 'AlzahraStudent\student.json'; if(Test-Path $f){ try { $c=Get-Content -Raw -Encoding UTF8 $f | ConvertFrom-Json; foreach($k in @('token','device_id','first_name','last_name','major','scan_consent','install_build_id')) { $c.PSObject.Properties.Remove($k) }; $json=$c | ConvertTo-Json -Depth 20; [System.IO.File]::WriteAllText($f,$json,(New-Object System.Text.UTF8Encoding($false))) } catch {} }"
shell.Run "powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -Command " & Chr(34) & cleanup & Chr(34), 0, True
exe = fso.BuildPath(base, "Alzahra-Student\Alzahra-Student.exe")
If fso.FileExists(exe) Then shell.Run Chr(34) & exe & Chr(34), 0, False
