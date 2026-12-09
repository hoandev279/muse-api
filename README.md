# Muse Video Generator

Tạo video (và ảnh, thử nghiệm) hàng loạt trên **Muse** (`muse.ai`, agent AI của Meta)
bằng session đã export. Fork từ `dola-video`: cùng cơ chế pool account xoay vòng,
runner nhiều luồng, CloakBrowser chạy ẩn, giao diện web, HTTP API và máy worker — chỉ
phần "nói chuyện với trang" được viết lại cho Muse.

Muse không có API và không có form tạo video: app mở **một đoạn chat phụ mới** cho mỗi
job, nhắn yêu cầu (thời lượng + tỉ lệ viết bằng chữ), chờ agent tự tạo rồi bấm **Tải
video xuống** trong chính đoạn chat đó. Chi tiết quan sát: [docs/PROTOCOL.md](docs/PROTOCOL.md).

## Chạy

```bash
python -m pip install -e ".[ui,dev]"
cd web && npm install && npm run build && cd ..
python run_ui.py
```

Mở **`http://127.0.0.1:8331`** (API: `8332`). Cổng khác dola-video (8321/8322) nên hai
app chạy chung một máy được. Dùng `127.0.0.1`, đừng dùng `localhost`.

Chưa có `config.toml` thì app dùng `config.example.toml`; copy ra `config.toml` để chỉnh.

## Session Muse

Cookie đăng nhập nằm trên `muse.ai` (`hatch_sess`, `hatch_native_auth_device`, …).
Nạp vào tab **Tài khoản** bằng một trong các dạng:

- ZIP/JSON của extension trong [extension/](extension/) (bấm **Export session** trên tab muse.ai);
- `storage_state` của Playwright, mảng cookie (Cookie Editor), cookies.txt Netscape;
- API cấp session (`[session_api]`).

- **manager-profile**, tab 🎞 **Muse Accounts**: lấy phiên từ profile CloakBrowser đã đăng nhập
  muse.ai (chạy ẩn, kèm proxy + user-agent của profile) rồi đẩy vào `POST /api/sessions` của app
  này. Cần bật **API tạo video** ở tab Cấu hình, tạo key, dán key vào ⚙ Cài đặt của tab Muse bên
  manager-profile. Phiên vào pool ngay; đẩy lại cùng thiết bị = cập nhật đúng account đó; thiếu
  cookie `hatch_sess` thì bị từ chối.

Mỗi session nên kèm **proxy** đã dùng lúc đăng nhập (trường `proxy`): mở bằng IP khác là
tín hiệu lạ với Meta. Kiểm tra cookie còn sống mà **không gửi gì, không tốn lượt**:

```bash
python scripts/check_sessions.py          # thêm --show để xem cửa sổ trình duyệt
```

Thử một job thật (tốn một lượt của một account):

```bash
python scripts/smoke_real_client.py --spend-one-credit --prompt "chú mèo con nhìn mưa"
```

Thử chạy nhiều job **song song trên cùng một account** (mỗi job một tab; tốn N lượt):

```bash
python scripts/try_parallel.py --spend-credits 2 --prompt "..." --prompt "..."
```

Job đã gửi mà lỗi ở bước tải (video vẫn nằm trong đoạn chat Muse): tải lại từ đoạn chat đó,
không gửi gì, không tốn lượt. Cột **Muse ID** trong bảng kết quả là link mở đoạn chat đó
(trình duyệt phải đăng nhập đúng account); id cũng có trong log và lịch sử job:

```bash
python scripts/recover_thread.py --account <khoá account> --thread https://muse.ai/thread/<id>
```

## Câu nhắn gửi Muse

Sửa ở tab **Cấu hình → Câu nhắn gửi Muse** (Lưu vào config.toml / Áp dụng tạm), hoặc mục
`[muse]` trong `config.toml`. Tab Tạo hiện nguyên câu sẽ gửi cho thông số đang chọn.

```toml
[muse]
video_template = "Tạo 1 video dài {duration} giây, tỉ lệ khung hình {ratio}. Nội dung: {prompt}. Làm luôn, không cần hỏi lại, xong gửi file video ngay trong chat."
image_template = "Tạo 1 ảnh tỉ lệ khung hình {ratio}. Nội dung: {prompt}. Làm luôn, không cần hỏi lại, xong gửi ảnh ngay trong chat."
max_nudges = 2   # Muse hỏi lại / đưa phương án thay vì làm: nhắn thúc tối đa ngần này lần
# Job có ảnh tham chiếu: câu mở đầu báo agent dùng ảnh đính kèm ({count} = số ảnh; "" = tắt)
reference_hint = "Dùng {count} ảnh đính kèm làm ảnh tham chiếu: giữ đúng nhân vật, vật thể và bối cảnh trong ảnh."
```

## Ảnh tham chiếu

Tối đa 8 ảnh JPG/PNG/WebP (≤10MB mỗi ảnh) mỗi job: chọn ở khung **Ảnh tham chiếu** của tab
Tạo, hoặc dùng asset `@alias` của project (tab Assets), hoặc qua API. App gắn ảnh vào ô soạn
của Muse, chờ ảnh xem trước hiện đủ rồi mới gửi.

Khung **Ảnh tham chiếu**:

