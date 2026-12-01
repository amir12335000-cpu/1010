@echo off
chcp 65001 >nul
setlocal

echo بستن سرویس نسخه قبلی...
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$p=Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -and $_.CommandLine -match '--background-worker' -and (($_.Name -eq 'Alzahra-Student.exe') -or ($_.CommandLine -match 'student_app.py')) }; $p | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1

echo پاک‌سازی شناسه و ثبت‌نام قبلی و مجوز قبلی (صف فایل‌های ارسال‌نشده حفظ می‌شود)...
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$f=Join-Path $env:APPDATA 'AlzahraStudent\student.json'; if(Test-Path $f){ try { $c=Get-Content -Raw -Encoding UTF8 $f | ConvertFrom-Json; foreach($k in @('token','device_id','first_name','last_name','major','scan_consent','install_build_id')) { $c.PSObject.Properties.Remove($k) }; $json=$c | ConvertTo-Json -Depth 20; [System.IO.File]::WriteAllText($f,$json,(New-Object System.Text.UTF8Encoding($false))) } catch { Write-Host 'تنظیمات قبلی خوانده نشد؛ فایل دست‌نخورده ماند.' } }"

if not exist "%~dp0Alzahra-Student\Alzahra-Student.exe" (
  echo فایل اجرایی پیدا نشد. این فایل را کنار پوشه Alzahra-Student اجرا کنید.
  pause
  exit /b 1
)
start "" "%~dp0Alzahra-Student\Alzahra-Student.exe"
endlocal
