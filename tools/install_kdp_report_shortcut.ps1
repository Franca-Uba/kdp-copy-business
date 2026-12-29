# AK-39 / AK-181: puts two icons on the desktop.
#   "Drop KDP report here"  drag the KDP report onto it: imports at once and shows the result
#                           (tools\import_kdp_report.cmd).
#   "KDP report inbox"      the folder data\kdp_reports\inbox. A file saved or dragged here is
#                           imported within 10 minutes by the Supervisor run, no command needed.
# Run from the MAIN checkout (not a worktree). Safe to run again: it just rewrites both icons.
#   powershell -ExecutionPolicy Bypass -File tools\install_kdp_report_shortcut.ps1
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$inbox = Join-Path $root "data\kdp_reports\inbox"
New-Item -ItemType Directory -Force $inbox | Out-Null
$desk = [Environment]::GetFolderPath("Desktop")
$sh = New-Object -ComObject WScript.Shell

$lnk = Join-Path $desk "Drop KDP report here.lnk"
$s = $sh.CreateShortcut($lnk)
$s.TargetPath = Join-Path $root "tools\import_kdp_report.cmd"
$s.WorkingDirectory = $root
$s.Description = "Drag your KDP report onto this icon to import copies sold and royalty (AK-39)"
$s.IconLocation = "$env:SystemRoot\System32\imageres.dll,176"
$s.Save()
Write-Output "Created $lnk"

$lnk2 = Join-Path $desk "KDP report inbox.lnk"
$s2 = $sh.CreateShortcut($lnk2)
$s2.TargetPath = $inbox
$s2.Description = "Put the downloaded KDP report here; it is imported within 10 minutes (AK-181)"
$s2.IconLocation = "$env:SystemRoot\System32\imageres.dll,3"
$s2.Save()
Write-Output "Created $lnk2"
