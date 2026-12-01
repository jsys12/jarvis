@echo off
rem Феникс без окна консоли
cd /d "%~dp0"
start "" "%~dp0.venv\Scripts\pythonw.exe" -m jarvis
