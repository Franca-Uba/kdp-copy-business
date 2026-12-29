# Registers the Backlog Builder (AK-47) in Windows Task Scheduler.
# Re-running replaces the task, so it is safe to run again after moving the folder.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_backlog_schedule.ps1
#   powershell -ExecutionPolicy Bypass -File tools\install_backlog_schedule.ps1 -Root C:\path\to\kdp-business
#
# To remove:
#   Unregister-ScheduledTask -TaskName "KDP Backlog Builder" -Confirm:$false
#
# Daily 09:15: refreshes data\backlog.json, state and needs, then runs Gate 1 (tools\niche_gate.py --n 7,
# 9 Canopy requests each) on the top 3 `needs-gate1` candidates not tried in the last 30 days.
# AK-97 (2026-11-16): daily, not monthly. Canopy is pay-as-you-go (100 free a month, then US$0.01 each); the
# gate1 cap and the US$5 hard stop live in tools\canopy_ledger.py, so the task arguments did not change and
# the registered task needs no re-registration.
# Same settings as install_g1_schedule.ps1 (full pythonw path, priority 4, start when available).
param([string]$Root = (Split-Path -Parent $PSScriptRoot))
$ErrorActionPreference = "Stop"
$python = Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\pythonw.exe"
if (-not (Test-Path $python)) { throw "pythonw.exe not found at $python; install Python 3.13 from python.org" }
$path = "$Root\tools\agents\g1_backlog.py"
if (-not (Test-Path $path)) { throw "g1_backlog.py not found under $Root (merge AK-47 first)" }
$log = Join-Path $Root "data\backlog.log"
$taskArgs = "`"$path`" --log `"$log`" gate1 --live --max 3"
$action = New-ScheduledTaskAction -Execute $python -Argument $taskArgs -WorkingDirectory $Root
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Priority 4 -RunOnlyIfNetworkAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 45)
Register-ScheduledTask -TaskName "KDP Backlog Builder" -Action $action `
    -Trigger (New-ScheduledTaskTrigger -Daily -At 9:15am) -Settings $settings -Force `
    -Description "AK-47/AK-97: refresh the concept backlog daily; Gate 1 on the top 3 untried needs-gate1 candidates daily, inside the Canopy cap (US$5 a month)" | Out-Null
Write-Output "Registered 'KDP Backlog Builder' (daily 09:15; Gate 1 daily inside the Canopy cap) -> $path"
