# Registers the Book factory daily run (AK-46) in Windows Task Scheduler.
# Re-running replaces the task, so it is safe to run again after moving the folder or merging.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_book_factory.ps1 [-Root C:\Users\you\kdp-business] [-Python C:\path\to\pythonw.exe]
#   Start-ScheduledTask -TaskName "KDP Book factory daily"                              # run it now
#   Unregister-ScheduledTask -TaskName "KDP Book factory daily" -Confirm:$false          # to remove
#
# 19:15 Toronto every day: Cloudflare's free image allowance resets at 00:00 UTC (19:00 EST), so each
# in-progress book gets one day's quota as soon as it is available. "Start when available" means an
# evening the laptop was off runs at the next boot instead of being skipped.
#
# FULL path to a regular pythonw.exe, never the Microsoft Store alias (it hangs under Task Scheduler,
# see install_desk_lead.ps1). numpy/PIL/pypdf live in the Store Python's user site-packages; the factory
# adds that folder itself (as Book #1's resume_art.py does).
param([string]$Root = "", [string]$Python = "")
$ErrorActionPreference = "Stop"
if (-not $Root) { $Root = Split-Path -Parent $PSScriptRoot }
if (-not $Python) {
    $found = Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\pythonw.exe", "C:\Program Files\Python3*\pythonw.exe" `
        -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1
    if (-not $found) { throw "No regular pythonw.exe found. Install Python from python.org, or pass -Python <full path>." }
    $Python = $found.FullName
}
if ($Python -like "*\WindowsApps\*") { throw "That is the Microsoft Store Python alias, which hangs under Task Scheduler." }
if (-not (Test-Path $Python)) { throw "Not found: $Python" }
$script = Join-Path $Root "tools\book_factory.py"
$action = New-ScheduledTaskAction -Execute $Python -Argument "`"$script`" daily" -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -Daily -At "7:15pm"
# Priority 4 = normal (the default 7 starved runs on this 7.8 GB laptop). Two hours covers a day's art
# (~55 calls) plus composing, the wrap and the marketing drafts for one book.
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Priority 4 -ExecutionTimeLimit (New-TimeSpan -Hours 2) `
    -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "KDP Book factory daily" -Action $action -Trigger $trigger -Settings $settings `
    -Description "AK-46: advances every in-progress book by one day's image quota; log in out\book_factory_daily.log" -Force | Out-Null
Write-Output "Python: $Python"
Write-Output "Script: $script"
Get-ScheduledTask -TaskName "KDP Book factory daily" | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime
