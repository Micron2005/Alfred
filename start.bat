@echo off
rem Double-click this on the configured brain machine: starts Alfred in his app window.
rem Everything else -- machines, jobs, approvals -- happens in the browser.
rem Pass a config name to use configs\<name>.toml; defaults to desktop.
cd /d "%~dp0"
set "PATH=%USERPROFILE%\.local\bin;%PATH%"
set "CONFIG_NAME=%~1"
if not defined CONFIG_NAME set "CONFIG_NAME=desktop"
python run_server.py --config "configs\%CONFIG_NAME%.toml" --window
pause
