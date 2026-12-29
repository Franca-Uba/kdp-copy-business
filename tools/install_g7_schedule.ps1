# Registers the G7 daily run (AK-56) in Windows Task Scheduler: sales import, Scorekeeper
# (hits + kill rule), Threshold Tuner. Re-running replaces the task. Run it from the MAIN
# folder (C:\Users\you\kdp-business), not a worktree, which is deleted after merging.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_g7_schedule.ps1 [-Python C:\path\pythonw.exe] [-At 09:15]
#   Start-ScheduledTask -TaskName "KDP G7 sales daily"                         # run it now
#   Unregister-ScheduledTask -TaskName "KDP G7 sales daily" -Confirm:$false     # to remove
#
# Daily at 09:15, after the Desk Lead (08:00). Local files only: no network, no Canopy, no KDP.
# Until a book is live each agent records an honest no-op (nothing to import, nothing to score).
#
# Uses the FULL path to a regular pythonw.exe, never the Microsoft Store `python` alias, which
# hangs under Task Scheduler (AK-26, 2026-11-08). Priority 4 = normal; the default 7 stalled for
# minutes on this low-memory laptop.
param([string]$Python = "", [string]$At = "09:15")
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
if ($root -like "*\.claude\worktrees\*") { Write-Warning "Installing from a worktree ($root). Re-run from the main folder after merging." }
if (-not $Python) {
    $found = Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\pythonw.exe", "C:\Program Files\Python3*\pythonw.exe" `
        -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1
    if (-not $found) { throw "No regular pythonw.exe found. Install Python from python.org, or pass -Python <full path>." }
    $Python = $found.FullName
}
if ($Python -like "*\WindowsApps\*") { throw "That is the Microsoft Store Python alias, which hangs under Task Scheduler." }
if (-not (Test-Path $Python)) { throw "Not found: $Python" }
$script = Join-Path $root "tools\g7_daily.py"
if (-not (Test-Path $script)) { throw "Not found: $script" }
$log = Join-Path $root "out\g7_daily.log"
New-Item -ItemType Directory -Force (Join-Path $root "out") | Out-Null
$action = New-ScheduledTaskAction -Execute $Python -Argument "`"$script`" --log `"$log`"" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Daily -At $At
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Priority 4 -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 15)
Register-ScheduledTask -TaskName "KDP G7 sales daily" -Action $action -Trigger $trigger -Settings $settings `
    -Description "AK-56: imports KDP reports from data\kdp_reports\inbox, scores hits and the kill rule, tunes gate thresholds" -Force | Out-Null
Write-Output "Python: $Python"
Get-ScheduledTask -TaskName "KDP G7 sales daily" | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime
