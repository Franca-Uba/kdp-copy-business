@echo off
rem Undo: puts every KDP task back exactly as before the fix (from the automatic backup). Click Yes when asked.
powershell -NoProfile -Command "Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile -ExecutionPolicy Bypass -File \"C:\Users\you\kdp-business\tools\s4u\undo_s4u.ps1\"'"
echo Undo finished. See out\s4u_backup\undo-result-*.txt
pause
