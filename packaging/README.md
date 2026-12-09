# Đóng gói thành .exe

Tạo một file `MuseMediaGenerator.exe` chạy độc lập — người nhận không cần cài
Python hay thư viện nào.

## Build

```bash
python -m pip install pyinstaller
python packaging/build_exe.py
```

Kết quả nằm ở `dist/MuseMediaGenerator.exe` (~90 MB, build mất khoảng 3 phút).

Thêm `--onedir` nếu muốn xuất ra thư mục thay vì một file: khởi động chỉ còn
~2 giây thay vì ~10 giây, đổi lại phải nén cả thư mục khi gửi đi.

## Người nhận dùng thế nào

Chép `MuseMediaGenerator.exe` vào một thư mục **trống rồi hẵng chạy** — app tạo
dữ liệu ngay cạnh file exe:

```
MuseMediaGenerator.exe
config.example.toml     <- tự sinh ở lần chạy đầu, sửa được
config.toml             <- tab Cấu hình ghi ra khi bấm Lưu
sessions/               <- file session kéo vào từ tab Tài khoản
output/                 <- video và ảnh tải về
asset_library/          <- ảnh tham chiếu theo project
job_history.sqlite3     <- lịch sử job
```

Double-click là app chạy và tự mở trình duyệt ở `http://127.0.0.1:8331`. Cửa sổ
terminal đen phải giữ nguyên — đóng nó là tắt app.

Lần đầu chạy client `real`, CloakBrowser tải binary Chromium đã vá về máy, nên
lần đó lâu hơn và cần mạng.

## License Pro lấy từ SyncServer

App không bắt người nhận tự nhập key `cb_...`. Nó đăng nhập SyncServer bằng một
tài khoản nhúng sẵn rồi đọc key Pro dùng chung:

```
POST https://sync.nathamedia.xyz/api/auth/login   -> token (7 ngày)
GET  https://sync.nathamedia.xyz/api/backup/license -> {"key": "cb_..."}
```

Key nhận về được ghi vào đúng kho mà CloakBrowser tự đọc, nên không phải sửa
`client_factory.py` hay `playwright_client.py`.

### Chuẩn bị trước khi build

Tạo `sync_account.json` ở gốc repo (file này **đã gitignore**, đừng commit):

```json
{
  "base_url": "https://sync.nathamedia.xyz",
  "username": "muse-license-reader",
  "password": "..."
}
```

Xem mẫu ở [sync_account.example.json](../sync_account.example.json). Build không
thấy file này vẫn chạy, chỉ in cảnh báo và exe sẽ dùng CloakBrowser bản Free.

### Dùng tài khoản riêng, đừng dùng admin

Tài khoản này nằm trong exe nên **ai cũng moi ra được** bằng `strings` — đó là
đánh đổi đã biết khi chọn kiểu nhúng sẵn. Hãy giới hạn thiệt hại:

- Tạo một **user thường** trên SyncServer (role `user`, không phải `admin`), đặt
  riêng cho việc đọc license, **không có profile nào**.
- Nhóm `/api/backup` chỉ có 3 endpoint: `push`, `pull` (đều lọc theo `UserId`
  của chính người gọi) và `license`. Nên tài khoản rỗng bị lộ thì kẻ lấy được
  chỉ đọc thêm được key Pro — không đụng tới profile của người khác, không sửa
  được license.
- Lộ rồi thì đổi mật khẩu user đó trên web sync; mọi token cũ bị thu hồi và bản
  exe đã phát tán mất quyền đọc. Build lại rồi gửi bản mới.

### Khi SyncServer không gọi được

Việc kéo key chạy ở luồng nền lúc khởi động, có timeout 10 giây, và **không bao
giờ chặn app**. Mất mạng hoặc sync sập thì app vẫn mở, chỉ chạy bản Free. Bấm
**Cấu hình → Lấy từ SyncServer** để thử lại thủ công.

Đặt biến môi trường `MUSE_DISABLE_SYNC_LICENSE=1` để tắt hẳn (chạy offline).

## Ba thứ bắt buộc phải bundle

`nicegui-pack` chỉ gom thư mục `nicegui` rồi gọi PyInstaller, nên [build_exe.py](build_exe.py)
gọi thẳng PyInstaller để thêm `--collect-all` cho:

