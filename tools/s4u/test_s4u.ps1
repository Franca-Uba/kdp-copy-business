# One-off proof test: can a KDP job run when the owner is signed out (S4U, no stored password)?
# Creates "KDP S4U test", runs it once (Python + libraries + a tiny `claude -p` reply + internet),
# waits for the result, then deletes the test task. Changes NO real KDP task.
$ErrorActionPreference = "Stop"
$root   = "C:\Users\you\kdp-business"
$py     = "C:\Users\you\AppData\Local\Programs\Python\Python313\pythonw.exe"
$probe  = "$root\out\s4u_test\probe.py"
$result = "$root\out\s4u_test\result.json"
$log    = "$root\out\s4u_test\test_log.txt"
Remove-Item $result -ErrorAction SilentlyContinue
"$(Get-Date -Format s) test start (user $env:USERDOMAIN\$env:USERNAME)" | Out-File $log -Encoding utf8
try {
    $act = New-ScheduledTaskAction -Execute $py -Argument "`"$probe`""
    $pr  = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType S4U -RunLevel Limited
    $set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Priority 4 -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
    Register-ScheduledTask -TaskName "KDP S4U test" -Action $act -Principal $pr -Settings $set -Force | Out-Null
    Start-ScheduledTask -TaskName "KDP S4U test"
    for ($i = 0; $i -lt 60 -and -not (Test-Path $result); $i++) { Start-Sleep -Seconds 5 }
    if (Test-Path $result) { "result written:" | Out-File $log -Append; Get-Content $result | Out-File $log -Append }
    else { "NO RESULT after 5 minutes (task info: $((Get-ScheduledTaskInfo -TaskName 'KDP S4U test').LastTaskResult))" | Out-File $log -Append }
} catch {
    "TEST ERROR: $($_.Exception.Message)" | Out-File $log -Append
} finally {
    Unregister-ScheduledTask -TaskName "KDP S4U test" -Confirm:$false -ErrorAction SilentlyContinue
    "$(Get-Date -Format s) test task removed" | Out-File $log -Append
}
