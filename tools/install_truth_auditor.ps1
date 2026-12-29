# Registers the G0 Truth Auditor (AK-50) to run every 15 minutes in Windows Task Scheduler.
# Re-running replaces the task. Run it from the MAIN folder (C:\Users\you\kdp-business), not a worktree.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_truth_auditor.ps1 [-Python C:\path\pythonw.exe]
#   Start-ScheduledTask -TaskName "KDP Truth Auditor"                        # run it now
#   Unregister-ScheduledTask -TaskName "KDP Truth Auditor" -Confirm:$false    # to remove
#
# Stdlib only, read-only except data\truth\report.json and its own state/needs files.
# Log: out\truth_auditor.log (one line per run).
param([string]$Python = "", [int]$DashboardPort = 8770)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
if ($root -like "*\.claude\worktrees\*") { Write-Warning "Installing from a worktree ($root). Re-run from the main folder after merging." }
if (-not $Python) {
    $found = Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\pythonw.exe", "C:\Program Files\Python3*\pythonw.exe" `
        -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1
    if (-not $found) { throw "No regular pythonw.exe found. Pass -Python <full path>." }
    $Python = $found.FullName
}
if ($Python -like "*\WindowsApps\*") { throw "That is the Microsoft Store Python alias, which hangs under Task Scheduler." }
New-Item -ItemType Directory -Force (Join-Path $root "out") | Out-Null
$action = New-ScheduledTaskAction -Execute $Python -WorkingDirectory $root `
    -Argument "`"$root\tools\agents\g0_truth_auditor.py`" --dashboard-port $DashboardPort --log `"$root\out\truth_auditor.log`""
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 15)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -Priority 4 -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
Register-ScheduledTask -TaskName "KDP Truth Auditor" -Action $action -Trigger $trigger -Settings $settings `
    -Description "AK-50: cross-checks every dashboard claim against reality; writes data\truth\report.json" -Force | Out-Null
"Python: $Python"
Get-ScheduledTask -TaskName "KDP Truth Auditor" | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime | Format-Table -AutoSize | Out-String
