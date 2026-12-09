# Chuyển Muse Media Generator sang máy khác (kèm cấu hình Cloudflare)

Hướng dẫn cho Windows 10/11. Làm theo thứ tự; máy cũ vẫn phục vụ được cho tới bước 6.

| Thành phần | Giá trị |
|---|---|
| Giao diện | `127.0.0.1:8331` → `https://muse-app.nathamedia.xyz` |
| API + máy worker | `0.0.0.0:8332` → `https://muse-api.nathamedia.xyz` |
| Tự khởi động | Scheduled Task `MuseVideoAutoStart` |
| Dữ liệu | `backend = "files"`: file JSON và SQLite trong thư mục project |

> **Không để hai máy chủ chạy cùng lúc.** Hai bản dùng chung cookie, proxy và quota sẽ giẫm lên nhau.

---

## 1. Cài phần mềm trên máy mới

```powershell
winget install Python.Python.3.12
winget install Cloudflare.cloudflared
winget install OpenJS.NodeJS.LTS    # chỉ cần khi phải build lại giao diện
```

Mở lại PowerShell, kiểm tra `python --version` và `cloudflared --version`.

## 2. Dừng app trên máy cũ

Phải dừng trước khi chép để database không bị ghi dở. Đợi batch đang chạy xong, rồi chạy trong thư mục project:

```powershell
New-Item -ItemType File autostart\.pause -Force      # chặn watchdog bật lại
Stop-ScheduledTask -TaskName MuseVideoAutoStart
$p = (Get-NetTCPConnection -LocalPort 8332 -State Listen).OwningProcess
taskkill /PID $p /T /F                               # Stop-ScheduledTask không tắt python
```

Muốn database nhỏ hơn thì dọn job cũ trước khi chép (**xoá vĩnh viễn** job và media quá 3 ngày):

```powershell
python scripts\cleanup_old.py                    # chỉ xem sẽ xoá gì
python scripts\cleanup_old.py --apply --vacuum   # xoá thật
```

## 3. Chép dữ liệu

Nếu được, đặt project ở **đúng đường dẫn như máy cũ**. Lịch sử job lưu đường dẫn tuyệt đối tới ảnh và video; đổi đường dẫn thì job mới vẫn chạy, nhưng file của job cũ không mở được trên giao diện.

```powershell
# Đổi E:\muse-video thành ổ USB hoặc thư mục chia sẻ của bạn
robocopy . E:\muse-video /E /XD node_modules .venv build __pycache__ .pytest_cache logs
```

Thêm `output` vào sau `/XD` nếu không cần mang theo ảnh/video đã tạo. Sau khi chép, kiểm tra máy mới có đủ:

| File / thư mục | Nội dung | Thiếu thì |
|---|---|---|
| `config.toml` | Cấu hình, API key, Telegram | Bên gọi API phải đổi key |
| `sessions\` (cả file ẩn `.account_state.sqlite3`) | Cookie và trạng thái account | Phải nhập lại cookie |
| `proxies.json` | Proxy | Phải nhập lại proxy |
| `ui_users.json` | Tài khoản đăng nhập giao diện | Không đăng nhập được |
| `workers.json` | Các máy worker đã duyệt | Phải duyệt lại từng worker |
| `job_history.sqlite3` (và `-wal`, `-shm` nếu có) | Lịch sử job | Mất lịch sử |
| `asset_library\` | Thư viện ảnh tham chiếu | Mất thư viện |
| `sync_account.json` | Dùng khi build `MuseWorker.exe` | Không nhúng được tài khoản sync |
| `web\dist\` | Giao diện đã build | Build lại (bước 4) |

Chép thêm key CloakBrowser Pro, nằm ngoài thư mục project:

```
%USERPROFILE%\.cloakbrowser\license.key
```

> Các file trên chứa cookie, mật khẩu và key. Chỉ chép qua USB hoặc mạng nội bộ, không gửi qua chat hay đưa lên git công khai, và xoá bản tạm sau khi xong.

Không chép `worker_identity.json` từ máy worker này sang máy khác.

## 4. Cài đặt trên máy mới

Chạy trong thư mục project:

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[ui,dev]"
.\.venv\Scripts\python -m pytest -q
```

Nếu thiếu `web\dist`:

```powershell
cd web
npm ci
npm run build
cd ..
```

Chạy thử (nhớ xoá file `.pause` đã chép sang):

```powershell
Remove-Item autostart\.pause -ErrorAction SilentlyContinue
.\.venv\Scripts\python run_ui.py
```

Mở `http://127.0.0.1:8331`, đăng nhập, kiểm tra tab Account có đủ account và tạo thử 1 ảnh. Lần chạy đầu CloakBrowser tự tải trình duyệt nên sẽ lâu hơn. Xong thì bấm `Ctrl+C`.

Quên mật khẩu giao diện: `.\.venv\Scripts\python scripts\reset_ui_password.py <tên_đăng_nhập>`.

## 5. Bật tự khởi động

```powershell
powershell -ExecutionPolicy Bypass -File autostart\register-autostart-task.ps1
Start-ScheduledTask -TaskName MuseVideoAutoStart
```

Log nằm ở `autostart\logs\app.err.log`.

Task chỉ chạy **sau khi đăng nhập Windows**. Tắt chế độ ngủ để máy không tự ngắt:

