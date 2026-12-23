@echo off
rem Evening sector capture with options data. Task "GEX Sector Evening", weekdays 6:40 PM ET.
cd /d "%~dp0"
where py >nul 2>&1
if errorlevel 1 (set PY=python) else (set PY=py)
%PY% sector_evening.py %*
exit /b %errorlevel%
