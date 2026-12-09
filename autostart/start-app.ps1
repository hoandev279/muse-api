# start-app.ps1
# Bật Muse (UI :8331 + API :8332) ở chế độ ẨN, ghi log vào autostart\logs.
# Đang chạy rồi thì bỏ qua, nên Scheduled Task gọi lại mỗi 5 phút (watchdog) vô hại.
# Được gọi gián tiếp qua run-hidden.vbs (không hiện cửa sổ).

$ErrorActionPreference = 'Continue'

$autostart = $PSScriptRoot
$root      = Split-Path -Parent $autostart          # ...\muse-video
$runUi     = Join-Path $root 'run_ui.py'
$logDir    = Join-Path $autostart 'logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

# PHANH TAY: có file autostart\.pause thì không bật gì cả. Watchdog chạy lại mỗi 5
# phút, nên khi cần tắt app để sửa/khởi động lại bằng tay thì phải có cách chặn,
# không thì nó tự bật lại giữa chừng. Xong việc thì xoá file này đi.
$pauseFile = Join-Path $autostart '.pause'
if (Test-Path $pauseFile) {
    Write-Host "[skip] co $pauseFile -> khong bat (xoa file nay de bat lai)"
    return
}

function Test-Listening([int]$Port) {
    try { Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop | Out-Null; return $true }
    catch { return $false }
}

# Cổng chưa mở nhưng tiến trình đã có = app đang khởi động (chờ SQL, nạp session).
# Chỉ xét cổng thì lượt watchdog kế tiếp sẽ bật thêm một bản nữa.
function Test-AppProcess {
    $procs = Get-CimInstance Win32_Process -Filter "Name like 'python%'" -ErrorAction SilentlyContinue
    return [bool]($procs | Where-Object { $_.CommandLine -and $_.CommandLine.Contains($runUi) })
}

if ((Test-Listening 8331) -or (Test-AppProcess)) {
    Write-Host "[muse] dang chay -> bo qua"
    return
}

# Dữ liệu nằm trên .\SQLEXPRESS: app gặp SQL chưa lên là thoát luôn ("Lỗi database").
# Task chạy ngay lúc đăng nhập, SQL thường còn đang khởi động nên phải chờ.
function Wait-SqlReady([int]$TimeoutSec = 150) {
    $svc = Get-Service -Name 'MSSQL$SQLEXPRESS' -ErrorAction SilentlyContinue
    if (-not $svc) { return $true }
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        $svc.Refresh()
        if ($svc.Status -eq 'Running') {
            $conn = New-Object System.Data.SqlClient.SqlConnection `
                'Server=.\SQLEXPRESS;Database=master;Integrated Security=true;Connect Timeout=5'
            try { $conn.Open(); return $true } catch { } finally { $conn.Dispose() }
        }
        Start-Sleep -Seconds 5
    }
    return $false
}

if (-not (Wait-SqlReady 150)) {
    # Vẫn bật: có chết thì lượt watchdog 5 phút sau sẽ thử lại.
    Write-Host "[muse] SQLEXPRESS chua san sang sau 150s -> van bat"
}

# Ưu tiên python trong .venv nếu có, không thì python trên PATH.
$py = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $py)) {
    $g = Get-Command python -ErrorAction SilentlyContinue
    $py = if ($g) { $g.Source } else { 'python' }
}

# Giữ log của lần chạy trước: watchdog bật lại sau khi app chết, ghi đè thẳng thì
# mất đúng dòng lỗi cần đọc.
$outLog = Join-Path $logDir 'app.out.log'
$errLog = Join-Path $logDir 'app.err.log'
foreach ($log in $outLog, $errLog) {
    if (Test-Path $log) { Move-Item $log ($log -replace '\.log$', '.prev.log') -Force }
}

# Output bị chuyển vào file thì Python dùng bảng mã ANSI, tiếng Việt trong log thành rác.
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'

Start-Process -FilePath $py -ArgumentList ('"{0}"' -f $runUi) `
    -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardOutput $outLog -RedirectStandardError $errLog
Write-Host "[muse] dang khoi dong..."
