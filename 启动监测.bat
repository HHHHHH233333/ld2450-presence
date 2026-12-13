@echo off
cd /d "%~dp0"
python "%~dp0manage.py" start
if errorlevel 1 pause
