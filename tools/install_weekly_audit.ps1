# AK-206: registers "KDP Weekly self-audit": every Sunday at 11:00 (a quiet slot: 03:00-10:45 is the night window,
# the canary and the morning posting round; see data/state/pc_schedule.json) the business audits its own week and
# writes docs\reports\weekly-audit-YYYY-MM-DD.md (tools\agents\g0_weekly_audit.py). Missed (PC off) -> it runs as
# soon as the PC is back (StartWhenAvailable).
#
#   powershell -ExecutionPolicy Bypass -File tools\install_weekly_audit.ps1 [-Python C:\path\pythonw.exe]
#   Start-ScheduledTask -TaskName "KDP Weekly self-audit"                    # run it now
#
# S4U ("run whether signed in or not", no stored password) needs admin. Run as admin it registers S4U at
# priority 4 directly; otherwise it registers Interactive and says so: then run
# tools\s4u\2-FIX-run-when-signed-out.cmd once (safe to repeat). Re-running keeps an existing S4U principal.
# Log: out\weekly_audit.log (one line per run). Never touches PRV-* tasks.
param([string]$Python = "", [string]$Log = "")
$ErrorActionPreference = "Stop"
if ($Log) { Start-Transcript -Path $Log -Force | Out-Null }
$name = "KDP Weekly self-audit"
$root = Split-Path -Parent $PSScriptRoot
if ($root -like "*\.claude\worktrees\*") { $root = $root.Substring(0, $root.IndexOf("\.claude\worktrees\")) }
if (-not (Test-Path "$root\tools\agents\g0_weekly_audit.py")) { Write-Warning "$root\tools\agents\g0_weekly_audit.py is not there yet: merge the branch first." }

$weekly = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At "11:00"
$triggers = @($weekly)
# 30 min: the facts take seconds; the one AI job is bounded by ai_runtime's own timeout
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -Priority 4 -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
$desc = "AK-206: the business audits its own week (posts, trust, self-repair, incidents, AI, Canopy, sales) and files up to 3 tickets"

$existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
if ($existing) {
    $existing.Triggers = $triggers           # keep the action and the S4U principal
    $existing.Settings = $settings
    $existing.Description = $desc
    Set-ScheduledTask -InputObject $existing | Out-Null
} else {
    if (-not $Python) {
        $found = Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\pythonw.exe", "C:\Program Files\Python3*\pythonw.exe" `
            -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1
        if (-not $found) { throw "No regular pythonw.exe found. Pass -Python <full path>." }
        $Python = $found.FullName
    }
    if ($Python -like "*\WindowsApps\*") { throw "That is the Microsoft Store Python alias, which hangs under Task Scheduler." }
    $action = New-ScheduledTaskAction -Execute $Python -WorkingDirectory $root `
        -Argument "`"$root\tools\agents\g0_weekly_audit.py`" run --log `"$root\out\weekly_audit.log`""
    try {
        $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType S4U -RunLevel Limited
        Register-ScheduledTask -TaskName $name -Action $action -Trigger $triggers -Settings $settings -Principal $principal `
            -Description $desc | Out-Null
    } catch {
        Register-ScheduledTask -TaskName $name -Action $action -Trigger $triggers -Settings $settings -Description $desc | Out-Null
        Write-Warning "Registered Interactive (S4U needs admin). Run tools\s4u\2-FIX-run-when-signed-out.cmd so it runs when signed out."
    }
}
$t = Get-ScheduledTask -TaskName $name
"Logon: $($t.Principal.LogonType)  Priority: $($t.Settings.Priority)  Triggers: $($t.Triggers.Count)"
$t | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime | Format-Table -AutoSize | Out-String
if ($Log) { Stop-Transcript | Out-Null }
