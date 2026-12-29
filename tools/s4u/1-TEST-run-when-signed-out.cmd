@echo off
rem Step 1 of 2: a safe test only. Click Yes when Windows asks. Changes no real KDP task.
powershell -NoProfile -Command "Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile -ExecutionPolicy Bypass -File \"C:\Users\you\kdp-business\tools\s4u\test_s4u.ps1\"'"
echo.
echo Test finished. Result:
type "C:\Users\you\kdp-business\out\s4u_test\test_log.txt"
echo.
echo You can close this window and tell Claude "test done".
pause
