# Registers the weekly rank sampler (AK-17) in Windows Task Scheduler.
# Re-running replaces the task, so it is safe to run again after moving the folder.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_weekly_sampler.ps1
#   Unregister-ScheduledTask -TaskName "KDP weekly rank sampler" -Confirm:$false   # to remove
#
# Mondays 09:00 local. "Start when available" means a Monday the laptop was off
# runs at the next boot instead of being skipped: data not recorded is gone for good.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
# Never the Microsoft Store "python" alias: under Task Scheduler it hangs until the
# time limit kills it (AK-26; it cost us the 2026-11-09 sample, caught by the Truth
# Auditor). sample_archive.py is stdlib-only, so a regular python.org pythonw works.
$python = Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\pythonw.exe"
if (-not (Test-Path $python)) { throw "Regular Python not found at $python. Install python.org Python 3.13, or edit this path." }
$log = Join-Path $root "data\sampler.log"
$action = New-ScheduledTaskAction -Execute $python `
    -Argument "`"$root\tools\sample_archive.py`" --log `"$log`"" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday -At 9am
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RunOnlyIfNetworkAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
Register-ScheduledTask -TaskName "KDP weekly rank sampler" -Action $action -Trigger $trigger `
    -Settings $settings -Description "AK-17: re-samples tracked ASIN ranks via Canopy into data\archive.db" -Force | Out-Null
Get-ScheduledTask -TaskName "KDP weekly rank sampler" | Get-ScheduledTaskInfo |
    Select-Object TaskName, NextRunTime
