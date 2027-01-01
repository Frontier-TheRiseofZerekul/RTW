@echo off
setlocal
cd /d "%~dp0"
if exist .venv\Scripts\python.exe goto packages

rem The text recognition engine needs Python 3.10 to 3.14.
set "PY="
call :find
if not defined PY (
  echo No compatible Python found. Installing Python 3.13 next to any version you already have...
  py install -y 3.13
  call :find
)
if not defined PY (
  echo Could not get a compatible Python. Install 3.13 from https://www.python.org/downloads/ and run this again.
  pause
  exit /b 1
)
echo Using %PY%
%PY% -m venv .venv || (echo Could not create the environment. & pause & exit /b 1)

:packages
.venv\Scripts\python -m pip install --upgrade pip
.venv\Scripts\python -m pip install -r requirements.txt || (echo Install failed. & pause & exit /b 1)
if not exist config.json copy config.example.json config.json >nul
echo.
echo Installed. Open the game on the world map, then run check.bat.
pause
exit /b 0

:find
for %%V in (3.13 3.14 3.12 3.11 3.10) do if not defined PY (
  py -%%V -c "import sys; sys.exit(0 if '%%V' == '%%d.%%d' %% sys.version_info[:2] else 1)" >nul 2>nul && set "PY=py -%%V"
)
if not defined PY python -c "import sys; sys.exit(0 if (3, 10) <= sys.version_info[:2] <= (3, 14) else 1)" >nul 2>nul && set "PY=python"
exit /b 0
