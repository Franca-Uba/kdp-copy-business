# AK-180: registers "KDP Posting canary": every morning at 06:15 (before the 06:45 re-plan and the 07:30 send)
# and 2 minutes after the laptop wakes, it checks that yesterday's posts really went out with none expired;
# if not, it redeploys the website media and fills the days ahead with a fallback post, and opens a Jira
# ticket only if that also fails (tools\agents\g6_canary.py).
#
#   powershell -ExecutionPolicy Bypass -File tools\install_canary.ps1 [-Python C:\path\pythonw.exe] [-At 06:15]
#   Start-ScheduledTask -TaskName "KDP Posting canary"                         # run it now
#
# S4U ("run whether signed in or not", no stored password) needs admin. Run as admin it registers S4U at
# priority 4 directly; otherwise it registers Interactive and says so: then run
# tools\s4u\2-FIX-run-when-signed-out.cmd once (safe to repeat). Re-running keeps an existing S4U principal.
# Log: out\canary.log (one line per run). Never touches PRV-* tasks.
param([string]$Python = "", [string]$At = "06:15", [string]$Log = "")
$ErrorActionPreference = "Stop"
if ($Log) { Start-Transcript -Path $Log -Force | Out-Null }
$name = "KDP Posting canary"
$root = Split-Path -Parent $PSScriptRoot
if ($root -like "*\.claude\worktrees\*") { $root = $root.Substring(0, $root.IndexOf("\.claude\worktrees\")) }
if (-not (Test-Path "$root\tools\agents\g6_canary.py")) { Write-Warning "$root\tools\agents\g6_canary.py is not there yet: merge the branch first." }

$morning = New-ScheduledTaskTrigger -Daily -At $At
$cls = Get-CimClass -ClassName MSFT_TaskEventTrigger -Namespace Root/Microsoft/Windows/TaskScheduler
$wake = New-CimInstance -CimClass $cls -ClientOnly
$wake.Enabled = $true
$wake.Delay = "PT2M"
$wake.Subscription = '<QueryList><Query Id="0" Path="System"><Select Path="System">*[System[Provider[@Name=''Microsoft-Windows-Power-Troubleshooter''] and EventID=1]]</Select></Query></QueryList>'
$triggers = @($morning, $wake)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -Priority 4 -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 50)
$desc = "AK-180: did yesterday's posts go out with none expired? If not: redeploy media, fill empty days, ticket only if that fails"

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
        -Argument "`"$root\tools\agents\g6_canary.py`" run --log `"$root\out\canary.log`""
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
