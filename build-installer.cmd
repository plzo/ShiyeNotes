@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0"
if errorlevel 1 exit /b 1
set "PYTHON=%~dp0local-only\venv\Scripts\python.exe"
if not exist "%PYTHON%" (
  >&2 echo ERROR: local-only\venv is missing. Prepare the Python environment and requirements.txt first.
  set "EXIT_CODE=1"
  goto finish
)
"%PYTHON%" -I -B "%~dp0scripts\build_windows.py" installer %*
set "EXIT_CODE=%ERRORLEVEL%"
:finish
if not "%EXIT_CODE%"=="0" >&2 echo Installer build failed. See the message above.
if not "%SHIYE_NO_PAUSE%"=="1" if "%~1"=="" pause
popd
exit /b %EXIT_CODE%
