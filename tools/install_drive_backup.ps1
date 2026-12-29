# Registers the nightly Google Drive backup (AK-63) in Windows Task Scheduler: "KDP Drive backup", 03:00.
# Copies the WHOLE business folder (.env, out/, data/, .git, worktrees) to Drive with rclone.
# Re-running replaces the task. Prerequisites: tools\install_rclone.ps1, then
# `python tools\agents\g0_drive_backup.py connect` (the owner clicks Allow once).
#
#   powershell -ExecutionPolicy Bypass -File tools\install_drive_backup.ps1 [-Python C:\path\pythonw.exe] [-At 03:00]
#   Start-ScheduledTask -TaskName "KDP Drive backup"                        # run it now
#   Unregister-ScheduledTask -TaskName "KDP Drive backup" -Confirm:$false    # to remove
#
# Runs on battery, catches up if the laptop was asleep at 03:00, below-normal priority (rclone inherits it).
# Log: out\drive_backup.log (one line per run). State: data\state\g0_drive_backup.json.
param([string]$Python = "", [string]$At = "03:00")
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
# The task always points at the MAIN folder (worktrees come and go).
if ($root -like "*\.claude\worktrees\*") { $root = $root.Substring(0, $root.IndexOf("\.claude\worktrees\")) }
if (-not (Test-Path "$root\tools\agents\g0_drive_backup.py")) { Write-Warning "$root\tools\agents\g0_drive_backup.py is not there yet: merge the AK-63 branch before the first 03:00 run." }
if (-not $Python) {
    $found = Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\pythonw.exe", "C:\Program Files\Python3*\pythonw.exe" `
        -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1
    if (-not $found) { throw "No regular pythonw.exe found. Pass -Python <full path>." }
    $Python = $found.FullName
}
if ($Python -like "*\WindowsApps\*") { throw "That is the Microsoft Store Python alias, which hangs under Task Scheduler." }
if (-not (Test-Path "$env:LOCALAPPDATA\rclone\rclone.exe")) { throw "rclone missing: run tools\install_rclone.ps1 first." }
$action = New-ScheduledTaskAction -Execute $Python -WorkingDirectory $root `
    -Argument "`"$root\tools\agents\g0_drive_backup.py`" run"
$trigger = New-ScheduledTaskTrigger -Daily -At $At
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -Priority 7 -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 13)
Register-ScheduledTask -TaskName "KDP Drive backup" -Action $action -Trigger $trigger -Settings $settings `
    -Description "AK-63: nightly copy of the whole kdp-business folder to Google Drive (KettleAndCrayon-backup), changed/deleted files kept in old/<date>" -Force | Out-Null
"Python: $Python"
Get-ScheduledTask -TaskName "KDP Drive backup" | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime | Format-Table -AutoSize | Out-String
