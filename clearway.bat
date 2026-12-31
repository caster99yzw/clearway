@echo off
setlocal
cd /d "%~dp0"

rem TUN mode needs administrator rights; re-launch elevated if started directly
python -c "from clearway.config import load_config; import sys; sys.exit(int(load_config()['inbounds'].get('tun',True)))"
if not errorlevel 1 goto launch
powershell -NoProfile -Command "if (([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { exit 0 } else { exit 1 }"
if %errorlevel% neq 0 (
    powershell -NoProfile -ExecutionPolicy Bypass -Command "try { Start-Process -FilePath '%~f0' -Verb RunAs } catch { exit 1 }" || exit /b 1
    exit /b 0
)

:launch
if not exist runtime mkdir runtime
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

exit /b 0
