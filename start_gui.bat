@echo off
cd /d "%~dp0"
set "PY=Y:\AI_Project\Dev_Env\venv-xingkong\Scripts\pythonw.exe"
if not exist "%PY%" set "PY=pythonw"
start "" "%PY%" "%~dp0app.py"
