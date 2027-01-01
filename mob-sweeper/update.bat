@echo off
cd /d "%~dp0"
git rev-parse --is-inside-work-tree >nul 2>nul || (echo This copy was not made with Git, so it cannot update itself. Download the latest version from GitHub and copy it over this folder. Your config.json is kept. & pause & exit /b 1)
git pull --ff-only || (echo Update failed. & pause & exit /b 1)
if exist .venv .venv\Scripts\python -m pip install -r requirements.txt
echo Up to date.
pause
