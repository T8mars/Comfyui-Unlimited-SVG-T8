@echo off
setlocal
set "USVG_OUTPUT=%~dp0data\output"
if not exist "%USVG_OUTPUT%" mkdir "%USVG_OUTPUT%"
explorer.exe "%USVG_OUTPUT%"
