@echo off
chcp 65001 >nul
cd /d "%~dp0"
REM For developers: builds "iPhone Sync.exe" from the source code (one file, no Python needed to run it).
REM Users just download iPhone-Sync.exe from the GitHub Releases page.
set "PY="
where py >nul 2>nul && set "PY=py"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY (
  echo Python not found. Install it from https://www.python.org/downloads/ ^(tick "Add python.exe to PATH"^).
  pause
  exit /b 1
)
tasklist /FI "IMAGENAME eq iPhone Sync.exe" | find /I "iPhone Sync.exe" >nul && (
  echo iPhone Sync is still open. Close it first, then run this again.
  pause
  exit /b 1
)
echo Installing the build tools (the first time can take a few minutes)...
%PY% -m pip install --quiet --disable-pip-version-check -r requirements-dev.txt
if errorlevel 1 goto failed
echo Building iPhone Sync.exe (2-5 minutes, details in build_log.txt)...
%PY% -m PyInstaller --noconfirm --clean --log-level WARN --distpath dist --workpath build packaging\iphone_sync.spec > build_log.txt 2>&1
if errorlevel 1 goto failed
if not exist "dist\iPhone Sync.exe" (
  echo The build finished but dist\iPhone Sync.exe is not there. Windows Security may have removed it:
  echo open Windows Security, Virus ^& threat protection, Protection history.
  goto failed
)
copy /Y "dist\iPhone Sync.exe" "iPhone Sync.exe" >nul
if errorlevel 1 goto failed
echo.
echo Done: %~dp0iPhone Sync.exe
echo Tip: in the app, Settings, "Add to Desktop and Start menu".
pause
exit /b 0
:failed
echo.
echo The build failed. The details are in build_log.txt.
pause
exit /b 1