- **Dùng chung**: mọi dòng prompt dùng cả khay (≤8 ảnh). **Ghép theo dòng**: dòng thứ i đi với
  ảnh thứ i (số ảnh phải bằng số dòng, tối đa 200), mũi tên ←/→ để đổi thứ tự — làm video theo cảnh.
- **Dán ảnh** bằng Ctrl+V ở bất kỳ đâu trên tab Tạo.
- **Sửa ảnh** (bấm vào ảnh hoặc biểu tượng cắt): cắt theo tỉ lệ, xoay, lật. Muse lấy ảnh tham chiếu
  làm **khung đầu** của video, nên cắt đúng tỉ lệ video để khỏi bị cắt/viền. Ảnh đã sửa thay ảnh cũ.
- Ảnh tải lên chỉ giữ trong phiên chạy app (thư mục tạm): khởi động lại app thì phải chọn lại;
  ảnh dùng lâu dài thì để trong tab Assets.

Thử nhanh bằng dòng lệnh:

```bash
python scripts/smoke_real_client.py --spend-one-credit --ref anh.jpg --prompt "nhân vật trong ảnh vẫy tay"
```

Thời lượng chọn được: 5, 10, 15, 30, 60 giây (clip dài Muse tự tạo nhiều đoạn rồi ghép,
lâu hơn — `[runner] poll_timeout` mặc định 30 phút).

## Account bị Muse đăng xuất thì tự xoá

Job gặp account đã đăng xuất (trang Muse trả 401) thì account đó thành "Cookie hết hạn" và job
chuyển sang account khác. Lúc mở app, sau mỗi batch và khi bấm **Nạp lại**, app mở lại từng
account hết hạn (không gửi gì): còn đăng nhập thì dùng lại; Muse xác nhận đã đăng xuất (401)
thì **xoá hẳn** — mọi file session của account đó (kể cả bản trùng) và lượt dùng đã lưu. Lỗi
mạng/proxy khi kiểm tra thì giữ lại, lần sau kiểm tra tiếp. Đăng nhập lại profile rồi đẩy
phiên mới (ví dụ nút "Lấy phiên Muse" của manager-profile) là account vào lại pool.

## Báo lỗi qua Telegram

Muse đổi giao diện (ô soạn tin, tin nhắn, nút "Tải video xuống"...) thì job hỏng hàng loạt.
App đếm số lượt chạy job **liên tiếp** hỏng vì không thấy / không bấm được phần tử trên trang
Muse theo **từng máy** (máy chủ và từng máy worker); đủ ngưỡng (mặc định 5) thì nhắn Telegram,
còn lỗi thì nhắc lại sau 30 phút. Một job xong trọn (đã tải kết quả) đưa bộ đếm của máy đó
về 0; lỗi mạng, hết lượt, phiên hết hạn, agent từ chối/hỏi lại không được tính.

Bật ở tab **Cấu hình → Báo lỗi qua Telegram**: tạo bot ở @BotFather, dán token, nhắn bot một tin
(hoặc thêm bot vào nhóm), bấm **Tìm chat** để chọn chat_id, **Gửi tin thử**, rồi **Lưu vào
config.toml**. Hoặc mục `[telegram]` trong `config.toml` + `python scripts/telegram_test.py`.
Token cũng đặt được bằng biến môi trường `MUSE_TELEGRAM_BOT_TOKEN`.

## Kiến trúc

```
extension / API / file  →  session_store  →  AccountPool  →  Runner  →  CloakMuseClient
                                             (xoay vòng)    (N luồng)   (Cloak ẩn: chat → tải)
```

| Module | Việc |
|---|---|
| [muse_client.py](src/muse/muse_client.py) | Mở `/thread/new`, gửi yêu cầu, đọc đoạn chat, nhắn thúc, bấm tải video/ảnh |
| [session_store.py](src/muse/session_store.py) | Đọc session nhiều định dạng; khoá account theo cookie `hatch_native_auth_device` |
| [accounts.py](src/muse/accounts.py) | Pool account: xoay vòng, đếm quota theo ngày, trạng thái |
| [runner.py](src/muse/runner.py) | Worker pool: submit → poll → download, retry, huỷ giữa chừng |
| [workers/](src/muse/workers/) | Chạy nhiều máy: MuseWorker nhận job, **tự tải** rồi gửi file về máy chủ |
| [web/](src/muse/web/) + [web/](web/) | API giao diện + trang React |

Video không có link https (file đi qua websocket mã hoá rồi thành `blob:`), nên kết quả
poll là địa chỉ nội bộ `muse-dl://<task>/<tin nhắn>` mà chỉ `download()` của client hiểu.

## Chốt an toàn

- Một yêu cầu đã gửi thì **không tự gửi lại** bằng account khác (tránh tạo trùng, mất lượt).
- Không bao giờ gửi vào đoạn chat có sẵn: chỉ `/thread/new`.
- Cookie chỉ nằm trong file session / SQL Server (DPAPI) và context Cloak trong RAM.
- File tải về phải là MP4 hợp lệ (`ftyp`), tối đa 512MB.
- UI chỉ bind `127.0.0.1`; luôn phải đăng nhập.

## Test

```bash
python -m pytest -q
node --test extension/tests/account.test.js extension/tests/scope.test.js extension/tests/session_zip.test.js
```
