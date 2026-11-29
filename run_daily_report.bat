@echo off
rem Daily download + report. Run from Task Scheduler.
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set PYEXE=%USERPROFILE%\anaconda3\python.exe
if not exist "%PYEXE%" set PYEXE=python
"%PYEXE%" daily_report.py >> daily_report.log 2>&1
