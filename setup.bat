@echo off
cd /d "%~dp0"
echo === PoE2 Assistant setup ===
if exist .venv\Scripts\python.exe goto install
if exist python\python.exe (
    python\python.exe -m venv .venv
    goto check
)
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 -m venv .venv
) else (
    python -m venv .venv
)
:check
if not exist .venv\Scripts\python.exe (
    echo.
    echo [ERROR] Python not found. Install Python 3.12 from python.org
    echo         and tick "Add python.exe to PATH", then run setup.bat again.
    pause
    exit /b 1
)
:install
if not exist "%SystemRoot%\System32\msvcp140_1.dll" (
    echo.
    echo [!] Microsoft Visual C++ Redistributable is missing. The voice converter needs it.
    echo     Install it from https://aka.ms/vs/17/release/vc_redist.x64.exe then run start.bat
    echo.
)
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 (
    echo.
    echo [ERROR] Installing packages failed. See the messages above.
    pause
    exit /b 1
)
echo.
echo Done. Double-click start.bat to run the assistant.
pause
