@echo off
rem Step 2: make all KDP jobs keep running when you're signed out, after a restart, and wake the PC from sleep to run (AK-192).
rem Click Yes when Windows asks. No password is asked for or stored. Private tasks are never touched.
powershell -NoProfile -Command "Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile -ExecutionPolicy Bypass -File \"C:\Users\you\kdp-business\tools\s4u\convert_s4u.ps1\" -User \"%USERDOMAIN%\%USERNAME%\"'"
echo.
echo Result:
for /f "delims=" %%F in ('dir /b /o-d "C:\Users\you\kdp-business\out\s4u_backup\result-*.txt" 2^>nul') do (type "C:\Users\you\kdp-business\out\s4u_backup\%%F" & goto :done)
:done
echo.
echo You can close this window and tell Claude "fix done".
pause