```powershell
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
```

Chỉ khi máy khác trong LAN cần gọi thẳng API (PowerShell quyền admin; Cloudflare tunnel không cần bước này):

```powershell
New-NetFirewallRule -DisplayName "Muse API 8332 (LAN)" -Direction Inbound -Protocol TCP -LocalPort 8332 -RemoteAddress LocalSubnet -Action Allow
```

## 6. Cấu hình Cloudflare Tunnel

**Tạo tunnel mới cho máy mới.** Đừng chép tunnel của máy cũ: tunnel đó đang phục vụ cả nhiều hostname của các dự án khác trên máy cũ, chạy nó ở hai máy sẽ làm các dự án đó lỗi chập chờn.

### 6.1. Đăng nhập và tạo tunnel

```powershell
cloudflared tunnel login          # mở trình duyệt, chọn domain nathamedia.xyz
cloudflared tunnel create muse    # in ra TUNNEL_ID và đường dẫn file <TUNNEL_ID>.json
```

### 6.2. Tạo file `%USERPROFILE%\.cloudflared\config.yml`

Thay `<TUNNEL_ID>` và `<USER>`:

```yaml
tunnel: <TUNNEL_ID>
credentials-file: C:\Users\<USER>\.cloudflared\<TUNNEL_ID>.json

ingress:
  # API: chỉ mở /api/*, trang tài liệu và trang chủ
  - hostname: muse-api.nathamedia.xyz
    path: ^/(api/.*|docs|docs/oauth2-redirect|openapi\.json)?$
    service: http://localhost:8332
  - hostname: muse-api.nathamedia.xyz
    service: http_status:404

  # Giao diện (bắt đăng nhập bằng mật khẩu)
  - hostname: muse-app.nathamedia.xyz
    service: http://localhost:8331

  - service: http_status:404

protocol: http2
```

Kiểm tra cú pháp: `cloudflared tunnel ingress validate`

### 6.3. Trỏ DNS sang tunnel mới

Đây là lúc chuyển thật: từ đây hai tên miền đi về máy mới.

```powershell
cloudflared tunnel route dns --overwrite-dns muse muse-api.nathamedia.xyz
cloudflared tunnel route dns --overwrite-dns muse muse-app.nathamedia.xyz
```

### 6.4. Cài thành Windows service (PowerShell quyền admin)

Chạy bằng đúng tài khoản Windows đã tạo tunnel:

```powershell
cloudflared service install
$exe = (Get-Command cloudflared).Source
$cfg = "$env:USERPROFILE\.cloudflared\config.yml"
Set-ItemProperty HKLM:\SYSTEM\CurrentControlSet\Services\Cloudflared -Name ImagePath -Value "`"$exe`" --config `"$cfg`" tunnel run"
Restart-Service Cloudflared
Get-Service Cloudflared           # phải là Running
```

### 6.5. Nếu dùng domain khác

Đổi hostname trong `config.yml` và lệnh `route dns`, sau đó sửa:

- `config.toml`: `public_url` trong `[api]` và `[ui]`
- `worker.toml` trên **từng máy worker**: `master_url`
- Các hệ thống đang gọi API

Giữ nguyên domain thì không phải sửa gì ở worker và bên gọi API.

## 7. Kiểm tra sau khi chuyển

```powershell
$key = "<api_key trong [api] của config.toml>"
Invoke-RestMethod https://muse-api.nathamedia.xyz/api/status -Headers @{ "X-API-Key" = $key }
```

- [ ] Lệnh trên trả về số account đúng
- [ ] `https://muse-app.nathamedia.xyz` đăng nhập được
- [ ] Các máy worker hiện online (`workers_online`)
- [ ] Tạo thử 1 ảnh và 1 video qua API
- [ ] Khởi động lại máy mới, đăng nhập, app và tunnel tự chạy

Worker không online: kiểm tra `MuseWorker.log` trên máy đó.

## 8. Dọn máy cũ

Khi máy mới đã chạy ổn:

1. Giữ file `autostart\.pause`, rồi gỡ task: `powershell -ExecutionPolicy Bypass -File autostart\unregister-autostart-task.ps1`
2. Trong `config.yml` của máy cũ, xoá ba mục `muse-api` / `muse-app`, giữ nguyên các hostname khác, rồi `Restart-Service Cloudflared`. Việc restart này làm các dự án khác gián đoạn vài giây.
3. Giữ lại thư mục project cũ vài ngày làm bản dự phòng, sau đó xoá vì có chứa cookie và mật khẩu.

## Quay lại máy cũ khi có sự cố

Trên máy mới: tạo `autostart\.pause` và tắt app như bước 2. Trên máy cũ: trỏ DNS về tunnel cũ rồi bật lại app.

```powershell
cloudflared tunnel route dns --overwrite-dns sync-backup muse-api.nathamedia.xyz
cloudflared tunnel route dns --overwrite-dns sync-backup muse-app.nathamedia.xyz
Remove-Item autostart\.pause
Start-ScheduledTask -TaskName MuseVideoAutoStart
```

Nếu đã làm bước 8, đăng ký lại task và thêm lại các mục `muse-*` vào `config.yml` trước. Account hoặc job thay đổi trên máy mới không tự đồng bộ ngược về.
