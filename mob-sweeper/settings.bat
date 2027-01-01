@echo off
cd /d "%~dp0"
if not exist .venv\Scripts\pythonw.exe (echo Run install.bat first. & pause & exit /b 1)
.venv\Scripts\python.exe -c "import _tkinter" >nul 2>nul
if errorlevel 1 (echo The settings window needs a full Python install with Tk support. Headless start.bat remains available. & pause & exit /b 1)
start "" .venv\Scripts\pythonw.exe launcher.py
