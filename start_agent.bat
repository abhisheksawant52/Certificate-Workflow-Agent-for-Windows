@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
  start "Certificate Workflow Agent" ".venv\Scripts\pythonw.exe" certificate_agent.py
  exit /b 0
)
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" certificate_agent.py
  if errorlevel 1 pause
  exit /b
)
echo Project environment not set up. Run setup_windows.bat first.
pause
exit /b 1
