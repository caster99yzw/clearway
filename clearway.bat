@echo off
setlocal
cd /d "%~dp0"

rem TUN mode needs administrator rights; re-launch elevated if started directly
net session >nul 2>&1
if %errorlevel% neq 0 (
    powershell -NoProfile -ExecutionPolicy Bypass -Command "try { Start-Process -FilePath '%~f0' -Verb RunAs } catch { exit 1 }" || exit /b 1
    exit /b 0
)

rem Run detached with pythonw so that closing windows never stops the service.
where pythonw >nul 2>&1
if %errorlevel% equ 0 (
    start "" pythonw -m clearway app
) else (
    where python >nul 2>&1
    if errorlevel 1 (
        >> "runtime\launcher.log" echo [%date% %time%] python not found. Install Python 3.10+ and add it to PATH.
        exit /b 1
    )
    start "" python -m clearway app
)

rem Make sure the service really came up; errors go to runtime\launcher.log (this window may be hidden).
timeout /t 4 /nobreak >nul
powershell -NoProfile -Command "try { (Invoke-WebRequest -Uri 'http://127.0.0.1:8787/' -UseBasicParsing -TimeoutSec 3).StatusCode } catch { exit 1 }" >nul 2>&1
if %errorlevel% neq 0 (
    if not exist runtime mkdir runtime
    >> "runtime\launcher.log" echo [%date% %time%] service did not start, see runtime\app.log
)
exit /b 0
