# Registers the daily engagement read (AK-38, wired by AK-54) in Windows Task Scheduler as "KDP Performance Reader".
# Re-running replaces the task, so it is safe to run again after moving the folder or merging.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_performance_schedule.ps1 [-Python C:\path\to\pythonw.exe] [-At 06:45]
#   Start-ScheduledTask -TaskName "KDP Performance Reader"                              # run it now
#   Unregister-ScheduledTask -TaskName "KDP Performance Reader" -Confirm:$false          # to remove
#
# It runs tools\agents\g6_golive.py perf: the G6 Performance Reader (AK-38) reads engagement for
# every post the Coordinator has sent, through Buffer's and YouTube's official APIs. Until the post
# ledger has a sent post it does nothing and its state says "Nothing posted yet". Near the end of
# each drafted week it asks the Creative Director for NEXT week's brief from those scores
# (out\<book>\marketing\posts\brief-<date>.json); it never rewrites a week the owner approved.
#
# Daily 06:45 local, before the marketing run (07:30). Buffer refreshes metrics about once a day.
#
# Uses the FULL path to a regular pythonw.exe, never the Microsoft Store `python` alias: under
# Task Scheduler the Store Python sat at 0.2 s CPU until the time limit killed it (2026-11-08).
param([string]$Python = "", [string]$At = "06:45")
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
if (-not $Python) {
    $found = Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\pythonw.exe", "C:\Program Files\Python3*\pythonw.exe" `
        -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1
    if (-not $found) { throw "No regular pythonw.exe found. Install Python from python.org, or pass -Python <full path>." }
    $Python = $found.FullName
}
if ($Python -like "*\WindowsApps\*") { throw "That is the Microsoft Store Python alias, which hangs under Task Scheduler." }
if (-not (Test-Path $Python)) { throw "Not found: $Python" }
$log = Join-Path $root "out\performance.log"
New-Item -ItemType Directory -Force (Join-Path $root "out") | Out-Null
$action = New-ScheduledTaskAction -Execute $Python `
    -Argument "`"$root\tools\agents\g6_golive.py`" perf --log `"$log`"" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Daily -At $At
# Priority 4 = normal (the default 7 stalled for minutes on this low-memory laptop, 2026-11-08).
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Priority 4 -RunOnlyIfNetworkAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "KDP Performance Reader" -Action $action -Trigger $trigger `
    -Settings $settings -Description "AK-54 / AK-38: reads engagement of sent posts; feeds next week's Creative Director brief" -Force | Out-Null
Write-Output "Python: $Python"
Get-ScheduledTask -TaskName "KDP Performance Reader" | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime
