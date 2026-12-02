@echo off
REM Crawls 10 random schools (the same 10 every time, because of --seed 3).
REM Results go to the "output" folder. Takes roughly 10 minutes.
cd /d "%~dp0"
if exist ".venv\Scripts\activate.bat" call ".venv\Scripts\activate.bat"
set /p "EMAIL=Your email address (sent to websites so they can contact you): "
python scraper.py --contact "%EMAIL%" --n 10 --seed 3
echo.
echo Finished. Open the "output" folder for contacts.csv and schools_report.csv.
pause
