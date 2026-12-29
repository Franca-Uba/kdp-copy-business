# AK-191: registers "KDP Self-repair": every 30 minutes (and 5 minutes after the laptop wakes) it reads what the
# Supervisor found and fixes what it can by itself: a scripted fix for known failures, and for a NEW crash in our
# own code a headless Claude Code fixer in a scratch copy, merged into main only when every code gate passes
# (tools\agents\g0_self_repair.py).
#
#   powershell -ExecutionPolicy Bypass -File tools\install_self_repair.ps1 [-Python C:\path\pythonw.exe]
#   Start-ScheduledTask -TaskName "KDP Self-repair"                         # run it now
#
# S4U ("run whether signed in or not", no stored password) needs admin. Run as admin it registers S4U at
# priority 4 directly; otherwise it registers Interactive and says so: then run
# tools\s4u\2-FIX-run-when-signed-out.cmd once (safe to repeat). Re-running keeps an existing S4U principal.
# Log: out\self_repair.log (one line per run). Never touches PRV-* tasks.
param([string]$Python = "", [string]$Log = "")
$ErrorActionPreference = "Stop"
if ($Log) { Start-Transcript -Path $Log -Force | Out-Null }
$name = "KDP Self-repair"
$root = Split-Path -Parent $PSScriptRoot
if ($root -like "*\.claude\worktrees\*") { $root = $root.Substring(0, $root.IndexOf("\.claude\worktrees\")) }
if (-not (Test-Path "$root\tools\agents\g0_self_repair.py")) { Write-Warning "$root\tools\agents\g0_self_repair.py is not there yet: merge the branch first." }

$every = New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddMinutes(7) -RepetitionInterval (New-TimeSpan -Minutes 30)
$cls = Get-CimClass -ClassName MSFT_TaskEventTrigger -Namespace Root/Microsoft/Windows/TaskScheduler
$wake = New-CimInstance -CimClass $cls -ClientOnly
$wake.Enabled = $true
$wake.Delay = "PT5M"
$wake.Subscription = '<QueryList><Query Id="0" Path="System"><Select Path="System">*[System[Provider[@Name=''Microsoft-Windows-Power-Troubleshooter''] and EventID=1]]</Select></Query></QueryList>'
$triggers = @($every, $wake)
# 120 min: one AI fix (25) + the full test suite (~30-45) + the job's own re-run; a pass with nothing to fix takes seconds
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -Priority 4 -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 120)
$desc = "AK-191: fixes what the Supervisor found, by itself: scripted fixes for known failures, a gated AI code fix for new crashes"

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
        -Argument "`"$root\tools\agents\g0_self_repair.py`" run --log `"$root\out\self_repair.log`""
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
