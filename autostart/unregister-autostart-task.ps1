# unregister-autostart-task.ps1
# Gỡ Scheduled Task auto-start. Không tắt app đang chạy.
$ErrorActionPreference = 'Stop'
$taskName = 'MuseVideoAutoStart'
$t = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($t) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    Write-Host "OK: đã gỡ Scheduled Task '$taskName'."
} else {
    Write-Host "Không thấy Scheduled Task '$taskName' (có thể chưa cài)."
}
