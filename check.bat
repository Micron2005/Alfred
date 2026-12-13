@echo off
rem Double-click before merging a change: the "works on my PC" check.
rem Pass --quick to skip the model reply and speech. Report goes to %USERPROFILE%\.alfred\checks
cd /d "%~dp0"
python check_pc.py %*
pause
