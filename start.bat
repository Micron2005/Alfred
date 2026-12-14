@echo off
rem Double-click this on the configured brain machine: starts Alfred in his app window.
rem Everything else -- machines, jobs, approvals -- happens in the browser.
rem Pass a config name to use configs\<name>.toml; without one this computer's
rem own is used (~/.alfred/machine_config, else desktop).
rem A second argument picks the page's port; defaults to 8720 (8710 is MicronOS's).
cd /d "%~dp0"
set "PATH=%USERPROFILE%\.local\bin;%PATH%"
set "CONFIG_ARGS="
if not "%~1"=="" set "CONFIG_ARGS=--config configs\%~1.toml"
set "ALFRED_PORT=%~2"
if not defined ALFRED_PORT set "ALFRED_PORT=8720"
python run_server.py %CONFIG_ARGS% --port %ALFRED_PORT% --window
pause
