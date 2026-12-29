# Registers the AI night window (AK-70, AK-92) in Windows Task Scheduler: "KDP AI night window".
# Runs the AI Content Reviewer on posts due in the next 48 h (and the AK-60 writer pilot once) while the
# laptop is quiet: after the 03:00 Drive backup, finished by 07:00, before the 07:30 marketing run.
#
# Triggers (AK-92):
#   - daily 03:30: the night window (reviewer + pilot, until 07:00);
#   - when the laptop wakes from sleep (System log, Power-Troubleshooter event 1), 2 min after waking;
#   - every hour (from 00:10): a short catch-up for posts still without an AI verdict.
# Outside 03:30-07:00 the script only catches up: it starts an AI job only if memory is above the floor,
# otherwise it exits within ~3 min and the next wake/hourly run tries again. One instance at a time.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_ai_night_window.ps1 [-Python C:\path\pythonw.exe] [-At 03:30]
#   Start-ScheduledTask -TaskName "KDP AI night window"                        # run it now (catch-up outside 03:30-07:00)
#   Unregister-ScheduledTask -TaskName "KDP AI night window" -Confirm:$false    # to remove
#
# If the task already exists, only its triggers and settings are updated, so it stays S4U ("run whether
# signed in or not"). A NEW task is registered Interactive: then run tools\s4u\2-FIX-run-when-signed-out.cmd.
# Runs on battery. It does not wake the laptop. Stopped after 4 h whatever happens.
# State: data\state\ai_night_window.json.
param([string]$Python = "", [string]$At = "03:30", [string]$Log = "")
$ErrorActionPreference = "Stop"
if ($Log) { Start-Transcript -Path $Log -Force | Out-Null }
$name = "KDP AI night window"
$root = Split-Path -Parent $PSScriptRoot
# The task always points at the MAIN folder (worktrees come and go).
if ($root -like "*\.claude\worktrees\*") { $root = $root.Substring(0, $root.IndexOf("\.claude\worktrees\")) }
if (-not (Test-Path "$root\tools\agents\ai_night_window.py")) { Write-Warning "$root\tools\agents\ai_night_window.py is not there yet: merge the branch first." }

$night = New-ScheduledTaskTrigger -Daily -At $At
$hourly = New-ScheduledTaskTrigger -Daily -At "00:10"
$hourly.Repetition = (New-ScheduledTaskTrigger -Once -At "00:10" -RepetitionInterval (New-TimeSpan -Hours 1) `
    -RepetitionDuration (New-TimeSpan -Hours 23 -Minutes 55)).Repetition
$cls = Get-CimClass -ClassName MSFT_TaskEventTrigger -Namespace Root/Microsoft/Windows/TaskScheduler
$wake = New-CimInstance -CimClass $cls -ClientOnly
$wake.Enabled = $true
$wake.Delay = "PT2M"                       # let the laptop settle after waking
$wake.Subscription = '<QueryList><Query Id="0" Path="System"><Select Path="System">*[System[Provider[@Name=''Microsoft-Windows-Power-Troubleshooter''] and EventID=1]]</Select></Query></QueryList>'
$triggers = @($night, $wake, $hourly)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -Priority 4 -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 4)
$desc = "AK-70/AK-92: AI Content Reviewer for the next 48 h at 03:30 (plus the AK-60 writer pilot once); catch-up on wake and hourly when memory allows"

$existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
if ($existing) {
    # Keep the action and the S4U principal; replace triggers and settings only.
    $existing.Triggers = $triggers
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
        -Argument "`"$root\tools\agents\ai_night_window.py`" run"
    Register-ScheduledTask -TaskName $name -Action $action -Trigger $triggers -Settings $settings -Description $desc | Out-Null
    Write-Warning "New task registered Interactive. Run tools\s4u\2-FIX-run-when-signed-out.cmd so it runs when signed out."
}
$t = Get-ScheduledTask -TaskName $name
"Logon: $($t.Principal.LogonType)  Priority: $($t.Settings.Priority)  Triggers: $($t.Triggers.Count)"
$t | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime | Format-Table -AutoSize | Out-String
if ($Log) { Stop-Transcript | Out-Null }
