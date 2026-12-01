@echo off
setlocal
cd /d "%~dp0"
if not exist "Alzahra-Student.exe" (
  echo Alzahra-Student.exe not found. Extract the complete Windows ZIP first.
  pause
  exit /b 1
)
start "" "Alzahra-Student.exe" --fresh-install
