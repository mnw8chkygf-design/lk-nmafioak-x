@echo off
setlocal
cd /d "%~dp0"
python -c "import tkinter, cv2, numpy, requests, PIL, pystray" >nul 2>&1
if not errorlevel 1 goto system
where python >nul 2>&1
if errorlevel 1 (
    echo Install Python 3 for Windows with Tcl/Tk and Add Python to PATH, then run this again.
    pause
    exit /b 1
)
set "VENV=%LOCALAPPDATA%\MCPaintPrinter\venv"
if not exist "%VENV%\Scripts\python.exe" python -m venv "%VENV%"
if errorlevel 1 goto failed
"%VENV%\Scripts\python.exe" -c "import tkinter, cv2, numpy, requests, PIL, pystray" >nul 2>&1
if not errorlevel 1 goto local
"%VENV%\Scripts\python.exe" -m pip install -r "%~dp0requirements.txt"
if errorlevel 1 goto failed
:local
"%VENV%\Scripts\python.exe" -B printer.py
if errorlevel 1 goto failed
exit /b 0
:system
python -B printer.py
if errorlevel 1 goto failed
exit /b 0
:failed
echo MCPaint Printer could not start. See the error above.
pause
exit /b 1
