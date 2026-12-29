# Registers the G8 Email Agent (AK-62) to read the business inbox every 15 minutes in Windows Task Scheduler.
# Re-running replaces the task. Run it from the MAIN folder (C:\Users\you\kdp-business), not a worktree.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_email_agent.ps1 [-Python C:\path\pythonw.exe]
#   Start-ScheduledTask -TaskName "KDP Email agent"                        # run it now
#   Unregister-ScheduledTask -TaskName "KDP Email agent" -Confirm:$false    # to remove
#
# Until the Gmail sign-in is done (needs item g8_email_agent-connect-gmail: the owner clicks Allow once) each run is an honest no-op:
# state WAITING, nothing read. Log: out\email_agent.log (one line per run).
param([string]$Python = "")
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
    -Argument "`"$root\tools\agents\g8_email_agent.py`" run --log `"$root\out\email_agent.log`""
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 15)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -Priority 5 -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 20)
Register-ScheduledTask -TaskName "KDP Email agent" -Action $action -Trigger $trigger -Settings $settings `
    -Description "AK-62: reads brand@example.com, routes KDP 'book live' and other facts to the agents, drafts replies" -Force | Out-Null
"Python: $Python"
Get-ScheduledTask -TaskName "KDP Email agent" | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime | Format-Table -AutoSize | Out-String
