@echo off
rem Starts vidgrab in the system tray (no console window).
rem Click the tray icon to open it; right-click it to quit.
cd /d "%~dp0"
uv sync --quiet
if errorlevel 1 (
  echo.
  echo Could not update vidgrab. If an older vidgrab window is still open, close it and run this again.
  pause
  exit /b 1
)
start "" ".venv\Scripts\vidgrab-tray.exe"
