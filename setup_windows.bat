@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  where py >nul 2>nul
  if not errorlevel 1 (
    py -3 -m venv --without-pip .venv
  ) else (
    where python >nul 2>nul
    if errorlevel 1 (
      echo Python 3.11+ not found. Install Python and enable Add Python to PATH.
      pause
      exit /b 1
    )
    python -m venv --without-pip .venv
  )
)
if errorlevel 1 goto failed
if not exist ".venv\Lib\site-packages" mkdir ".venv\Lib\site-packages"
echo Installing requirements into "%CD%\.venv\Lib\site-packages".
where py >nul 2>nul
if not errorlevel 1 (
  py -3 -m pip install --upgrade --target "%CD%\.venv\Lib\site-packages" -r requirements.txt
) else (
  python -m pip install --upgrade --target "%CD%\.venv\Lib\site-packages" -r requirements.txt
)
if errorlevel 1 goto failed
echo.
echo Setup complete. Dependencies are isolated in .venv; existing vendor files were not changed.
echo Run start_agent.bat to open the Certificate Workflow Agent.
pause
exit /b 0
:failed
echo Setup did not complete. Check the Python installation and internet connection, then run this file again.
pause
exit /b 1
