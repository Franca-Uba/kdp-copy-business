# Registers "KDP Research to Concept" (AK-99) in Windows Task Scheduler.
# Daily 08:40, before the 09:15 Backlog Builder:
#   1. AI Seed Writer (g1_seed_writer) refreshes data\backlog_seeds.json from the research agents'
#      latest output and our own post and sales results. It makes no AI call when the research is unchanged.
#   2. Backlog rebuild (g1_backlog run; free, no Canopy).
#   3. AI Concept Writer stage (g2_concept_ai) drafts the page plan for the top candidate (data\plans\<id>.json).
#      It makes no AI call while the current plan still passes.
# AI jobs are Sonnet through ai_runtime (memory floor, daily cap, P2 in the usage governor). It never calls Canopy.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_research_to_concept.ps1 [-Python C:\path\pythonw.exe]
#   Start-ScheduledTask -TaskName "KDP Research to Concept"                        # run it now
#   Unregister-ScheduledTask -TaskName "KDP Research to Concept" -Confirm:$false    # to remove
#
# If the task already exists, only its triggers and settings are updated, so it stays S4U.
# A NEW task is registered Interactive: then run tools\s4u\2-FIX-run-when-signed-out.cmd (safe to repeat).
# Priority 4, start when available (a missed 08:40 runs at the next wake), stopped after 40 min.
# Log: data\research_to_concept.log
param([string]$Python = "", [string]$At = "08:40")
$ErrorActionPreference = "Stop"
$name = "KDP Research to Concept"
$root = Split-Path -Parent $PSScriptRoot
if ($root -like "*\.claude\worktrees\*") { $root = $root.Substring(0, $root.IndexOf("\.claude\worktrees\")) }
if (-not (Test-Path "$root\tools\agents\g2_concept_ai.py")) { Write-Warning "$root\tools\agents\g2_concept_ai.py is not there yet: merge AK-99 first." }

$trigger = New-ScheduledTaskTrigger -Daily -At $At
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -Priority 4 -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 40)
$desc = "AK-99: research -> AI backlog seeds -> backlog -> AI page plan for the top candidate (Sonnet, P2; no Canopy)"

$existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
if ($existing) {
    $existing.Triggers = @($trigger)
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
        -Argument "`"$root\tools\agents\g2_concept_ai.py`" --log `"$root\data\research_to_concept.log`" daily"
    Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Description $desc | Out-Null
    Write-Warning "New task registered Interactive. Run tools\s4u\2-FIX-run-when-signed-out.cmd so it runs when signed out."
}
$t = Get-ScheduledTask -TaskName $name
"Logon: $($t.Principal.LogonType)  Priority: $($t.Settings.Priority)  Triggers: $($t.Triggers.Count)"
