# Registers the Creative Intelligence daily run (AK-55) in Windows Task Scheduler.
# Re-running replaces the task, so it is safe to run again after moving the folder or merging.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_creative_intel.ps1 [-Root C:\Users\you\kdp-business] [-Python C:\path\to\pythonw.exe]
#   Start-ScheduledTask -TaskName "KDP Creative Intel daily"                              # run it now
#   Unregister-ScheduledTask -TaskName "KDP Creative Intel daily" -Confirm:$false          # to remove
#
# 08:45 daily: after the Trend Watcher (08:30), before the Backlog Builder (09:15). It learns score
# weights from the Performance Reader's post_metrics.jsonl, refreshes each book's niche intel
# (YouTube Data API when YOUTUBE_API_KEY is set; calendar; our own numbers) and rescores every
# book's drafts, so stale or duplicate drafts show as BLOCKED before the posting run.
# If the marketing go-live coordinator calls `g6_creative_intel.py daily` itself, this task is not needed.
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
$script = Join-Path $Root "tools\agents\g6_creative_intel.py"
$action = New-ScheduledTaskAction -Execute $Python -Argument "`"$script`" daily" -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -Daily -At "8:45am"
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Priority 4 -ExecutionTimeLimit (New-TimeSpan -Minutes 20) `
    -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "KDP Creative Intel daily" -Action $action -Trigger $trigger -Settings $settings `
    -Description "AK-55: learns post-score weights from real engagement, refreshes niche trends, rescores drafts" -Force | Out-Null
Write-Output "Python: $Python"
Get-ScheduledTask -TaskName "KDP Creative Intel daily" | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime
