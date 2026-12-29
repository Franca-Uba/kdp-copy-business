# Registers the Desk Lead daily run (AK-26) in Windows Task Scheduler.
# Re-running replaces the task, so it is safe to run again after moving the folder or merging.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_desk_lead.ps1 [-Python C:\path\to\pythonw.exe]
#   Start-ScheduledTask -TaskName "KDP Desk Lead daily"                              # run it now
#   Unregister-ScheduledTask -TaskName "KDP Desk Lead daily" -Confirm:$false          # to remove
#
# Daily 08:00 local. "Start when available" means a morning the laptop was off runs at the
# next boot instead of being skipped. No network needed: it reads and writes local files only.
#
# Uses the FULL path to a regular pythonw.exe (no console window), never the Microsoft Store
# `python` alias. Started by Task Scheduler, the Store Python took 2.5 min to start and then sat
# at 0.2 s CPU until the 20-minute limit killed it, writing nothing (tested 2026-11-08, results
# 267009/267014). The Desk Lead is stdlib-only, so any Python 3.10+ works.
param([string]$Python = "")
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
$log = Join-Path $root "out\desk_lead.log"
New-Item -ItemType Directory -Force (Join-Path $root "out") | Out-Null
$action = New-ScheduledTaskAction -Execute $Python `
    -Argument "`"$root\tools\agents\g0_desk_lead.py`" --log `"$log`"" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Daily -At 8am
# Priority 4 = normal. Task Scheduler's default is 7 (below normal, low memory priority). On this
# 7.8 GB laptop with little free RAM, the default-priority run sat at 0 CPU for 8+ minutes while
# the same command run by hand finished in 9-32 s (2026-11-08).
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Priority 4 -ExecutionTimeLimit (New-TimeSpan -Minutes 20)
Register-ScheduledTask -TaskName "KDP Desk Lead daily" -Action $action -Trigger $trigger `
    -Settings $settings -Description "AK-26: re-checks every agent, ranks the backlog, keeps Needs-you current, writes data\daily\<date>.md" -Force | Out-Null
Write-Output "Python: $Python"
Get-ScheduledTask -TaskName "KDP Desk Lead daily" | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime
