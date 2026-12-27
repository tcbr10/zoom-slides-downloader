@echo off
chcp 65001 >nul
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
  echo Python is missing. Install it with:  winget install Python.Python.3.13
  echo Then open run.bat again.
  pause
  exit /b 1
)
echo Checking for yt-dlp updates...
py -m pip install --quiet --disable-pip-version-check -U yt-dlp
py download.py %*
pause
