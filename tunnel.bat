@echo off
rem Used by start-hybrid.bat: keeps the SSH tunnel up, reconnecting if it drops.
:again
echo Tunnel to %~1 : this PC's port 11435 reaches Ollama on the rented GPU.
ssh -N -L 127.0.0.1:11435:127.0.0.1:11434 -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -o StrictHostKeyChecking=accept-new -i "%~3" -p %~2 root@%~1
echo The tunnel closed. Trying again in 3 seconds; close this window to stop.
timeout /t 3 /nobreak >nul
goto again
