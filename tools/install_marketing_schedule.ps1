# Registers the daily marketing run (AK-54) in Windows Task Scheduler as "KDP Marketing coordinator".
# Re-running replaces the task, so it is safe to run again after moving the folder or merging.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_marketing_schedule.ps1 [-Python C:\path\to\pythonw.exe] [-At 07:30]
#   Start-ScheduledTask -TaskName "KDP Marketing coordinator"                              # run it now
#   Unregister-ScheduledTask -TaskName "KDP Marketing coordinator" -Confirm:$false          # to remove
#   New-Item data\g6\PAUSE                                                                  # kill switch: nothing is sent
#
# It runs tools\agents\g6_golive.py daily. Every run re-checks both gates, so it is safe to have
# it scheduled before a book is live: a post reaches Buffer only when the owner approved it AND
# the book has a real Amazon link. Pinterest pacing (3-5 a day, weeks 1-4), one video a day on
# Instagram and TikTok, Buffer Free's 10-post queue, the halts and data\g6\PAUSE are the
# Coordinator's own rules (tools\agents\g6_coordinator.py) and apply on every run.
#
# Daily 07:30 local, before the first posting slot (09:00), and 18:30 for the TikTok slot. "Start when available" means a
# morning the laptop was off runs at the next boot. Needs the network (Buffer, Cloudflare).
#
# Uses the FULL path to a regular pythonw.exe, never the Microsoft Store `python` alias: under
# Task Scheduler the Store Python sat at 0.2 s CPU until the time limit killed it (2026-11-08).
param([string]$Python = "", [string]$At = "07:30", [string]$EveningAt = "18:30")
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
# The task always points at the MAIN folder (worktrees come and go). On 13 Nov 2026 this script,
# run from a worktree, pointed the live coordinator task at that worktree.
if ($root -like "*\.claude\worktrees\*") { $root = $root.Substring(0, $root.IndexOf("\.claude\worktrees\")) }
if (-not (Test-Path "$root\tools\agents\g6_golive.py")) { throw "$root\tools\agents\g6_golive.py not found" }
if (-not $Python) {
    $found = Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\pythonw.exe", "C:\Program Files\Python3*\pythonw.exe" `
        -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1
    if (-not $found) { throw "No regular pythonw.exe found. Install Python from python.org, or pass -Python <full path>." }
    $Python = $found.FullName
}
if ($Python -like "*\WindowsApps\*") { throw "That is the Microsoft Store Python alias, which hangs under Task Scheduler." }
if (-not (Test-Path $Python)) { throw "Not found: $Python" }
$log = Join-Path $root "out\marketing.log"
New-Item -ItemType Directory -Force (Join-Path $root "out") | Out-Null
$action = New-ScheduledTaskAction -Execute $Python `
    -Argument "`"$root\tools\agents\g6_golive.py`" daily --log `"$log`"" -WorkingDirectory $root
# Second daily run (AK-64): TikTok's Business API posts immediately (no scheduling on TikTok's side),
# so the 19:00 TikTok slot is sent by this run, within the hour before it. Same command, idempotent.
$trigger = @((New-ScheduledTaskTrigger -Daily -At $At), (New-ScheduledTaskTrigger -Daily -At $EveningAt))
# Priority 4 = normal (the default 7 stalled for minutes on this low-memory laptop, 2026-11-08).
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Priority 4 -RunOnlyIfNetworkAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 45) -MultipleInstances IgnoreNew  # AK-78: AI stage is capped at 8 min; 45 leaves room for deploy + send
Register-ScheduledTask -TaskName "KDP Marketing coordinator" -Action $action -Trigger $trigger `
    -Settings $settings -Description "AK-54: posts only the owner-approved posts of live books through Buffer, within the pacing rules. Kill switch: data\g6\PAUSE" -Force | Out-Null
Write-Output "Python: $Python"
Get-ScheduledTask -TaskName "KDP Marketing coordinator" | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime
