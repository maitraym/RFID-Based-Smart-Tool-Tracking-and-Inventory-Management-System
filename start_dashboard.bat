@echo off
title ToolTrack Sentinel - Python Live Monitoring Dashboard
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
  start "" http://localhost:8000
  ".venv\Scripts\python.exe" app.py
) else (
  echo Virtual environment .venv not found. Creating and installing dependencies...
  python -m venv .venv
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  start "" http://localhost:8000
  ".venv\Scripts\python.exe" app.py
)
pause
