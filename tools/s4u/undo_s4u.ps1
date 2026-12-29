# Undo: put every KDP task back exactly as it was before the latest S4U conversion,
# from the XML backups in out\s4u_backup\<latest>\. Only KDP* tasks.
$ErrorActionPreference = "Stop"
$root = "C:\Users\you\kdp-business"
$latest = Get-ChildItem "$root\out\s4u_backup" -Directory | Sort-Object Name | Select-Object -Last 1
if (-not $latest) { "No backup found; nothing undone." | Out-File "$root\out\s4u_backup\undo-result.txt"; exit 1 }
$out = "$root\out\s4u_backup\undo-result-$(Get-Date -Format yyyyMMdd-HHmmss).txt"
"Undo from $($latest.FullName)" | Out-File $out -Encoding utf8
foreach ($f in Get-ChildItem $latest.FullName -Filter "KDP*.xml") {
    $n = $f.BaseName
    try {
        Register-ScheduledTask -TaskName $n -Xml (Get-Content $f.FullName -Raw) -Force | Out-Null
        "RESTORED: $n -> $((Get-ScheduledTask -TaskName $n).Principal.LogonType)" | Out-File $out -Append
    } catch { "FAILED: $n  $($_.Exception.Message)" | Out-File $out -Append }
}
