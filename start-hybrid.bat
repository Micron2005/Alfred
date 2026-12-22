@echo off
rem Starts Alfred with his thinking on a rented GPU. Steps: HYBRID.md.
rem     start-hybrid.bat <ip> <ssh port> [private key file]
rem Opens the encrypted tunnel in its own window (leave it open), checks the
rem GPU and the quantum half, then opens Alfred.
cd /d "%~dp0"
if "%~2"=="" (
    echo Usage: start-hybrid.bat ^<ip^> ^<ssh port^> [private key file]
    pause
    exit /b 1
)
set "KEY=%~3"
if not defined KEY set "KEY=%USERPROFILE%\.ssh\id_ed25519"
if not exist "%KEY%" (
    echo No SSH key at "%KEY%". HYBRID.md step 1 makes one.
    pause
    exit /b 1
)
start "Alfred GPU tunnel - leave open" cmd /c tunnel.bat "%~1" "%~2" "%KEY%"
python check_hybrid.py --wait 60
if errorlevel 1 (
    echo.
    echo Something above needs fixing first. Alfred was not started.
    pause
    exit /b 1
)
rem His own page address, so an everyday Alfred already running is not in the way.
call "%~dp0start.bat" hybrid 8730
