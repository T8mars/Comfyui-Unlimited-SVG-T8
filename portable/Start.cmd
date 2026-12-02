@echo off
setlocal
cd /d "%~dp0"
call "%~dp0portable\Run.cmd" launch %*
if errorlevel 1 pause
