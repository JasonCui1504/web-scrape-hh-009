@echo off
REM Re-runs only the schools that need attention (status no_contacts, partial, no_url or error)
REM using output\schools_report.csv. Edit the "url" column in that file first to point
REM at the right page. Results are merged into the existing output files.
cd /d "%~dp0"
if exist ".venv\Scripts\activate.bat" call ".venv\Scripts\activate.bat"
set /p "EMAIL=Your email address: "
python scraper.py --contact "%EMAIL%" --only-from output\schools_report.csv --status no_contacts,partial,no_url,error
echo.
pause
