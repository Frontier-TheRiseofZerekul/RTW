@echo off
cd /d "%~dp0"
if not exist .tmp mkdir .tmp
set "TEMP=%~dp0.tmp"
set "TMP=%~dp0.tmp"
if not exist .venv (echo Run install.bat first. & pause & exit /b 1)
:run
.venv\Scripts\python sweeper.py
if %errorlevel%==3 goto run
pause
