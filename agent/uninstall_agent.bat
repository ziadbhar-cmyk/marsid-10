@echo off
for %%I in ("%~dp0.") do set TN=%%~nxI
schtasks /Delete /TN "%TN%" /F
echo Scheduled task %TN% removed.
pause
