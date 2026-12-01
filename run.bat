@echo off
rem Феникс - запуск из локального окружения
cd /d "%~dp0"
"%~dp0.venv\Scripts\python.exe" -m jarvis %*
