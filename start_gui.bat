@echo off
cd /d "%~dp0"
set "PY="
if exist ".venv\Scripts\pythonw.exe" set "PY=.venv\Scripts\pythonw.exe"
if not defined PY if exist "venv\Scripts\pythonw.exe" set "PY=venv\Scripts\pythonw.exe"
if not defined PY set "PY=pythonw"
start "" "%PY%" "%~dp0app.py"
