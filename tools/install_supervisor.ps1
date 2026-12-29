# Registers the G0 Supervisor (AK-77) in Windows Task Scheduler. Re-running replaces the tasks.
# Run it from the MAIN folder (C:\Users\you\kdp-business), not a worktree.
#
#   "KDP Supervisor"              every 10 minutes: did each task run, are its settings right, what triggers each
#                                 agent, stale locks, sleep gaps. Code only, seconds. Once a day and after every
#                                 merge it also runs preflight (libraries of the scheduled Python, incident replays).
#   "KDP Supervisor analyst"      nightly 05:20 (after the 04:40 CEO review): ONE read-only AI job on Sonnet, only when a
#                                 problem matched no known incident. Never above Opus 5.5, never Fable (the owner, 14 Nov 2026).
#   "KDP Supervisor model probe"  nightly 04:15: one read-only AI job on -ProbeModel (default claude-opus-5-5), inside the
#                                 shared daily cap, to measure what that model costs here. Kept at the owner's request
#                                 (14 Nov 2026). Only a model the ceiling allows: Opus 5.5 at most, never Fable.
#                                 An existing probe task is never removed; it is re-registered only when -ProbeModel
#                                 is passed, so the installer never silently changes what the lead set up.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_supervisor.ps1 [-Python C:\path\pythonw.exe] [-ProbeModel claude-opus-5-5]
#   Start-ScheduledTask -TaskName "KDP Supervisor"                                # run it now
#   Unregister-ScheduledTask -TaskName "KDP Supervisor" -Confirm:$false            # to remove
#
# Writes data\state\g0_supervisor.json, data\needs\g0_supervisor.json, data\supervisor\*. Log: out\supervisor.log.
param([string]$Python = "C:\Users\you\AppData\Local\Programs\Python\Python313\pythonw.exe",
      [int]$EveryMinutes = 10, [string]$AnalystAt = "05:20",
      [string]$ProbeModel = "claude-opus-5-5", [string]$ProbeAt = "04:15")
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
if ($root -like "*\.claude\worktrees\*") { Write-Warning "Installing from a worktree ($root). Re-run from the main folder after merging." }
if (-not (Test-Path $Python)) { throw "pythonw.exe not found at $Python. Pass -Python <full path>." }
if ($Python -like "*\WindowsApps\*") { throw "That is the Microsoft Store Python alias, which hangs under Task Scheduler." }
# the owner's ceiling (14 Nov 2026): Opus 5.5 at most, never Fable. Checked before ANY task is touched.
if ($ProbeModel -match "(?i)fable|mythos") { throw "Refused: '$ProbeModel' is above the model ceiling (never Fable). Use claude-opus-5-5 or lower." }
$PyCon = $Python -replace '(?i)pythonw\.exe$', 'python.exe'   # pythonw does not wait or return an exit code
& $PyCon -c "import sys; sys.path[:0] = [r'$root\tools\agents', r'$root\tools']; import g0_ceo_policy as p; sys.exit(0 if p.model_allowed(sys.argv[1])[0] else 3)" $ProbeModel
if ($LASTEXITCODE -ne 0) { throw "Refused: '$ProbeModel' is not allowed by the model ceiling (Opus 5.5 at most). Nothing was changed." }
New-Item -ItemType Directory -Force (Join-Path $root "out") | Out-Null
$script = "`"$root\tools\agents\g0_supervisor.py`""
$log = "--log `"$root\out\supervisor.log`""

$action = New-ScheduledTaskAction -Execute $Python -WorkingDirectory $root -Argument "$script run $log"
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes $EveryMinutes)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -Priority 6 -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 9)
Register-ScheduledTask -TaskName "KDP Supervisor" -Action $action -Trigger $trigger -Settings $settings `
    -Description "AK-77: the agent of agents - every task ran, did its job, and every incident has a proven check" -Force | Out-Null

# Preflight: slow (reads every task, loads every library, replays the incidents), so it has its own task.
# Daily at 07:10; the 10-minute run also starts it after a merge. The 10-minute run itself stops reading
# Task Scheduler after 2 minutes whatever happens, so it always finishes and writes its findings.
$fa = New-ScheduledTaskAction -Execute $Python -WorkingDirectory $root -Argument "$script preflight $log"
$ft = New-ScheduledTaskTrigger -Daily -At "07:10"
$fs = New-ScheduledTaskSettingsSet -StartWhenAvailable -Priority 7 -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 40)
Register-ScheduledTask -TaskName "KDP Supervisor preflight" -Action $fa -Trigger $ft -Settings $fs `
    -Description "AK-77: daily and after merges - libraries of the scheduled Python, every task's settings, incident replays" -Force | Out-Null

$aa = New-ScheduledTaskAction -Execute $Python -WorkingDirectory $root -Argument "$script analyst $log"
$at = New-ScheduledTaskTrigger -Daily -At $AnalystAt
$as = New-ScheduledTaskSettingsSet -StartWhenAvailable -Priority 6 -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
Register-ScheduledTask -TaskName "KDP Supervisor analyst" -Action $aa -Trigger $at -Settings $as `
    -Description "AK-77: nightly incident analyst - one read-only Sonnet job, only when a problem matched no known incident" -Force | Out-Null
# Model probe: kept (the owner, 14 Nov 2026). Never removed here. Registered when missing, or re-registered when
# -ProbeModel is passed on purpose; otherwise the existing task is left exactly as it is.
$probeExists = [bool](Get-ScheduledTask -TaskName "KDP Supervisor model probe" -ErrorAction SilentlyContinue)
if (-not $probeExists -or $PSBoundParameters.ContainsKey("ProbeModel")) {
    $pa = New-ScheduledTaskAction -Execute $Python -WorkingDirectory $root -Argument "$script probe-model $ProbeModel $log"
    $pt = New-ScheduledTaskTrigger -Daily -At $ProbeAt
    $ps = New-ScheduledTaskSettingsSet -StartWhenAvailable -Priority 6 -MultipleInstances IgnoreNew `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
    Register-ScheduledTask -TaskName "KDP Supervisor model probe" -Action $pa -Trigger $pt -Settings $ps `
        -Description "AK-77: nightly read-only AI job on $ProbeModel to measure its cost here (Opus 5.5 at most, never Fable)" -Force | Out-Null
    "Model probe: $ProbeModel nightly at $ProbeAt"
} else { "Model probe: left as it is (pass -ProbeModel to change it)" }

"Python: $Python"
Get-ScheduledTask -TaskName "KDP Supervisor*" | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime | Format-Table -AutoSize | Out-String
