# register-autostart-task.ps1
# Cài auto-start bằng SCHEDULED TASK: bật Muse (ẩn) mỗi khi ĐĂNG NHẬP Windows, và
# watchdog mỗi 5 phút bật lại nếu app chết. KHÔNG cần admin, KHÔNG lưu mật khẩu.
# Chạy 1 lần: chuột phải -> Run with PowerShell.
#
# Phải chạy dưới chính user này, kiểu Interactive: session và mật khẩu trong SQL
# được mã hoá DPAPI theo user, task chạy kiểu khác (S4U, SYSTEM) sẽ không giải mã được.

$ErrorActionPreference = 'Stop'

$taskName = 'MuseVideoAutoStart'
$vbs      = Join-Path $PSScriptRoot 'run-hidden.vbs'
if (-not (Test-Path $vbs)) { throw "Không thấy $vbs" }

# Xoá task cũ trùng tên (nếu có) rồi tạo lại.
Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue | Unregister-ScheduledTask -Confirm:$false

$action  = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument ('"{0}"' -f $vbs) -WorkingDirectory $PSScriptRoot
$triggerLogon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
# WATCHDOG là trigger "Once" riêng, KHÔNG gắn Repetition vào trigger At Log On: lịch
# lặp gắn vào đó chỉ bắt đầu tính từ lần đăng nhập kế tiếp. Mốc 00:00 hôm nay (quá
# khứ) để nó hiệu lực ngay.
$triggerWatch = New-ScheduledTaskTrigger -Once -At (Get-Date).Date `
    -RepetitionInterval (New-TimeSpan -Minutes 5) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$trigger = @($triggerLogon, $triggerWatch)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -Hidden `
    -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal `
    -Description 'Auto-start Muse Media Generator (UI :8331 + API :8332) khi đăng nhập, watchdog 5 phút (ẩn).' | Out-Null

Write-Host "OK: đã tạo Scheduled Task '$taskName' (At Log On + watchdog 5 phút)."
Write-Host "Chạy thử ngay:  Start-ScheduledTask -TaskName '$taskName'"
