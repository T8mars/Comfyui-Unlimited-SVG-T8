@echo off
setlocal
pushd "%~dp0.." || (
  echo Could not open the Unlimited-SVG installation directory. 1>&2
  exit /b 1
)
set "USVG_BOOTSTRAP_OFFLINE="
for %%A in (%*) do if /i "%%~A"=="--offline" set "USVG_BOOTSTRAP_OFFLINE=-Offline"
set "USVG_PY=%CD%\runtime\ComfyUI_windows_portable\python_embeded\python.exe"
set "USVG_BOOTSTRAP="
if not exist "%USVG_PY%" set "USVG_BOOTSTRAP=1"
if /i "%~1"=="launch" set "USVG_BOOTSTRAP=1"
if /i "%~1"=="probe" set "USVG_BOOTSTRAP=1"
if defined USVG_BOOTSTRAP (
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%CD%\portable\Install.ps1" %USVG_BOOTSTRAP_OFFLINE%
  if errorlevel 1 if not exist "%USVG_PY%" (
    popd
    exit /b 1
  )
)
"%USVG_PY%" -s "%CD%\portable\manager.py" %*
set "USVG_EXIT=%ERRORLEVEL%"
popd
exit /b %USVG_EXIT%
