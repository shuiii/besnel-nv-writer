@echo off
cd /d "%~dp0"
if exist "C:\Python311\python.exe" (
  "C:\Python311\python.exe" gui.py %*
) else (
  python gui.py %*
)
pause
