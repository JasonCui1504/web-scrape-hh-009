@echo off
REM Runs the offline tests (no internet needed). The last line should say OK.
cd /d "%~dp0"
if exist ".venv\Scripts\activate.bat" call ".venv\Scripts\activate.bat"
python -m unittest test_extract -v
pause
