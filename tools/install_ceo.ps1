# Registers the G0 CEO agent / Chief of Staff (AK-71) in Windows Task Scheduler. Two tasks:
#   "KDP CEO rounds"  daily 08:20 (after the 08:00 Desk Lead): checklist, decisions, cards, note. Code only, seconds.
#   "KDP CEO review"  daily 04:40 (inside the AI night window): one read-only AI job through ai_runtime,
#                     inside the shared daily cap. Waits its turn behind the reviewer (one claude at a time).
# Re-running replaces both. Run it from the MAIN folder (C:\Users\you\kdp-business), not a worktree.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_ceo.ps1 [-Python C:\path\pythonw.exe]
#   Start-ScheduledTask -TaskName "KDP CEO rounds"                              # run it now
#   Unregister-ScheduledTask -TaskName "KDP CEO rounds" -Confirm:$false          # to remove (same for "KDP CEO review")
#
# Writes only data\state\g0_ceo.json, data\needs\g0_ceo.json and data\ceo\*. Log: out\ceo.log.
param([string]$Python = "C:\Users\you\AppData\Local\Programs\Python\Python313\pythonw.exe",
      [string]$RoundsAt = "08:20", [string]$ReviewAt = "04:40")
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
if ($root -like "*\.claude\worktrees\*") { Write-Warning "Installing from a worktree ($root). Re-run from the main folder after merging." }
if (-not (Test-Path $Python)) { throw "pythonw.exe not found at $Python. Pass -Python <full path>." }
if ($Python -like "*\WindowsApps\*") { throw "That is the Microsoft Store Python alias, which hangs under Task Scheduler." }
New-Item -ItemType Directory -Force (Join-Path $root "out") | Out-Null
$script = "`"$root\tools\agents\g0_ceo.py`""
$log = "--log `"$root\out\ceo.log`""

$a1 = New-ScheduledTaskAction -Execute $Python -WorkingDirectory $root -Argument "$script rounds $log"
$t1 = New-ScheduledTaskTrigger -Daily -At $RoundsAt
$s1 = New-ScheduledTaskSettingsSet -StartWhenAvailable -Priority 5 -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
Register-ScheduledTask -TaskName "KDP CEO rounds" -Action $a1 -Trigger $t1 -Settings $s1 `
    -Description "AK-71: Chief of Staff daily rounds - checklist, decisions under the rules file, cards, note" -Force | Out-Null

$a2 = New-ScheduledTaskAction -Execute $Python -WorkingDirectory $root -Argument "$script judge $log"
$t2 = New-ScheduledTaskTrigger -Daily -At $ReviewAt
$s2 = New-ScheduledTaskSettingsSet -StartWhenAvailable -Priority 6 -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 40)
Register-ScheduledTask -TaskName "KDP CEO review" -Action $a2 -Trigger $t2 -Settings $s2 `
    -Description "AK-71: Chief of Staff nightly review - one read-only AI job through ai_runtime" -Force | Out-Null

"Python: $Python"
Get-ScheduledTask -TaskName "KDP CEO*" | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime | Format-Table -AutoSize | Out-String
