# Always-on KDP dashboard (AK-50), like the private system's "Live dashboard" Start-menu entry.
# Re-running replaces everything, so it is safe after moving the folder or merging.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_dashboard_autostart.ps1
#   powershell -ExecutionPolicy Bypass -File tools\install_dashboard_autostart.ps1 -Uninstall
#   (tests only) ... -Port 8771 -Suffix " test"      # separate names, pid file and port; leaves 8770 alone
#
# Installs three things, all running tools\dashboard_keeper.py with a regular pythonw.exe (no window):
#   1. Start menu  "KDP Live dashboard"      -> keeper ensure --open  (starts it if needed, opens the browser)
#   2. Task        "KDP Dashboard autostart" -> keeper ensure at logon (falls back to a Startup-folder
#                                              shortcut if Windows refuses a logon task without admin)
#   3. Task        "KDP Dashboard watchdog"  -> keeper ensure every 5 minutes. Restarts the dashboard only if
#                                              port 8770 is not answering, and kills only the PID in
#                                              data\dashboard.pid after checking it is dashboard.py. Never by name.
# Only touches tasks named "KDP Dashboard*". Never touches PRV-* tasks or port 8765.
#
# Run it from the MAIN folder (C:\Users\you\kdp-business), not a Claude worktree: worktrees are deleted
# after merging and the tasks would point at nothing. The Truth Auditor flags that.
param([int]$Port = 8770, [string]$Suffix = "", [string]$Python = "", [string]$DataRoot = "", [switch]$Uninstall)
$ErrorActionPreference = "Stop"
if ($Port -eq 8765) { throw "8765 is the private dashboard's port." }
$root = Split-Path -Parent $PSScriptRoot
if (-not $DataRoot) { $DataRoot = $root }
$autoName = "KDP Dashboard autostart$Suffix"
$dogName = "KDP Dashboard watchdog$Suffix"
$menu = Join-Path ([Environment]::GetFolderPath("Programs")) "KDP Live dashboard$Suffix.lnk"
$startup = Join-Path ([Environment]::GetFolderPath("Startup")) "KDP Dashboard autostart$Suffix.lnk"

if ($Uninstall) {
    foreach ($n in @($autoName, $dogName)) {
        if (Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue) { Unregister-ScheduledTask -TaskName $n -Confirm:$false }
    }
    Remove-Item $menu, $startup -ErrorAction SilentlyContinue
    "Removed: $autoName, $dogName, Start-menu and Startup shortcuts"
    return
}

if ($root -like "*\.claude\worktrees\*") { Write-Warning "Installing from a worktree ($root). Re-run from the main folder after merging." }
if (-not $Python) {
    # Same rule as the Desk Lead (AK-26): a regular pythonw, never the Store alias (it hangs under Task Scheduler).
    $found = Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\pythonw.exe", "C:\Program Files\Python3*\pythonw.exe" `
        -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1
    if (-not $found) { throw "No regular pythonw.exe found. Install Python from python.org, or pass -Python <full path>." }
    $Python = $found.FullName
}
if ($Python -like "*\WindowsApps\*") { throw "That is the Microsoft Store Python alias, which hangs under Task Scheduler." }
if (-not (Test-Path $Python)) { throw "Not found: $Python" }
# The dashboard is stdlib-only, so this Python needs no packages. (numpy/PIL/pypdf live in the Store
# Python's user site-packages and are only needed by the book scripts, not here.)

$keeper = Join-Path $root "tools\dashboard_keeper.py"
$args_ = "`"$keeper`" ensure --port $Port --root `"$DataRoot`""
New-Item -ItemType Directory -Force (Join-Path $root "out") | Out-Null

# 1. Start-menu entry
$ws = New-Object -ComObject WScript.Shell
$s = $ws.CreateShortcut($menu)
$s.TargetPath = $Python
$s.Arguments = "$args_ --open"
$s.WorkingDirectory = $root
$s.IconLocation = "$env:SystemRoot\System32\imageres.dll,186"
$s.Description = "Starts the KDP business dashboard if needed and opens it (AK-50)"
$s.Save()

# Priority 4 = normal; Task Scheduler's default 7 starves runs on this low-RAM laptop (AK-26).
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -Priority 4 -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 3)
$action = New-ScheduledTaskAction -Execute $Python -Argument $args_ -WorkingDirectory $root

# 2. Logon autostart
$autoHow = "task"
try {
    $logon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
    Register-ScheduledTask -TaskName $autoName -Action $action -Trigger $logon -Settings $settings `
        -Description "AK-50: starts the KDP dashboard (hidden) when the owner logs in" -Force | Out-Null
    Remove-Item $startup -ErrorAction SilentlyContinue
} catch {
    $autoHow = "Startup-folder shortcut (logon task needs admin: $($_.Exception.Message))"
    $st = $ws.CreateShortcut($startup)
    $st.TargetPath = $Python; $st.Arguments = $args_; $st.WorkingDirectory = $root; $st.WindowStyle = 7
    $st.Save()
}

# 3. Watchdog every 5 minutes, forever
$every = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
Register-ScheduledTask -TaskName $dogName -Action $action -Trigger $every -Settings $settings `
    -Description "AK-50: restarts the KDP dashboard only if port $Port is not answering; kills only its own PID" -Force | Out-Null

"Python:     $Python"
"Start menu: $menu"
"Autostart:  $autoHow"
Get-ScheduledTask -TaskName $dogName | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime | Format-Table -AutoSize | Out-String
