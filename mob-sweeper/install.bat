@echo off
setlocal
cd /d "%~dp0"
rem Everything stays in this folder: Python, packages, downloads and temporary files.
if not exist .tmp mkdir .tmp
set "TEMP=%~dp0.tmp"
set "TMP=%~dp0.tmp"
set "PIP_NO_CACHE_DIR=1"
if exist .venv\Scripts\python.exe goto packages

rem The text recognition engine needs Python 3.10 to 3.14.
set "PY="
if exist .python\python.exe set "PY=.python\python.exe"
if not defined PY call :find
if defined PY goto makeenv

echo No compatible Python found. Downloading Python 3.13 from python.org into this folder...
powershell -NoProfile -Command "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol='Tls12'; $m = Invoke-RestMethod 'https://www.python.org/ftp/python/3.13.17/windows-3.13.17.json'; $v = $m.versions | Where-Object { $_.id -eq 'pythoncore-3.13-64' } | Select-Object -First 1; Invoke-WebRequest -UseBasicParsing $v.url -OutFile '.tmp\python.zip'; if ((Get-FileHash '.tmp\python.zip' -Algorithm SHA256).Hash -ne $v.hash.sha256) { throw 'The download does not match its checksum' }; Expand-Archive '.tmp\python.zip' '.python' -Force"
if errorlevel 1 goto nopython
if not exist .python\python.exe goto nopython
set "PY=.python\python.exe"

:makeenv
echo Using %PY%
%PY% -m venv .venv
if errorlevel 1 (echo Could not create the environment. & pause & exit /b 1)

:packages
.venv\Scripts\python -m pip install --upgrade pip
.venv\Scripts\python -m pip install -r requirements.txt
if errorlevel 1 (echo Install failed. & pause & exit /b 1)
if not exist config.json copy config.example.json config.json >nul
if exist ".tmp\python.zip" del /q ".tmp\python.zip"
echo.
echo Installed. Open your emulator and the game on the world map, then run check.bat.
echo Use settings.bat for the optional settings window or start.bat for headless mode.
pause
exit /b 0

:nopython
echo Could not get Python. Install 3.13 from https://www.python.org/downloads/ and run this again.
pause
exit /b 1

:find
for %%V in (3.13 3.14 3.12 3.11 3.10) do if not defined PY (
  py -%%V -c "import sys; sys.exit(0 if '%%V' == '%%d.%%d' %% sys.version_info[:2] else 1)" >nul 2>nul && set "PY=py -%%V"
)
if not defined PY python -c "import sys; sys.exit(0 if (3, 10) <= sys.version_info[:2] <= (3, 14) else 1)" >nul 2>nul && set "PY=python"
exit /b 0
