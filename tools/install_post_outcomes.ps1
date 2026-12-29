# AK-72: every 3 hours, ask Buffer what became of each post and write it to the ledger
# (sent, or refused with the reason). Without this the dashboard only learns outcomes once a day.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_post_outcomes.ps1 [-Python C:\path\pythonw.exe]
#   Start-ScheduledTask -TaskName "KDP post outcomes"                         # run it now
#   Unregister-ScheduledTask -TaskName "KDP post outcomes" -Confirm:$false    # to remove
param([string]$Python)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
# The task always points at the MAIN folder (worktrees come and go).
if ($root -like "*\.claude\worktrees\*") { $root = $root.Substring(0, $root.IndexOf("\.claude\worktrees\")) }
if (-not (Test-Path "$root\tools\agents\g6_golive.py")) { throw "$root\tools\agents\g6_golive.py not found" }
if (-not $Python) {
    $found = Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\pythonw.exe", "C:\Program Files\Python3*\pythonw.exe" `
        -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1
    if (-not $found) { throw "No regular pythonw.exe found. Pass -Python <full path>." }
    $Python = $found.FullName
}
if ($Python -like "*\WindowsApps\*") { throw "That is the Microsoft Store Python alias, which hangs under Task Scheduler." }
$action = New-ScheduledTaskAction -Execute $Python -WorkingDirectory $root `
    -Argument "`"$root\tools\agents\g6_golive.py`" sync --log `"$root\data\logs\post_outcomes.log`""
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddHours(1) -RepetitionInterval (New-TimeSpan -Hours 3)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -Priority 7 -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
Register-ScheduledTask -TaskName "KDP post outcomes" -Action $action -Trigger $trigger -Settings $settings `
    -Description "AK-72: read post outcomes (sent / refused) back from Buffer into the ledger, every 3 hours" -Force | Out-Null
"Python: $Python"
Get-ScheduledTask -TaskName "KDP post outcomes" | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime | Format-List | Out-String
