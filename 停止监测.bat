@echo off
cd /d "%~dp0"
python "%~dp0manage.py" stop
if errorlevel 1 pause
