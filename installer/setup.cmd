@echo off
rem Finishes installing vidgrab: builds its Python environment from uv.lock
rem (Python itself, yt-dlp, Playwright, Deno...) and fetches ffmpeg if this PC
rem has none. The setup program runs it; running it again repairs an install.
setlocal
cd /d "%~dp0"
set "UV_CACHE_DIR=%~dp0.uv-cache"
set "UV_PYTHON_INSTALL_DIR=%~dp0.python"
set "UV_PYTHON_PREFERENCE=only-managed"
set "UV_PYTHON=3.11"
del /q setup-ok 2>nul
echo [%date% %time%] Installing packages > setup.log
"%~dp0uv.exe" sync --locked --no-dev >> setup.log 2>&1
if errorlevel 1 exit /b 1
echo [%date% %time%] Checking ffmpeg, browser, JavaScript runtime >> setup.log
".venv\Scripts\python.exe" -m vidgrab setup >> setup.log 2>&1
echo [%date% %time%] Done >> setup.log
echo ok> setup-ok
