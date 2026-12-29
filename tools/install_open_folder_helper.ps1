# AK-88b: lets the signed-out dashboard open File Explorer on the owner's desktop (the 📁 / 📂 buttons).
# Registers ONE task, "Kettle and Crayon Open folder", that signs in as the owner ONLY while she is signed in
# (Interactive, so it has her desktop) and only runs when the dashboard starts it by hand. No trigger, no
# password, no admin. Deliberately not named KDP*, so the S4U checks and 2-FIX never touch it. Never touches PRV-*.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_open_folder_helper.ps1
#   powershell -ExecutionPolicy Bypass -File tools\install_open_folder_helper.ps1 -Uninstall
# Run from the MAIN folder (C:\Users\you\kdp-business), not a worktree.
param([string]$Python = "", [string]$Root = "", [switch]$Uninstall)
$ErrorActionPreference = "Stop"
$name = "Kettle and Crayon Open folder"
if ($Uninstall) {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) { Unregister-ScheduledTask -TaskName $name -Confirm:$false }
    "Removed: $name"; return
}
if (-not $Root) { $Root = Split-Path -Parent $PSScriptRoot }
if ($Root -like "*\.claude\worktrees\*") { Write-Warning "Installing from a worktree ($Root). Re-run from the main folder after merging." }
if (-not $Python) {
    $found = Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\pythonw.exe", "C:\Program Files\Python3*\pythonw.exe" `
        -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1
    if (-not $found) { throw "No regular pythonw.exe found. Pass -Python <full path>." }
    $Python = $found.FullName
}
if ($Python -like "*\WindowsApps\*") { throw "That is the Microsoft Store Python alias, which hangs under Task Scheduler." }
$helper = Join-Path $Root "tools\open_folder_helper.py"
$action = New-ScheduledTaskAction -Execute $Python -Argument "`"$helper`" --root `"$Root`"" -WorkingDirectory $Root
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances Parallel -ExecutionTimeLimit (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action $action -Settings $settings -Principal $principal -Force | Out-Null
$t = Get-ScheduledTask -TaskName $name
"Installed: $name (logon type $($t.Principal.LogonType)). Start it with: schtasks /run /tn `"$name`""
