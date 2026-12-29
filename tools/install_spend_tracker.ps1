# Registers the G0 Spend Tracker (AK-65) to run once a day in Windows Task Scheduler.
# Re-running replaces the task. Run it from the MAIN folder (C:\Users\you\kdp-business), not a worktree.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_spend_tracker.ps1 [-Python C:\path\pythonw.exe] [-At 09:00]
#   Start-ScheduledTask -TaskName "KDP Spend Tracker"                         # run it now
#   Unregister-ScheduledTask -TaskName "KDP Spend Tracker" -Confirm:$false     # to remove
#
# Stdlib only, a few MB of RAM, under a second. Writes data\state + data\needs\g0_spend_tracker.json,
# and (only when Gmail is connected and a renewal is within 7 days) one Gmail draft. Never sends mail.
# Log: out\spend_tracker.log (one line per run).
param([string]$Python = "C:\Users\you\AppData\Local\Programs\Python\Python313\pythonw.exe", [string]$At = "09:00")
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
if ($root -like "*\.claude\worktrees\*") { Write-Warning "Installing from a worktree ($root). Re-run from the main folder after merging." }
if (-not (Test-Path $Python)) { throw "pythonw.exe not found at $Python. Pass -Python <full path>." }
if ($Python -like "*\WindowsApps\*") { throw "That is the Microsoft Store Python alias, which hangs under Task Scheduler." }
New-Item -ItemType Directory -Force (Join-Path $root "out") | Out-Null
$action = New-ScheduledTaskAction -Execute $Python -WorkingDirectory $root `
    -Argument "`"$root\tools\agents\g0_spend_tracker.py`" run --log `"$root\out\spend_tracker.log`""
$trigger = New-ScheduledTaskTrigger -Daily -At $At
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -Priority 6 -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
Register-ScheduledTask -TaskName "KDP Spend Tracker" -Action $action -Trigger $trigger -Settings $settings `
    -Description "AK-65: tracks every paid item; reminder cards 30 and 7 days before each renewal" -Force | Out-Null
"Python: $Python"
Get-ScheduledTask -TaskName "KDP Spend Tracker" | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime | Format-Table -AutoSize | Out-String
