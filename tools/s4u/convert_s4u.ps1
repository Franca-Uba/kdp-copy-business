# Make every KDP scheduled task run whether the owner is signed in or not (S4U: no password stored).
# - Only tasks named "KDP*". Never touches PRV-* (private) or anything else.
# - Backs up each task's full settings (XML) BEFORE changing it.
# - Skips tasks that are already S4U, priority 4 and allowed to wake the PC.
# - Sets priority 4 (normal) instead of the Windows default 7.
# - AK-192: sets "Wake the computer to run this task" (WakeToRun), so a sleeping PC still posts.
# - Writes a plain result file. Undo: tools\s4u\UNDO-back-to-signed-in-only.cmd
param([Parameter(Mandatory = $true)][string]$User)
$ErrorActionPreference = "Stop"
$root   = "C:\Users\you\kdp-business"
$stamp  = Get-Date -Format "yyyyMMdd-HHmmss"
$bakDir = "$root\out\s4u_backup\$stamp"
New-Item -ItemType Directory -Force $bakDir | Out-Null
$result = "$root\out\s4u_backup\result-$stamp.txt"
"S4U conversion $stamp for $User" | Out-File $result -Encoding utf8
$changed = 0; $skipped = 0; $failed = 0
foreach ($t in Get-ScheduledTask | Where-Object { $_.TaskName -like "KDP*" -and $_.TaskName -notlike "PRV-*" }) {
    $n = $t.TaskName
    try {
        Export-ScheduledTask -TaskName $n -TaskPath $t.TaskPath | Out-File "$bakDir\$n.xml" -Encoding unicode
        $isS4U = ($t.Principal.LogonType -eq "S4U")
        if ($isS4U -and $t.Settings.Priority -eq 4 -and $t.Settings.WakeToRun) { "SKIP (already S4U, priority 4, wakes the PC): $n" | Out-File $result -Append; $skipped++; continue }
        if (-not $isS4U) { $t.Principal = New-ScheduledTaskPrincipal -UserId $User -LogonType S4U -RunLevel Limited }
        $t.Settings.Priority = 4
        $t.Settings.WakeToRun = $true
        Set-ScheduledTask -InputObject $t | Out-Null
        $after = Get-ScheduledTask -TaskName $n
        "OK: $n  -> $($after.Principal.LogonType), priority $($after.Settings.Priority), wakes the PC: $($after.Settings.WakeToRun)" | Out-File $result -Append
        $changed++
    } catch {
        "FAILED: $n  $($_.Exception.Message)  (backup kept, task unchanged)" | Out-File $result -Append
        $failed++
    }
}
"" | Out-File $result -Append
"Changed $changed, already done $skipped, failed $failed. Backups: $bakDir" | Out-File $result -Append
"Undo: double-click tools\s4u\UNDO-back-to-signed-in-only.cmd" | Out-File $result -Append
