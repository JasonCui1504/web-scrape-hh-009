@echo off
REM Crawls EVERY school in schools.csv. Takes about 1-2 hours.
REM Leave the laptop plugged in and set it not to sleep. Ctrl+C stops early and keeps results.
cd /d "%~dp0"
if exist ".venv\Scripts\activate.bat" call ".venv\Scripts\activate.bat"
set /p "EMAIL=Your email address (sent to websites so they can contact you): "
python scraper.py --contact "%EMAIL%"
echo.
echo Finished. Open the "output" folder for contacts.csv and schools_report.csv.
pause
