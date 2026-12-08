@echo off
REM Flags and sorts a contacts CSV by UME tier. Removes no rows.
REM Usage: drag a CSV onto this file, or double-click to use output\contacts.csv
cd /d "%~dp0"
if exist ".venv\Scripts\activate.bat" call ".venv\Scripts\activate.bat"
if "%~1"=="" (
  python rank_contacts.py output\contacts.csv
) else (
  python rank_contacts.py "%~1"
)
pause
