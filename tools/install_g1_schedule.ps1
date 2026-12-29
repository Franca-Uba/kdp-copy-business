# Registers the two G1 demand agents in Windows Task Scheduler (AK-27, AK-28).
# Re-running replaces the tasks, so it is safe to run again after moving the folder.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_g1_schedule.ps1
#   powershell -ExecutionPolicy Bypass -File tools\install_g1_schedule.ps1 -Root C:\path\to\kdp-business
#
# To remove:
#   Unregister-ScheduledTask -TaskName "KDP Trend Watcher" -Confirm:$false
#   Unregister-ScheduledTask -TaskName "KDP Keyword Scout" -Confirm:$false
#
# Trend Watcher: daily 08:30, free (no Canopy requests).
# Keyword Scout: Wednesdays 10:00, at most 6 Canopy requests a run; the shared
#   ledger stops it at 15 a month, after which it ranks from its cache.
#   Wednesday keeps it away from the Monday rank sampler.
# "Start when available": a run missed while the laptop was off happens at next boot.
# Priority 4 (normal): Task Scheduler's default (7) also lowers disk priority, and on
# 2026-11-08 that starved Python's own imports for 10+ minutes while other sessions
# were busy. At priority 4 the same run took 6 seconds.
param([string]$Root = (Split-Path -Parent $PSScriptRoot))
$ErrorActionPreference = "Stop"
# Full pythonw.exe path from the regular install, not the Microsoft Store "python" alias:
# the alias took minutes to start under Task Scheduler on 2026-11-08. pythonw has no
# console window; output goes to --log once the agent supports it.
$python = Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\pythonw.exe"
if (-not (Test-Path $python)) { throw "pythonw.exe not found at $python; install Python 3.13 from python.org" }

# Earlier names of these tasks (2026-11-08 morning); replaced by the names below.
foreach ($old in "KDP daily trend watcher", "KDP weekly keyword scout") {
    if (Get-ScheduledTask -TaskName $old -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $old -Confirm:$false
    }
}

function Register-Agent($name, $script, $logName, $trigger, $description, $network) {
    $log = Join-Path $Root "data\$logName"
    $path = "$Root\tools\agents\$script"
    # Python is called directly, like the sampler. (A cmd.exe /c wrapper with >> redirection
    # exited 1 with an empty log under Task Scheduler on 2026-11-08.) --log is added only
    # once the agent in $Root supports it, so this works before and after the merge.
    $taskArgs = "`"$path`""
    if (Select-String -Path $path -Pattern '"--log"' -SimpleMatch -Quiet) { $taskArgs += " --log `"$log`"" }
    $action = New-ScheduledTaskAction -Execute $python -Argument $taskArgs -WorkingDirectory $Root
    if ($network) {
        $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Priority 4 -RunOnlyIfNetworkAvailable `
            -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
    } else {
        $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Priority 4 `
            -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
    }
    Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings `
        -Description $description -Force | Out-Null
}

if (-not (Test-Path "$Root\tools\agents\g1_trend_watcher.py")) { throw "agents not found under $Root" }

Register-Agent "KDP Trend Watcher" "g1_trend_watcher.py" "trend_watcher.log" `
    (New-ScheduledTaskTrigger -Daily -At 8:30am) `
    "AK-28: seasonal calendar + Pinterest Trends; writes data\trends\themes.json" $false
Register-Agent "KDP Keyword Scout" "g1_keyword_scout.py" "keyword_scout.log" `
    (New-ScheduledTaskTrigger -Weekly -DaysOfWeek Wednesday -At 10am) `
    "AK-27: Amazon autocomplete via Canopy (max 15/month); writes data\scout\candidates.json" $true

Get-ScheduledTask -TaskName "KDP Trend Watcher", "KDP Keyword Scout" |
    Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime
