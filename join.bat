@echo off
rem Double-click this on a laptop or any other machine: it finds the desktop
rem on the network by itself and appears in Alfred's page as a new machine.
rem Usage: join.bat [nats://HOST:4222] [PASSWORD] [hands]
cd /d "%~dp0"
set "BUS_ARGS="
set "HANDS_ARGS="
if not "%~1"=="" set "BUS_ARGS=--bus %~1"
if /I "%~3"=="hands" set "HANDS_ARGS=--hands"
if not "%~2"=="" goto with_password
if exist "%USERPROFILE%\.alfred\bus_token" goto start
set /p ALFRED_BUS_TOKEN=Machine network password:
python run_node.py %BUS_ARGS% %HANDS_ARGS% --token "%ALFRED_BUS_TOKEN%"
goto done
:with_password
python run_node.py %BUS_ARGS% %HANDS_ARGS% --token "%~2"
goto done
:start
python run_node.py %BUS_ARGS% %HANDS_ARGS%
:done
pause
