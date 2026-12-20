@echo off
rem Builds dist\DroidsApp.exe
setlocal
cd /d "%~dp0"

if not exist .venv\Scripts\python.exe (
    echo Creating the Python environment...
    py -m venv .venv || goto failed
)
echo Installing the build tools...
.venv\Scripts\python -m pip install --quiet --disable-pip-version-check -r requirements-build.txt || goto failed
echo Building...
.venv\Scripts\python -m PyInstaller --noconfirm --clean --log-level WARN DroidsApp.spec || goto failed

echo.
echo Done: %cd%\dist\DroidsApp.exe
if not defined NOPAUSE pause
exit /b 0

:failed
echo.
echo Build failed. The messages above say why. If DroidsApp is open, close it and try again.
if not defined NOPAUSE pause
exit /b 1
