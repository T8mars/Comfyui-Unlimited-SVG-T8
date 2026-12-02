@echo off
setlocal
call "%~dp0portable\Run.cmd" launch %*
if errorlevel 1 pause
