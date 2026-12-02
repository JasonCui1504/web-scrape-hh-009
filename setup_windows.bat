@echo off
REM ===================================================================
REM  One-time setup. Double-click this file.
REM  Creates a private Python environment in the ".venv" folder and
REM  installs the packages the scraper needs. Safe to run again.
REM ===================================================================
cd /d "%~dp0"

REM Prefer the "py" launcher that the python.org installer adds; fall back to "python".
set "PY=python"
where py >nul 2>nul && set "PY=py -3"

%PY% --version
if errorlevel 1 goto :nopython

if not exist ".venv\Scripts\python.exe" (
    echo Creating the .venv folder...
    %PY% -m venv .venv
    if errorlevel 1 goto :error
)

call ".venv\Scripts\activate.bat"
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
if errorlevel 1 goto :error
REM Optional extra: lets the scraper also write an Excel workbook.
python -m pip install openpyxl

echo.
echo Setup finished. Next, double-click run_tests.bat to check everything works.
pause
exit /b 0

:nopython
echo.
echo Python was not found. Install Python 3.10 or newer from https://www.python.org/downloads/
echo and tick "Add python.exe to PATH" on the first installer screen. Then run this file again.
pause
exit /b 1

:error
echo.
echo Setup failed - read the message above. (No internet? Corporate proxy?)
pause
exit /b 1
