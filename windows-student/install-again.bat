@echo off
setlocal
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -Command "$f=Join-Path $env:APPDATA 'AlzahraStudent\student.json'; if(Test-Path $f){ try { $c=Get-Content -Raw -Encoding UTF8 $f | ConvertFrom-Json; foreach($k in @('token','device_id','first_name','last_name','major','scan_consent','install_build_id')) { $c.PSObject.Properties.Remove($k) }; $json=$c | ConvertTo-Json -Depth 20; [System.IO.File]::WriteAllText($f,$json,(New-Object System.Text.UTF8Encoding($false))) } catch {} }" >nul 2>&1
if exist "%~dp0start-hidden.vbs" (
  wscript.exe "%~dp0start-hidden.vbs"
) else if exist "%~dp0Alzahra-Student\Alzahra-Student.exe" (
  start "" "%~dp0Alzahra-Student\Alzahra-Student.exe"
)
endlocal
