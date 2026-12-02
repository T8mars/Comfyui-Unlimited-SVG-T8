@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0portable\Settings.ps1"
if errorlevel 1 pause
