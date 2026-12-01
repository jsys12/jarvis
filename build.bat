@echo off
rem Сборка Феникс.exe из локального окружения
cd /d "%~dp0"
"%~dp0.venv\Scripts\python.exe" scripts\build_exe.py %*
