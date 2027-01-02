@echo off
cd /d "%~dp0"
git rev-parse --is-inside-work-tree >nul 2>nul || (echo This copy was not made with Git, so it cannot update itself. Download the latest version from GitHub and copy it over this folder. Your config.json is kept. & pause & exit /b 1)
if not exist .venv (echo Run install.bat first. & pause & exit /b 1)
.venv\Scripts\python -B -c "from control import update_checkout; update_checkout()" || (echo Update failed. & pause & exit /b 1)
echo Up to date.
pause