| Gói | Thiếu thì sao |
|---|---|
| `playwright` | Driver chứa `node.exe` + gói JS (106 MB). Thiếu thì CloakBrowser không mở nổi trình duyệt, chế độ `real` chết. |
| `cloakbrowser` | Nạp submodule động (`human`, `geoip`) nên import analysis của PyInstaller không thấy. |
| `tzdata` | Dữ liệu múi giờ thuần Python. Thiếu thì `ZoneInfo("Asia/Ho_Chi_Minh")` ném lỗi ngay lúc validate config và app chết trước khi kịp hiện gì. |

Cộng thêm `config.example.toml` — `load_app_config()` cần nó khi chưa có `config.toml`.

## Vì sao có `app_root()`

PyInstaller onefile giải nén vào thư mục tạm `_MEIxxxx` **rồi xóa lúc thoát**.
Cách tính gốc cũ (`Path(__file__).parents[3]`) sẽ trỏ vào đó, nghĩa là session,
video và lịch sử job của người dùng bốc hơi mỗi lần tắt app. [app_root()](../src/muse/ui/app.py)
trả về thư mục chứa `.exe` khi frozen, và gốc repo khi chạy từ mã nguồn.

## MuseWorker — chạy job trên nhiều máy

`MuseWorker.exe` biến một máy Xeon thành máy chạy trình duyệt cho máy chủ. Máy
chủ vẫn giữ account, lượt, lịch sử, giao diện; máy worker chỉ mở trình duyệt
theo lệnh. Mỗi máy worker thêm tối đa 30 job chạy cùng lúc (chỉnh trên tab
**Máy worker**), cả hệ thống tối đa 100 (chỉnh được).

### Build

```bash
python packaging/build_exe.py --worker
```

Ra `dist/MuseWorker.exe`. Không có giao diện, API hay SQL Server nên nhẹ hơn
exe chính; vẫn nhúng `sync_account.json` (nếu có) để tự lấy license Pro.

### Cài lên máy Xeon

1. Chép `MuseWorker.exe` vào một thư mục trống (ví dụ `C:\MuseWorker`) rồi bấm đúp.
   - Lần đầu nó tạo `worker.toml` (địa chỉ máy chủ, tên máy) và
     `worker_identity.json` (mã + khoá máy — **đừng chép sang máy khác**).
   - Tự cài Scheduled Task `MuseWorkerAutoStart`: bật khi đăng nhập Windows +
     watchdog 5 phút. Chạy dưới user đang đăng nhập, không cần admin.
   - Hiện thông báo rồi chạy nền; nhật ký ở `MuseWorker.log` cạnh file exe.
2. Trên máy chủ, tab **Máy worker**: máy mới hiện "Chờ duyệt" → bấm **Duyệt**.
3. Gỡ: `MuseWorker.exe --uninstall` rồi tắt tiến trình trong Task Manager.

Máy worker tự kết nối RA máy chủ qua `wss://muse-api.nathamedia.xyz/api/workers/connect`
(tunnel có sẵn), nên không cần mở cổng hay tạo tunnel trên máy Xeon.

### Chia job thế nào

- Job Muse Pro (cần cửa sổ hiện) và account không có proxy luôn chạy trên máy chủ.
- Account cùng proxy đang mở ở máy nào thì vào máy đó (một proxy một trình duyệt).
- Còn lại: máy worker nhiều chỗ trống nhất; hết chỗ mới dùng máy chủ.
- Video tải trên máy chủ (link Muse đã ký, không cần cookie) — máy worker không
  gửi file video về.

### Mất kết nối

- Ngắt dưới 60 giây: job đang chạy trên máy worker vẫn chạy, nối lại là gửi nốt kết quả.
- Lâu hơn, hoặc máy worker khởi động lại: job chưa gõ prompt thì chạy lại bằng
  account khác; đã gõ prompt thì báo lỗi, **không tự gửi lại** (tránh mất credit hai lần).

### Bảo mật

Cookie + proxy của account đi qua HTTPS và chỉ nằm trong RAM máy worker, không
ghi ra đĩa. Nhưng ai nắm máy worker vẫn đọc được RAM — **chỉ duyệt máy bạn tin**.
Máy lạ kết nối vào chỉ được ghi "Chờ duyệt"; xoá máy trên tab là thu hồi ngay.
