@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Python environment is missing. Run these commands in this folder:
    echo   py -3.13 -m venv .venv
    echo   .venv\Scripts\python.exe -m pip install -r requirements.txt
    pause
    exit /b 1
)
if not exist ".env" (
    copy ".env.example" ".env" >nul
    echo Created .env from the blank template. Add your credentials there, then restart.
)
echo Starting Salesforce AI Admin Agent at http://127.0.0.1:7860
echo Keep this terminal open. Press Ctrl+C to stop the app.
"%~dp0.venv\Scripts\python.exe" "%~dp0app.py" --open-browser
if errorlevel 1 (
    echo App stopped with an error. If port 7860 is busy, stop the previous app first.
    pause
)
endlocal
