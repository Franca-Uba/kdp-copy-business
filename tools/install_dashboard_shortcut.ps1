# Puts a "KDP Dashboard" shortcut on the desktop (AK-14).
# Double-clicking it starts the dashboard if it is not already running and
# opens it in the browser at http://127.0.0.1:8770/today. Re-running replaces it.
#
#   powershell -ExecutionPolicy Bypass -File tools\install_dashboard_shortcut.ps1
#   powershell -ExecutionPolicy Bypass -File tools\install_dashboard_shortcut.ps1 -DataRoot C:\Users\you\kdp-business
#
# -DataRoot is the project folder whose data/archive.db, .env and out/ the
# dashboard reads. It defaults to the folder this script lives in.
param([string]$DataRoot = (Split-Path -Parent $PSScriptRoot))
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$python = (& python -c "import sys; print(sys.executable)").Trim()
$pythonw = Join-Path (Split-Path $python) "pythonw.exe"
if (-not (Test-Path $pythonw)) { $pythonw = $python }
$lnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "KDP Dashboard.lnk"
$ws = New-Object -ComObject WScript.Shell
$s = $ws.CreateShortcut($lnk)
$s.TargetPath = $pythonw
$s.Arguments = "`"$root\tools\dashboard.py`" --open --root `"$DataRoot`""
$s.WorkingDirectory = $root
$s.IconLocation = "$env:SystemRoot\System32\imageres.dll,186"
$s.Description = "KDP colouring-book business dashboard (AK-14)"
$s.Save()
"Shortcut: $lnk"
"Runs:     $pythonw $($s.Arguments)"
